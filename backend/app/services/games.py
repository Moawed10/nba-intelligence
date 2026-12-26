from datetime import date, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.api.deps import Context
from app.api.errors import ApiError, invalid_parameter, not_found
from app.config import get_settings
from app.models import (
    Game,
    GameStatus,
    LiveBoxScore,
    Player,
    PlayerGameStats,
    Season,
    SeasonType,
    Team,
    TeamGameStats,
)
from app.schemas.common import Page
from app.schemas.resources import (
    BoxScore,
    BoxScorePlayer,
    BoxScoreTeam,
    GameDetail,
    GameSummary,
    GameTeam,
    LiveBoxInfo,
    LiveScore,
    LiveScores,
    LiveStoppage,
)
from app.services.common import box, nba_today, shooting, stat_line, team_ref
from app.stats import is_double_double

DATASET = "schedule"
BOX_DATASET = "final_box_scores"
FEED_FINAL = 3
MAX_WINDOW_DAYS = 31
UPCOMING_STATUSES = (GameStatus.scheduled, GameStatus.delayed)
UPCOMING_LIMIT = 100
LIVE_LIMIT = 20


def _summary_query() -> Select:
    home, away = aliased(Team), aliased(Team)
    return (
        select(Game, Season.label, home, away, LiveBoxScore.observed_at)
        .join(Season, Season.id == Game.season_id)
        .join(home, home.id == Game.home_team_id)
        .join(away, away.id == Game.away_team_id)
        .outerjoin(LiveBoxScore, LiveBoxScore.game_id == Game.id)
    )


def _live_status(game: Game) -> str | None:
    if game.status != GameStatus.in_progress or not game.provider_status:
        return None
    return game.provider_status.get("gameStatusText") or None


def _live_stoppage(game: Game) -> LiveStoppage | None:
    stoppage = (game.provider_status or {}).get("stoppage")
    if game.status != GameStatus.in_progress or not stoppage:
        return None
    return LiveStoppage(**stoppage)


def _summary(
    game: Game, season: str, home: Team, away: Team, live_checked: datetime | None = None
) -> GameSummary:
    live = game.status == GameStatus.in_progress
    return GameSummary(
        id=game.id,
        game_date=game.game_date,
        tipoff_at=game.tipoff_at,
        status=game.status,
        live_status=_live_status(game),
        live_stoppage=_live_stoppage(game),
        live_checked_at=live_checked if live else None,
        season=season,
        season_type=game.season_type,
        home=GameTeam(team=team_ref(home), score=game.home_score),
        away=GameTeam(team=team_ref(away), score=game.away_score),
        arena=game.arena,
    )


def _ordered(stmt: Select) -> Select:
    return stmt.order_by(Game.game_date, Game.tipoff_at.asc().nulls_last(), Game.id)


def list_games(
    ctx: Context, *, date_from: date | None, date_to: date | None, team_id: int | None,
    status: GameStatus | None, season_type: SeasonType | None, limit: int, offset: int,
) -> Page[GameSummary]:  # fmt: skip
    start = date_from or (date_to if date_to else nba_today(ctx.now))
    end = date_to or start
    if start > end:
        raise invalid_parameter("date_from", "date_from must be on or before date_to.")
    if (end - start).days >= MAX_WINDOW_DAYS:
        raise invalid_parameter(
            "date_to", f"The date window is limited to {MAX_WINDOW_DAYS} days.", "window_too_large"
        )
    stmt = _summary_query().where(Game.game_date.between(start, end))
    if team_id is not None:
        stmt = stmt.where(or_(Game.home_team_id == team_id, Game.away_team_id == team_id))
    if status:
        stmt = stmt.where(Game.status == status)
    if season_type:
        stmt = stmt.where(Game.season_type == season_type)
    total = ctx.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = ctx.session.execute(_ordered(stmt).limit(limit).offset(offset))
    return Page(
        items=[_summary(*r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
        meta=ctx.meta(DATASET),
    )


def upcoming(ctx: Context, days: int, player_id: int | None) -> list[GameSummary]:
    today = nba_today(ctx.now)
    stmt = _summary_query().where(
        Game.status.in_(UPCOMING_STATUSES),
        Game.game_date.between(today, today + timedelta(days=days)),
    )
    if player_id is not None:
        player = ctx.session.get(Player, player_id)
        if player is None:
            raise not_found("player", player_id)
        if player.current_team_id is None:
            return []
        team = player.current_team_id
        stmt = stmt.where(or_(Game.home_team_id == team, Game.away_team_id == team))
    rows = ctx.session.execute(_ordered(stmt).limit(UPCOMING_LIMIT))
    return [_summary(*r) for r in rows]


def live(ctx: Context) -> list[GameSummary]:
    stmt = _summary_query().where(Game.status == GameStatus.in_progress)
    rows = ctx.session.execute(_ordered(stmt).limit(LIVE_LIMIT))
    return [_summary(*r) for r in rows]


def live_scores(ctx: Context) -> LiveScores:
    if not get_settings().read_only:
        return LiveScores(
            games=[
                LiveScore(
                    **g.model_dump(include=set(LiveScore.model_fields)),
                    home_score=g.home.score,
                    away_score=g.away.score,
                )
                for g in live(ctx)
            ]
        )
    return LiveScores(
        games=[
            LiveScore(
                id=game_id,
                status=seen.game.status,
                live_status=seen.game.status_text
                if seen.game.status == GameStatus.in_progress
                else None,
                live_stoppage=seen.game.stoppage,
                live_checked_at=seen.checked_at,
                home_score=seen.game.scores.get(seen.home_team_id),
                away_score=seen.game.scores.get(seen.away_team_id),
            )
            for game_id, seen in ctx.state.live_feed.games().items()
        ]
    )


def _game_or_404(session: Session, game_id: str) -> tuple[Game, str, Team, Team, datetime | None]:
    row = session.execute(_summary_query().where(Game.id == game_id)).first()
    if row is None:
        raise not_found("game", game_id)
    return tuple(row)


def game_detail(ctx: Context, game_id: str) -> GameDetail:
    row = _game_or_404(ctx.session, game_id)
    game = row[0]
    ctx.always_revalidate()
    return GameDetail(
        **_summary(*row).model_dump(),
        status_observed_at=game.status_observed_at,
        stats_finalized=game.stats_finalized_at is not None,
        meta=ctx.meta(DATASET),
    )


def _feed_box(ctx: Context, game_id: str) -> LiveBoxScore | None:
    if not get_settings().read_only:
        return None
    try:
        seen = ctx.state.live_feed.box(game_id)
    except ApiError:
        return None
    if seen is None:
        return None
    observed_at, box_now = seen
    return LiveBoxScore(
        game_id=game_id,
        observed_at=observed_at,
        period=box_now["period"],
        clock=box_now["clock"],
        data={"teams": box_now["teams"], "final": box_now["status"] == FEED_FINAL},
    )


def _live_boxscore(ctx: Context, row: tuple[Game, str, Team, Team, datetime | None]) -> BoxScore:
    """The live feed's latest snapshot of a game in progress. Read fresh on every request: live
    polls don't change data_version, so the cache would hold a stale snapshot."""
    game = row[0]
    live = _feed_box(ctx, game.id) or ctx.session.get(LiveBoxScore, game.id)
    if live is None:
        raise ApiError(
            409, "game_not_final", f"Game {game.id} is {game.status.value}; no box score yet."
        )
    teams = {t.id: t for t in (row[2], row[3])}

    def line(stats: dict) -> SimpleNamespace:
        return SimpleNamespace(**{"plus_minus": None, "minutes": 0.0, **stats})

    sides = []
    for side in live.data["teams"]:
        team = teams.get(side["team_id"])
        if team is None:
            continue
        players = [
            BoxScorePlayer(
                player_id=p["player_id"],
                full_name=p["name"],
                minutes=p["minutes"],
                box=box(line(p)),
                shooting=shooting(line(p)),
                double_double=is_double_double(stat_line(game.game_date, line(p))),
            )  # fmt: skip
            for p in side["players"]
        ]
        totals = line(side["totals"])
        sides.append(
            BoxScoreTeam(
                team=team_ref(team),
                is_home=side["is_home"],
                minutes=side["minutes"],
                totals=box(totals),
                shooting=shooting(totals),
                players=players,
            )  # fmt: skip
        )
    sides.sort(key=lambda t: not t.is_home)
    ctx.always_revalidate()
    return BoxScore(
        game=_summary(*row),
        stats_finalized=False,
        teams=sides,
        meta=ctx.meta(BOX_DATASET),
        live=None
        if live.data.get("final")
        else LiveBoxInfo(observed_at=live.observed_at, period=live.period, clock=live.clock),
    )


def boxscore(ctx: Context, game_id: str) -> BoxScore:
    current = _game_or_404(ctx.session, game_id)
    waiting = get_settings().read_only and current[0].status in UPCOMING_STATUSES
    if current[0].status == GameStatus.in_progress or waiting:
        return _live_boxscore(ctx, current)

    def compute() -> BoxScore:
        row = _game_or_404(ctx.session, game_id)
        game = row[0]
        if game.status != GameStatus.final:
            raise ApiError(
                409, "game_not_final", f"Game {game_id} is {game.status.value}; no box score yet."
            )
        team_rows = ctx.session.execute(
            select(TeamGameStats, Team)
            .join(Team, Team.id == TeamGameStats.team_id)
            .where(TeamGameStats.game_id == game_id)
            .order_by(TeamGameStats.is_home.desc())
        )
        player_rows = ctx.session.execute(
            select(PlayerGameStats, Player.full_name)
            .join(Player, Player.id == PlayerGameStats.player_id)
            .where(PlayerGameStats.game_id == game_id)
            .order_by(PlayerGameStats.minutes.desc(), Player.full_name)
        )
        by_team: dict[int, list[BoxScorePlayer]] = {}
        for stats, name in player_rows:
            by_team.setdefault(stats.team_id, []).append(
                BoxScorePlayer(
                    player_id=stats.player_id,
                    full_name=name,
                    minutes=float(stats.minutes),
                    box=box(stats),
                    shooting=shooting(stats),
                    double_double=is_double_double(stat_line(game.game_date, stats)),
                )
            )
        return BoxScore(
            game=_summary(*row),
            stats_finalized=game.stats_finalized_at is not None,
            teams=[
                BoxScoreTeam(
                    team=team_ref(team),
                    is_home=stats.is_home,
                    minutes=stats.minutes,
                    totals=box(stats),
                    shooting=shooting(stats),
                    players=by_team.get(team.id, []),
                )
                for stats, team in team_rows
            ],
            meta=ctx.meta(BOX_DATASET),
        )

    result = ctx.cached_model("boxscore", 3600, game_id, BOX_DATASET, compute)
    ctx.always_revalidate()
    return result
