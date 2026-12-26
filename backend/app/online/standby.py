"""Keeps the online copy going while the main machine sleeps. Runs on GitHub's servers a few times a
day and does nothing unless the last push is old.

stats.nba.com refuses those servers, so this uses only cdn.nba.com and ESPN's injury report. It
stores the schedule, final box scores, injuries, forecasts for the next day and their results. It
does not have careers, team ratings, who guarded whom or fan posts; those wait for the machine."""

import logging
import math
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
import psycopg
from nba_api.live.nba.endpoints.boxscore import BoxScore
from sqlalchemy import Engine, NullPool, create_engine, make_url, select, text
from sqlalchemy.orm import Session

from app.ingestion import jobs
from app.ingestion.client import FetchResult, StatsSourceError
from app.ingestion.live_boxscore import DURATION, STATS
from app.ingestion.transforms import SEASON_TYPE_BY_PREFIX, current_season_start_year
from app.models import Game, GameStatus, SeasonType
from app.online.handover import lock
from app.services import game_forecasts, prediction_lifecycle

log = logging.getLogger(__name__)

STALE_AFTER = timedelta(minutes=75)
FORECAST_WINDOW = timedelta(hours=24)
RECENT = timedelta(days=14)
SCHEDULE_PAST = timedelta(days=14)
SCHEDULE_AHEAD = timedelta(days=21)
TEAM_STATS = {**STATS, "reb": "reboundsPersonal", "tov": "turnoversTotal"}

SCORE_FORECASTS = text("""
    UPDATE online_forecasts f
    SET actual = ARRAY[s.pts, s.reb, s.ast, s.fg3m, s.stl, s.blk, s.minutes,
            ((s.pts >= 10)::int + (s.reb >= 10)::int + (s.ast >= 10)::int + (s.stl >= 10)::int
             + (s.blk >= 10)::int >= 2)::int]::float8[],
        evaluated_at = :now
    FROM player_game_stats s JOIN games g ON g.id = s.game_id
    WHERE s.game_id = f.game_id AND s.player_id = f.player_id AND s.minutes > 0
      AND g.status = 'final' AND g.stats_finalized_at IS NOT NULL
      AND f.kind = 'pregame' AND f.evaluated_at IS NULL""")


class Source(Protocol):
    def fetch_schedule(self) -> dict[str, Any]: ...
    def fetch_live(self, endpoint_cls: type, **params: Any) -> dict[str, Any]: ...


def schedule_frame(payload: dict[str, Any], now: datetime) -> pd.DataFrame:
    """The part of cdn.nba.com's schedule around now, in the shape stats.nba.com returns."""
    first, last = (now - SCHEDULE_PAST).isoformat(), (now + SCHEDULE_AHEAD).isoformat()
    rows = []
    for day in (payload.get("leagueSchedule") or {}).get("gameDates") or []:
        for game in day.get("games") or []:
            if not first[:10] <= str(game.get("gameDateEst"))[:10] <= last[:10]:
                continue
            row = {k: v for k, v in game.items() if not isinstance(v, dict | list)}
            for side in ("homeTeam", "awayTeam"):
                row |= {f"{side}_{k}": v for k, v in (game.get(side) or {}).items()}
            rows.append(row)
    return pd.DataFrame(rows)


class _Schedule:
    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame

    def fetch(self, endpoint_cls: type, **params: Any) -> FetchResult:
        return FetchResult(frames=[self.frame], attempts=1, from_cache=False)


def _minutes(value: Any) -> int:
    match = DURATION.match(str(value or ""))
    whole, seconds = match.groups() if match else (0, 0)
    return math.floor(int(whole or 0) + float(seconds or 0) / 60 + 0.5)


def box_frames(boxes: list[dict[str, Any]]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Final live box scores as the team and player game logs the ingestion already validates."""
    teams, players = [], []
    for game in boxes:
        home, away = game["homeTeam"], game["awayTeam"]
        for team, other, separator in ((home, away, " vs. "), (away, home, " @ ")):
            shared = {
                "GAME_ID": game["gameId"],
                "GAME_DATE": str(game["gameEt"])[:10],
                "TEAM_ID": team["teamId"],
            }
            totals = team["statistics"]
            teams.append(
                {
                    **shared,
                    "MATCHUP": f"{team['teamTricode']}{separator}{other['teamTricode']}",
                    "WL": "W" if team["score"] > other["score"] else "L",
                    "MIN": _minutes(totals["minutes"]),
                    **{ours.upper(): totals[theirs] for ours, theirs in TEAM_STATS.items()},
                    "PLUS_MINUS": team["score"] - other["score"],
                }
            )
            for player in team["players"]:
                if player.get("played") != "1":
                    continue
                line = player["statistics"]
                players.append(
                    {
                        **shared,
                        "PLAYER_ID": player["personId"],
                        "PLAYER_NAME": player["name"],
                        "MIN": _minutes(line["minutes"]),
                        **{ours.upper(): line[theirs] for ours, theirs in STATS.items()},
                        "PLUS_MINUS": round(line["plusMinusPoints"]),
                    }
                )
    return pd.DataFrame(teams), pd.DataFrame(players)


def _finals(engine: Engine, source: Source, now: datetime) -> dict[str, int]:
    """Stores box scores of finished games. A game is settled once a later run finds the same
    numbers, which is when its forecasts are scored."""
    with Session(engine) as session:
        waiting = session.scalars(
            select(Game.id).where(
                Game.status == GameStatus.final,
                Game.stats_finalized_at.is_(None),
                Game.tipoff_at >= now - RECENT,
            )
        ).all()
    by_type: dict[SeasonType, list[dict[str, Any]]] = {}
    for game_id in waiting:
        try:
            game = source.fetch_live(BoxScore, game_id=game_id)["game"]
        except StatsSourceError:
            continue
        if game.get("gameStatus") == 3:
            by_type.setdefault(SEASON_TYPE_BY_PREFIX[game_id[:3]], []).append(game)
    season = current_season_start_year(now)
    for season_type, boxes in by_type.items():
        teams, players = box_frames(boxes)

        def body(
            ctx: jobs.RunContext,
            teams: pd.DataFrame = teams,
            players: pd.DataFrame = players,
            season_type: SeasonType = season_type,
        ) -> None:
            ctx.fetched += len(players)
            jobs.store_game_logs(ctx, teams, players, season, season_type, partial=True)

        jobs.run_job(engine, "game_logs", {"season": season, "standby": True}, body)
    with engine.begin() as conn:
        settled = conn.execute(
            text("""UPDATE games g SET stats_finalized_at = :now, updated_at = now()
                    WHERE g.status = 'final' AND g.stats_finalized_at IS NULL
                      AND (SELECT max(s.updated_at) FROM player_game_stats s
                           WHERE s.game_id = g.id) < now() - interval '30 minutes'"""),
            {"now": now},
        ).rowcount
    return {"box_scores": sum(map(len, by_type.values())), "settled": settled}


def _score(engine: Engine, now: datetime) -> dict[str, int]:
    with Session(engine) as session, session.begin():
        players = session.execute(SCORE_FORECASTS, {"now": now}).rowcount
        games = game_forecasts.score_pending(session, now)
    return {"scored_forecasts": players, "scored_games": games}


def _forecast(engine: Engine, now: datetime) -> dict[str, int]:
    with tempfile.TemporaryDirectory() as folder, Session(engine) as session:
        directory = Path(folder)
        for path, data in session.execute(text("SELECT path, data FROM online_artifacts")):
            file = directory / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        counts = prediction_lifecycle.store_slate(session, directory, now, FORECAST_WINDOW)
        return counts | game_forecasts.store_upcoming(session, directory, now, FORECAST_WINDOW)


def run(
    target_url: str,
    source: Source,
    injuries: Callable[[], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    url = make_url(target_url)
    with psycopg.connect(
        url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True
    ) as control:
        row = control.execute("SELECT pushed_at FROM online_state").fetchone()
        pushed_at = row[0] if row else None
        if pushed_at is None or now - pushed_at < STALE_AFTER:
            return {"status": "not needed", "last_push": str(pushed_at)}
        lock(control)
        control.execute(
            """UPDATE online_state
               SET standby_since = coalesce(standby_since, now()), standby_at = now()"""
        )
        control.execute(
            """SELECT setval(pg_get_serial_sequence('ingestion_runs', 'id'),
                             (SELECT max(id) FROM ingestion_runs))"""
        )
        engine = create_engine(url.set(drivername="postgresql+psycopg"), poolclass=NullPool)
        season = current_season_start_year(now)
        report: dict[str, Any] = {"status": "ran", "last_push": str(pushed_at)}

        def schedule() -> dict[str, int]:
            frame = _Schedule(schedule_frame(source.fetch_schedule(), now))
            jobs.run_job(
                engine,
                "schedule",
                {"season": season},
                jobs.ingest_schedule(frame, season),  # type: ignore[arg-type]
            )
            return {"schedule_games": len(frame.frame)}

        def injury_report() -> dict[str, int]:
            jobs.run_job(engine, "injuries", {}, jobs.ingest_injuries(injuries))
            return {}

        for name, step in (
            ("schedule", schedule),
            ("finals", lambda: _finals(engine, source, now)),
            ("injuries", injury_report),
            ("scoring", lambda: _score(engine, now)),
            ("forecasts", lambda: _forecast(engine, now)),
        ):
            try:
                report |= step()
            except Exception as error:
                log.warning(
                    "standby step failed", extra={"step": name, "error": type(error).__name__}
                )
                report.setdefault("failed", {})[name] = type(error).__name__
        return report
