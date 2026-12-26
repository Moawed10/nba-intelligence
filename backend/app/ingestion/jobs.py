import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import requests
from nba_api.live.nba.endpoints.boxscore import BoxScore
from nba_api.live.nba.endpoints.playbyplay import PlayByPlay
from nba_api.live.nba.endpoints.scoreboard import ScoreBoard
from nba_api.stats.endpoints import (
    BoxScoreMatchupsV3,
    BoxScoreSummaryV3,
    CommonAllPlayers,
    LeagueDashTeamStats,
    LeagueGameLog,
    LeagueStandingsV3,
    PlayerCareerStats,
    PlayerIndex,
    ScheduleLeagueV2,
    ScoreboardV3,
    TeamYearByYearStats,
)
from nba_api.stats.static import teams as static_teams
from sqlalchemy import Engine, delete, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.ingestion import fan_posts, injuries, live_boxscore
from app.ingestion.client import (
    FetchResult,
    NonRetryableSourceError,
    StatsSource,
    StatsSourceError,
    UnexpectedResponseError,
)
from app.ingestion.lifecycle import resolve_status
from app.ingestion.transforms import (
    ADVANCED_FIRST_SEASON,
    ATYPICAL_SEASONS,
    LOG_SEASON_TYPE,
    LiveGame,
    Rejection,
    current_season_start_year,
    live_clock_at,
    season_label,
    transform_attendance,
    transform_live_boxscore,
    transform_live_scoreboard,
    transform_matchups,
    transform_player_career,
    transform_player_logs,
    transform_players,
    transform_schedule,
    transform_scoreboard,
    transform_stoppage,
    transform_team_advanced,
    transform_team_history,
    transform_team_logs,
    transform_teams,
)
from app.ingestion.writer import UpsertCounts, detect_corrections, provenance, upsert
from app.models import (
    BOX_COLUMNS,
    FanPost,
    Game,
    GameStatus,
    IngestionRun,
    Player,
    PlayerGameStats,
    PlayerInjury,
    PlayerMatchup,
    PlayerSeason,
    RunStatus,
    Season,
    SeasonType,
    SyncEvent,
    SyncEventType,
    Team,
    TeamGameStats,
    TeamSeason,
)

log = logging.getLogger(__name__)


LIVE_OR_FINAL = (GameStatus.in_progress, GameStatus.final)
LIVE_LEAD = timedelta(minutes=15)
LIVE_POLLED = (GameStatus.scheduled, GameStatus.delayed, GameStatus.in_progress)


class PartialResponseError(Exception):
    """The source returned fewer completed records than are already stored."""


@dataclass
class RunContext:
    session: Session
    run_id: int
    fetched: int = 0
    valid: int = 0
    inserted: int = 0
    updated: int = 0
    rejected: int = 0
    retries: int = 0
    rejection_samples: list[dict[str, Any]] = field(default_factory=list)

    def counted(self, counts: UpsertCounts) -> None:
        self.inserted += counts.inserted
        self.updated += counts.updated

    def fetched_from(self, result: FetchResult) -> Any:
        self.retries += max(0, result.attempts - 1)
        frame = result.frames[0]
        self.fetched += len(frame)
        return frame

    def reject(self, rejections: list[Rejection]) -> None:
        self.rejected += len(rejections)
        for r in rejections[: max(0, 20 - len(self.rejection_samples))]:
            self.rejection_samples.append({"key": r.key, "reason": r.reason})


def _start_run(engine: Engine, job: str, params: dict[str, Any]) -> int:
    with Session(engine) as s, s.begin():
        run = IngestionRun(job=job, params=params, status=RunStatus.running,
                           heartbeat_at=func.now())  # fmt: skip
        s.add(run)
        s.flush()
        return run.id


def _finish_run(engine: Engine, run_id: int, status: RunStatus, ctx: RunContext,
                error: str | None = None) -> None:  # fmt: skip
    with Session(engine) as s, s.begin():
        s.execute(
            update(IngestionRun)
            .where(IngestionRun.id == run_id)
            .values(
                status=status, finished_at=func.now(), heartbeat_at=func.now(),
                rows_fetched=ctx.fetched, rows_valid=ctx.valid, rows_inserted=ctx.inserted,
                rows_updated=ctx.updated, rows_rejected=ctx.rejected, retry_count=ctx.retries,
                error=error,
            )
        )  # fmt: skip
        if status == RunStatus.failed:
            emit_event(s, SyncEventType.INGESTION_FAILED, f"INGESTION_FAILED:{run_id}",
                       {"error": error}, run_id)  # fmt: skip


def run_job(
    engine: Engine, job: str, params: dict[str, Any], body: Callable[[RunContext], None]
) -> IngestionRun | None:
    """Runs body in one transaction under a per-job advisory lock and records the run.

    Returns None without running when another process holds the same job's lock. A failure rolls
    back every write of the body, so previously committed data is untouched.
    """
    lock_key = f"{job}:{json.dumps(params, sort_keys=True)}"
    with Session(engine) as session:
        acquired = session.scalar(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(lock_key, 0)))
        )
        if not acquired:
            log.info("job already running elsewhere; skipped", extra={"job": job, "params": params})
            session.rollback()
            return None
        run_id = _start_run(engine, job, params)
        ctx = RunContext(session=session, run_id=run_id)
        try:
            body(ctx)
            session.commit()
        except Exception as exc:
            session.rollback()
            message = f"{type(exc).__name__}: {exc}"[:2000]
            _finish_run(engine, run_id, RunStatus.failed, ctx, error=message)
            log.error("ingestion job failed", extra={"job": job, "params": params, "run_id": run_id,
                                                      "error": message})  # fmt: skip
            raise
    _finish_run(engine, run_id, RunStatus.succeeded, ctx)
    log.info("ingestion job succeeded", extra={
        "job": job, "params": params, "run_id": run_id, "fetched": ctx.fetched, "valid": ctx.valid,
        "inserted": ctx.inserted, "updated": ctx.updated, "rejected": ctx.rejected,
        "rejection_samples": ctx.rejection_samples[:5],
    })  # fmt: skip
    with Session(engine) as s:
        return s.get(IngestionRun, run_id)


def emit_event(session: Session, type_: SyncEventType, dedupe_key: str, payload: dict[str, Any],
               run_id: int | None) -> None:  # fmt: skip
    session.execute(
        insert(SyncEvent)
        .values(type=type_, dedupe_key=dedupe_key, payload=payload, ingestion_run_id=run_id)
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
    )


def ensure_season(session: Session, start_year: int) -> None:
    upsert(session, Season, [{
        "id": start_year, "label": season_label(start_year),
        "is_atypical": start_year in ATYPICAL_SEASONS,
    }], ["id"])  # fmt: skip


def _is_completed_season(start_year: int) -> bool:
    return start_year < current_season_start_year()


def _apply_live_game(session: Session, game: Game, seen: LiveGame, now: datetime) -> bool:
    status, ok = resolve_status(game.status, seen.status)
    if not ok:
        return False
    values: dict[str, Any] = {}
    if status != game.status:
        values["status"] = status
        kind = {
            GameStatus.in_progress: SyncEventType.GAME_STARTED,
            GameStatus.final: SyncEventType.GAME_COMPLETED,
        }.get(status)
        if kind:
            emit_event(session, kind, f"{kind.value}:{game.id}", {"game_id": game.id}, None)
    if status == GameStatus.in_progress or (status == GameStatus.final != game.status):
        home, away = seen.scores.get(game.home_team_id), seen.scores.get(game.away_team_id)
        if home is not None and away is not None:
            values.update(home_score=home, away_score=away)
    provider = game.provider_status or {}
    stored = (provider.get("gameStatusText"), provider.get("stoppage"))
    if stored != (seen.status_text, seen.stoppage):
        values["provider_status"] = {
            **provider, "gameStatusText": seen.status_text, "stoppage": seen.stoppage,
        }  # fmt: skip
    if not any(getattr(game, k) != v for k, v in values.items()):
        return False
    for key, value in values.items():
        setattr(game, key, value)
    game.status_observed_at = now
    return True


def poll_live_scores(engine: Engine, client: StatsSource, dates: list[date], now: datetime) -> int:
    with Session(engine) as session:
        rows = session.execute(select(Game.id, Game.tipoff_at, Game.provider_status).where(
            Game.game_date.in_(dates), Game.status.in_(LIVE_POLLED),
            Game.tipoff_at <= now + LIVE_LEAD,
        )).all()  # fmt: skip
    tipoffs = {r.id: r.tipoff_at for r in rows}
    shown = {r.id: (r.provider_status or {}).get("gameStatusText") for r in rows}
    started = list(tipoffs)
    seen: dict[str, LiveGame] = {}
    for game_id in started:
        try:
            payload = client.fetch_live(BoxScore, game_id=game_id)
            live = transform_live_boxscore(payload)
            game = live.get(game_id)
            held = game is not None and game.status_text == shown[game_id]
            if held and game.status == GameStatus.in_progress:
                live[game_id] = replace(game, stoppage=_stoppage(client, game_id, payload))
            seen.update(live)
            live_boxscore.record(engine, game_id, payload, now)  # the game page's live box score
        except NonRetryableSourceError as error:
            if tipoffs[game_id] <= now:
                log.warning("live box score refused after tip-off", extra={
                    "game_id": game_id, "detail": str(error)[:200],
                })  # fmt: skip
            continue
        except StatsSourceError as error:
            log.warning("live box score unavailable", extra={
                "game_id": game_id, "error": type(error).__name__, "detail": str(error)[:200],
            })  # fmt: skip
    if not started or any(game_id not in seen for game_id in started):
        seen = {**_scoreboard_games(client, dates), **seen}
    with Session(engine) as session, session.begin():
        games = session.scalars(select(Game).where(Game.id.in_(seen))).all()
        return sum(_apply_live_game(session, g, seen[g.id], now) for g in games)


def _stoppage(client: StatsSource, game_id: str, box: dict[str, Any]) -> dict[str, Any] | None:
    """Why a clock that hasn't moved since the last poll is stopped. Asked only then, so a game in
    play costs no extra request."""
    at = live_clock_at(box)
    if at is None:
        return None
    try:
        return transform_stoppage(client.fetch_live(PlayByPlay, game_id=game_id), at)
    except StatsSourceError as error:
        log.warning("live play-by-play unavailable", extra={
            "game_id": game_id, "error": type(error).__name__, "detail": str(error)[:200],
        })  # fmt: skip
        return None


def _scoreboard_games(client: StatsSource, dates: list[date]) -> dict[str, LiveGame]:
    try:
        covered, seen = transform_live_scoreboard(client.fetch_live(ScoreBoard))
    except StatsSourceError as error:
        log.warning("live scoreboard unavailable, using the stats scoreboard",
                    extra={"error": type(error).__name__, "detail": str(error)[:200]})  # fmt: skip
        covered, seen = None, {}
    for day in dates:
        if day == covered:
            continue
        frames = client.fetch(ScoreboardV3, game_date=day.isoformat(), league_id="00").frames
        seen.update(transform_scoreboard(frames[1], frames[2]))
    return seen


def ingest_teams(client: StatsSource, season: int) -> Callable[[RunContext], None]:
    def body(ctx: RunContext) -> None:
        standings = ctx.fetched_from(
            client.fetch(LeagueStandingsV3, season=season_label(season),
                         cacheable=_is_completed_season(season))
        )  # fmt: skip
        rows = transform_teams(static_teams.get_teams(), standings)
        ctx.valid += len(rows)
        ctx.counted(upsert(ctx.session, Team, rows, ["id"]))

    return body


def ingest_team_history(client: StatsSource) -> Callable[[RunContext], None]:
    """Every franchise's regular seasons under that year's name, plus pace and ratings from
    1996-97 (the first season the source publishes them)."""

    def body(ctx: RunContext) -> None:
        rows: list[dict[str, Any]] = []
        for team_id in ctx.session.scalars(select(Team.id).order_by(Team.id)).all():
            frame = ctx.fetched_from(
                client.fetch(TeamYearByYearStats, team_id=team_id, per_mode_simple="Totals",
                             season_type_all_star="Regular Season")
            )  # fmt: skip
            rows += transform_team_history(frame)
        for season in sorted({r["season_id"] for r in rows}):
            ensure_season(ctx.session, season)
        advanced: dict[tuple[int, int], dict[str, float | None]] = {}
        for season in range(ADVANCED_FIRST_SEASON, current_season_start_year() + 1):
            frame = ctx.fetched_from(
                client.fetch(LeagueDashTeamStats, season=season_label(season),
                             measure_type_detailed_defense="Advanced", per_mode_detailed="PerGame",
                             cacheable=_is_completed_season(season))
            )  # fmt: skip
            for team_id, values in transform_team_advanced(frame).items():
                advanced[(team_id, season)] = values
        empty = {"pace": None, "off_rating": None, "def_rating": None, "net_rating": None}
        for row in rows:
            row.update(advanced.get((row["team_id"], row["season_id"]), empty))
        ctx.valid += len(rows)
        ctx.counted(
            upsert(ctx.session, TeamSeason, rows, ["team_id", "season_id"],
                   provenance=provenance(ctx.run_id, "TeamYearByYearStats"))
        )  # fmt: skip

    return body


# PlayerCareerStats result sets, in the source's response order.
CAREER_FRAMES = {SeasonType.regular: 0, SeasonType.playoffs: 2}
# This many failed players in a row means the source is refusing requests: stop the batch early.
CAREER_FAILURE_LIMIT = 5


def ingest_player_careers(
    client: StatsSource, player_ids: list[int], on_refused: Callable[[], None] | None = None
) -> Callable[[RunContext], None]:
    """Every season of each player's career, regular season and playoffs (one request each).
    Finished careers are cached on disk, so re-running a batch only refetches active players.
    A player the source fails on is rejected and the rest of the batch is kept; after
    CAREER_FAILURE_LIMIT failed requests in a row the batch stops and on_refused is called, and a
    re-run picks up the rest. The source answers {} for some long-retired players: that rejects
    only that player, because the source is still answering."""

    def body(ctx: RunContext) -> None:
        active = set(ctx.session.scalars(select(Player.id).where(Player.is_active)).all())
        failures = 0
        for player_id in player_ids:
            try:
                result = client.fetch(PlayerCareerStats, player_id=player_id, per_mode36="Totals",
                                      cacheable=player_id not in active)  # fmt: skip
            except UnexpectedResponseError as error:
                ctx.reject(
                    [Rejection({"player_id": player_id}, f"{type(error).__name__}: {error}")]
                )
                failures = 0
                continue
            except StatsSourceError as error:
                ctx.reject(
                    [Rejection({"player_id": player_id}, f"{type(error).__name__}: {error}")]
                )
                failures += 1
                if failures >= CAREER_FAILURE_LIMIT:
                    log.warning("career source refusing requests; batch stopped early",
                                extra={"player_id": player_id})  # fmt: skip
                    if on_refused:
                        on_refused()
                    return
                continue
            failures = 0
            ctx.retries += max(0, result.attempts - 1)
            rows: list[dict[str, Any]] = []
            for season_type, index in CAREER_FRAMES.items():
                frame = result.frames[index]
                ctx.fetched += len(frame)
                rows += transform_player_career(frame, season_type)
            for season in sorted({r["season_id"] for r in rows}):
                ensure_season(ctx.session, season)
            ctx.valid += len(rows)
            if rows:
                ctx.counted(
                    upsert(ctx.session, PlayerSeason, rows,
                           ["player_id", "season_type", "season_id", "team_abbreviation"],
                           provenance=provenance(ctx.run_id, "PlayerCareerStats"))
                )  # fmt: skip

    return body


MATCHUP_FAILURE_LIMIT = 2


def players_needing_careers(session: Session) -> list[int]:
    """Active players whose career can have changed since it was stored: none stored yet, or a game
    played (or corrected) after the newest stored row. updated_at moves only when a row changes, so
    a player the source has not caught up on stays listed until it has; everyone else is skipped,
    which on a typical day leaves a few dozen requests instead of one per active player."""

    def latest(model):
        at = func.max(func.coalesce(model.updated_at, model.first_ingested_at))
        return select(model.player_id, at.label("at")).group_by(model.player_id)

    written = latest(PlayerSeason).subquery()
    played = latest(PlayerGameStats).where(PlayerGameStats.minutes > 0).subquery()
    return list(session.scalars(
        select(Player.id)
        .outerjoin(written, written.c.player_id == Player.id)
        .outerjoin(played, played.c.player_id == Player.id)
        .where(Player.is_active, or_(written.c.at.is_(None), played.c.at > written.c.at))
        .order_by(Player.id)
    ))  # fmt: skip


def games_missing_matchups(
    session: Session, limit: int | None = None, seasons: tuple[int, ...] | None = None
) -> list[str]:
    """Final games with no matchup rows yet, newest first, so a partial backfill helps today's
    forecasts most. A game the source has nothing for stays listed; completed seasons answer from
    the disk cache, so asking again costs no request."""
    stmt = (
        select(Game.id)
        .where(Game.status == GameStatus.final,
               ~select(PlayerMatchup.game_id)
               .where(PlayerMatchup.game_id == Game.id)
               .exists())
        .order_by(Game.game_date.desc(), Game.id)
    )  # fmt: skip
    if seasons:
        stmt = stmt.where(Game.season_id.in_(seasons))
    return list(session.scalars(stmt.limit(limit)))


def ingest_player_matchups(
    client: StatsSource, game_ids: list[str], on_refused: Callable[[], None] | None = None
) -> Callable[[RunContext], None]:
    """Who guarded whom in each game (one request per game). A game the source fails on is rejected
    and the rest are kept; after MATCHUP_FAILURE_LIMIT failed requests in a row the batch stops and
    on_refused is called, and a re-run picks up what is missing. A reply with no usable table is
    only that game's problem: the source is still answering."""

    def body(ctx: RunContext) -> None:
        session = ctx.session
        games = {g.id: g for g in session.scalars(select(Game).where(Game.id.in_(game_ids)))}
        known = set(session.scalars(select(Player.id)))
        failures = 0
        for game_id in game_ids:
            game = games.get(game_id)
            if game is None:
                ctx.reject([Rejection({"game_id": game_id}, "game not stored")])
                continue
            try:
                result = client.fetch(BoxScoreMatchupsV3, game_id=game_id,
                                      cacheable=_is_completed_season(game.season_id))  # fmt: skip
            except UnexpectedResponseError as error:
                ctx.reject([Rejection({"game_id": game_id}, f"{type(error).__name__}: {error}")])
                failures = 0
                continue
            except StatsSourceError as error:
                ctx.reject([Rejection({"game_id": game_id}, f"{type(error).__name__}: {error}")])
                failures += 1
                if failures >= MATCHUP_FAILURE_LIMIT:
                    log.warning("matchup source refusing requests; batch stopped early",
                                extra={"game_id": game_id})  # fmt: skip
                    if on_refused:
                        on_refused()
                    return
                continue
            failures = 0
            if not result.frames:
                ctx.reject([Rejection({"game_id": game_id}, "source returned no table")])
                continue
            frame = ctx.fetched_from(result)
            out = transform_matchups(frame, game_id, (game.home_team_id, game.away_team_id), known)
            ctx.reject(out.rejections)
            ctx.valid += len(out.rows)
            if out.rows:
                ctx.counted(
                    upsert(session, PlayerMatchup, out.rows,
                           ["game_id", "off_player_id", "def_player_id"],
                           provenance=provenance(ctx.run_id, "BoxScoreMatchupsV3"))
                )  # fmt: skip

    return body


def ingest_players(client: StatsSource, season: int) -> Callable[[RunContext], None]:
    def body(ctx: RunContext) -> None:
        label = season_label(season)
        all_players = ctx.fetched_from(
            client.fetch(CommonAllPlayers, is_only_current_season=0, season=label)
        )
        index = client.fetch(PlayerIndex, season=label)
        ctx.retries += max(0, index.attempts - 1)
        rows = transform_players(all_players, index.frames[0])
        team_ids = set(ctx.session.scalars(select(Team.id)))
        for row in rows:
            if row["current_team_id"] not in team_ids:
                row["current_team_id"] = None
        ctx.valid += len(rows)
        ctx.counted(upsert(ctx.session, Player, rows, ["id"],
                           provenance=provenance(ctx.run_id, "CommonAllPlayers")))  # fmt: skip

    return body


ATTENDANCE_FAILURE_LIMIT = 2


def games_missing_attendance(session: Session, limit: int, season: int) -> list[str]:
    """This season's final games with no attendance yet, newest first."""
    return list(session.scalars(
        select(Game.id)
        .where(Game.status == GameStatus.final, Game.season_id == season, Game.attendance.is_(None))
        .order_by(Game.game_date.desc(), Game.id)
        .limit(limit)
    ))  # fmt: skip


def ingest_attendance(client: StatsSource, game_ids: list[str]) -> Callable[[RunContext], None]:
    """Reported attendance per game (one request per game); stops early if the source refuses."""

    def body(ctx: RunContext) -> None:
        failures = 0
        for game_id in game_ids:
            try:
                result = client.fetch(BoxScoreSummaryV3, game_id=game_id)
            except StatsSourceError as error:
                ctx.reject([Rejection({"game_id": game_id}, f"{type(error).__name__}: {error}")])
                failures += 1
                if failures >= ATTENDANCE_FAILURE_LIMIT:
                    return
                continue
            failures = 0
            ctx.fetched += 1
            attendance = transform_attendance(result.frames)
            if attendance is None:
                ctx.reject([Rejection({"game_id": game_id}, "no attendance reported")])
                continue
            ctx.valid += 1
            ctx.updated += 1
            ctx.session.execute(
                update(Game).where(Game.id == game_id).values(attendance=attendance)
            )

    return body


def ingest_injuries(
    fetch: Callable[[], dict[str, Any]] | None = None,
) -> Callable[[RunContext], None]:
    """Replaces the stored report with the current one: a player no longer listed has recovered."""

    def body(ctx: RunContext) -> None:
        payload = (fetch or injuries.fetch_injury_report)()
        session = ctx.session
        active = session.execute(select(Player.id, Player.full_name).where(Player.is_active)).all()
        rows, rejections = injuries.transform_injuries(payload, injuries.name_index(active))
        ctx.fetched += len(rows) + len(rejections)
        ctx.valid += len(rows)
        ctx.reject(rejections)
        stored = session.scalar(select(func.count()).select_from(PlayerInjury)) or 0
        if not rows and stored:
            raise PartialResponseError(f"source listed no injuries, {stored} stored")
        listed = [r["player_id"] for r in rows]
        session.execute(delete(PlayerInjury).where(PlayerInjury.player_id.not_in(listed)))
        ctx.counted(upsert(session, PlayerInjury, rows, ["player_id"],
                           provenance=provenance(ctx.run_id, injuries.SOURCE)))  # fmt: skip

    return body


FAN_POST_PAUSE_SECONDS = 1.0


def ingest_fan_posts(search: fan_posts.Search | None = None) -> Callable[[RunContext], None]:
    """Replaces each team's posts with the current best. A team whose search fails even after
    retries keeps its old set, so one dropped connection no longer discards the whole run."""

    def body(ctx: RunContext) -> None:
        session = ctx.session
        find = search or fan_posts.client()
        now = datetime.now(UTC)
        rows: list[dict[str, Any]] = []
        searched: list[int] = []
        failed: list[str] = []
        for team_id, city, name in session.execute(select(Team.id, Team.city, Team.name)).all():
            terms = fan_posts.team_terms(city, name)
            try:
                found = {
                    post["uri"]: post
                    for term in terms
                    for post in find(f'"{term}"', now - fan_posts.WINDOW)
                    if post.get("uri")
                }
            except requests.RequestException as error:
                failed.append(name)
                ctx.rejected += 1
                if len(ctx.rejection_samples) < 5:
                    ctx.rejection_samples.append({"team": name, "error": type(error).__name__})
                continue
            searched.append(team_id)
            ctx.fetched += len(found)
            rows += fan_posts.transform_posts(team_id, terms, found.values(), now)
            if search is None:
                time.sleep(FAN_POST_PAUSE_SECONDS)
        if not searched:
            raise PartialResponseError(f"every team's search failed: {', '.join(failed)}")
        if failed:
            log.warning("fan post searches failed", extra={"teams": failed})
        ctx.valid += len(rows)
        stored = session.scalar(
            select(func.count()).select_from(FanPost).where(FanPost.team_id.in_(searched))
        ) or 0  # fmt: skip
        if not rows and stored:
            raise PartialResponseError(f"search found no usable posts, {stored} stored")
        session.execute(delete(FanPost).where(FanPost.team_id.in_(searched)))
        ctx.counted(upsert(session, FanPost, rows, ["team_id", "uri"],
                           provenance=provenance(ctx.run_id, fan_posts.SOURCE)))  # fmt: skip

    return body


def _stored_player_lines(session: Session, season: int, season_type: SeasonType) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(PlayerGameStats)
            .join(Game, Game.id == PlayerGameStats.game_id)
            .where(Game.season_id == season, Game.season_type == season_type)
        )
        or 0
    )


def ingest_game_logs(
    client: StatsSource, season: int, season_type: SeasonType
) -> Callable[[RunContext], None]:
    def body(ctx: RunContext) -> None:
        session, label = ctx.session, season_label(season)
        common = {"season": label, "season_type_all_star": LOG_SEASON_TYPE[season_type],
                  "cacheable": _is_completed_season(season)}  # fmt: skip
        team_df = ctx.fetched_from(
            client.fetch(LeagueGameLog, player_or_team_abbreviation="T", **common)
        )
        player_df = ctx.fetched_from(
            client.fetch(LeagueGameLog, player_or_team_abbreviation="P", **common)
        )
        ensure_season(session, season)
        if not team_df.empty:
            store_game_logs(ctx, team_df, player_df, season, season_type)

    return body


def store_game_logs(
    ctx: RunContext,
    team_df: pd.DataFrame,
    player_df: pd.DataFrame,
    season: int,
    season_type: SeasonType,
    *,
    partial: bool = False,
) -> None:
    """Validates and stores league game logs. `partial` is for a few games instead of a whole
    season, which would otherwise look like the source had lost lines."""
    settings = get_settings()
    session, label = ctx.session, season_label(season)
    log_game_ids = team_df["GAME_ID"].astype(str).unique().tolist()
    scheduled_home = dict(session.execute(
        select(Game.id, Game.home_team_id).where(Game.id.in_(log_game_ids))
    ).all())  # fmt: skip
    team_result = transform_team_logs(team_df, season_type, scheduled_home)
    team_minutes = {(r["game_id"], r["team_id"]): r["minutes"]
                    for r in team_result.team_stats.rows}  # fmt: skip
    player_result = transform_player_logs(player_df, team_minutes, settings.team_minutes_tolerance)
    game_rows, team_rows = team_result.games.rows, team_result.team_stats.rows
    player_rows = player_result.stats.rows
    ctx.reject(team_result.games.rejections + player_result.stats.rejections)
    ctx.valid += len(team_rows) + len(player_rows)

    stored = 0 if partial else _stored_player_lines(session, season, season_type)
    if len(player_rows) < stored:
        raise PartialResponseError(
            f"{label} {season_type}: source returned {len(player_rows)} valid player lines, "
            f"{stored} already stored"
        )

    known = set(session.scalars(
        select(Player.id).where(Player.id.in_([p["id"] for p in player_result.players]))
    ))  # fmt: skip
    stubs = [p for p in player_result.players if p["id"] not in known]
    ctx.counted(upsert(session, Player, stubs, ["id"],
                       provenance=provenance(ctx.run_id, "LeagueGameLog")))  # fmt: skip

    existing = dict(session.execute(
        select(Game.id, Game.status).where(Game.id.in_([g["id"] for g in game_rows]))
    ).all())  # fmt: skip
    accepted_games = []
    for game in game_rows:
        status, ok = resolve_status(existing.get(game["id"]), GameStatus.final)
        if not ok:
            ctx.reject(
                [
                    Rejection(
                        {"game_id": game["id"]},
                        f"illegal transition {existing[game['id']]} -> final",
                    )
                ]
            )
            continue
        accepted_games.append({**game, "status": status})
        if existing.get(game["id"]) not in (None, GameStatus.final):
            emit_event(
                session,
                SyncEventType.GAME_COMPLETED,
                f"GAME_COMPLETED:{game['id']}",
                {"game_id": game["id"]},
                ctx.run_id,
            )

    accepted_ids = {g["id"] for g in accepted_games}
    team_rows = [r for r in team_rows if r["game_id"] in accepted_ids]
    player_rows = [r for r in player_rows if r["game_id"] in accepted_ids]

    box = (*BOX_COLUMNS, "plus_minus", "minutes")
    logged = set(session.scalars(
        select(TeamGameStats.game_id).where(TeamGameStats.game_id.in_(accepted_ids)).distinct()
    ))  # fmt: skip
    detect_corrections(session, Game, [g for g in accepted_games if g["id"] in logged], ["id"],
                       ["home_score", "away_score"], ctx.run_id)  # fmt: skip
    detect_corrections(session, TeamGameStats, team_rows, ["game_id", "team_id"], box,
                       ctx.run_id)  # fmt: skip
    corrected = detect_corrections(
        session,
        PlayerGameStats,
        player_rows,
        ["game_id", "player_id"],
        (*box, "team_id"),
        ctx.run_id,
    )
    for c in corrected:
        emit_event(
            session,
            SyncEventType.HISTORICAL_DATA_CORRECTED,
            f"CORRECTION:{ctx.run_id}:{c.record_key['game_id']}:"
            f"{c.record_key['player_id']}:{c.column_name}",
            {"record_key": c.record_key, "column": c.column_name},
            ctx.run_id,
        )

    prov = provenance(ctx.run_id, "LeagueGameLog")
    ctx.counted(upsert(session, Game, accepted_games, ["id"], provenance=prov))
    ctx.counted(upsert(session, TeamGameStats, team_rows, ["game_id", "team_id"],
                       provenance=prov))  # fmt: skip
    ctx.counted(upsert(session, PlayerGameStats, player_rows, ["game_id", "player_id"],
                       provenance=prov))  # fmt: skip

    if season_type == SeasonType.regular and accepted_games:
        dates = [g["game_date"] for g in accepted_games]
        session.execute(update(Season).where(Season.id == season).values(
            start_date=func.least(func.coalesce(Season.start_date, min(dates)), min(dates)),
            end_date=func.greatest(func.coalesce(Season.end_date, max(dates)), max(dates)),
        ))  # fmt: skip


def ingest_schedule(client: StatsSource, season: int) -> Callable[[RunContext], None]:
    def body(ctx: RunContext) -> None:
        session = ctx.session
        df = ctx.fetched_from(client.fetch(ScheduleLeagueV2, season=season_label(season),
                                           cacheable=_is_completed_season(season)))  # fmt: skip
        result = transform_schedule(df, datetime.now(UTC))
        ctx.reject(result.rejections)
        ensure_season(session, season)

        existing = {
            gid: (status, tipoff, provider_status)
            for gid, status, tipoff, provider_status in session.execute(
                select(Game.id, Game.status, Game.tipoff_at, Game.provider_status).where(
                    Game.id.in_([r["id"] for r in result.rows])
                )
            )
        }
        rows = []
        feed_scores = {}
        for row in result.rows:
            current, current_tipoff, current_provider = existing.get(row["id"], (None, None, None))
            status, ok = resolve_status(current, row["status"])
            if not ok:
                ctx.reject(
                    [
                        Rejection(
                            {"game_id": row["id"]},
                            f"illegal transition {current} -> {row['status']}",
                        )
                    ]
                )
                continue
            rows.append(row)
            if current == status == GameStatus.in_progress and current_provider:
                row["provider_status"] = current_provider
            just_changed = current is not None and current != status
            if row["id"] in result.scores and just_changed and status in LIVE_OR_FINAL:
                feed_scores[row["id"]] = result.scores[row["id"]]
            if current is None:
                continue
            gid = row["id"]
            if status != current and status == GameStatus.in_progress:
                emit_event(
                    session,
                    SyncEventType.GAME_STARTED,
                    f"GAME_STARTED:{gid}",
                    {"game_id": gid},
                    ctx.run_id,
                )
            elif status != current and status == GameStatus.final:
                emit_event(
                    session,
                    SyncEventType.GAME_COMPLETED,
                    f"GAME_COMPLETED:{gid}",
                    {"game_id": gid},
                    ctx.run_id,
                )
            elif status != current or row["tipoff_at"] != current_tipoff:
                stamp = row["tipoff_at"].isoformat() if row["tipoff_at"] else "none"
                emit_event(
                    session,
                    SyncEventType.GAME_SCHEDULE_UPDATED,
                    f"GAME_SCHEDULE_UPDATED:{gid}:{status}:{stamp}",
                    {"game_id": gid, "status": status, "tipoff_at": stamp},
                    ctx.run_id,
                )
        ctx.valid += len(rows)
        ctx.counted(upsert(session, Game, rows, ["id"],
                           provenance=provenance(ctx.run_id, "ScheduleLeagueV2"),
                           compare_exclude=frozenset({"status_observed_at"})))  # fmt: skip
        for gid, (home_score, away_score) in feed_scores.items():
            changed = session.execute(
                update(Game)
                .where(
                    Game.id == gid,
                    tuple_(Game.home_score, Game.away_score).is_distinct_from(
                        tuple_(literal(home_score), literal(away_score))
                    ),
                )
                .values(home_score=home_score, away_score=away_score)
            )
            ctx.updated += changed.rowcount

    return body
