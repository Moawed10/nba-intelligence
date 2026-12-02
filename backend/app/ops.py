from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.ml.artifacts import ArtifactMismatch
from app.ml.inference import active_release
from app.models import (
    Game,
    GamePrediction,
    GamePredictionEvaluation,
    GameStatus,
    IngestionRun,
    LiveBoxScore,
    PlayerGameStats,
    Prediction,
    PredictionEvaluation,
    PredictionKind,
    RunStatus,
    SyncEvent,
    SyncSchedule,
)
from app.sync.freshness import Freshness, dataset_freshness

OVERDUE_AFTER = timedelta(minutes=15)
FAILURE_WINDOW = timedelta(hours=24)
SCORING_GRACE = timedelta(hours=1)
EVENT_GRACE = timedelta(minutes=15)
LIVE_STALE_AFTER = timedelta(minutes=5)
SYNC_SUCCESS_TARGET = 0.95
LATE_TIPOFF = timedelta(minutes=45)


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def _check(name: str, problems: list[str], healthy: str) -> Check:
    if problems:
        return Check(name, "fail", "; ".join(problems))
    return Check(name, "ok", healthy)


def overdue_sync(session: Session, now: datetime) -> Check:
    jobs = session.scalars(
        select(SyncSchedule.job).where(
            SyncSchedule.enabled, SyncSchedule.next_run_at < now - OVERDUE_AFTER
        )
    ).all()
    has_schedules = session.scalar(select(exists().where(SyncSchedule.enabled)))
    problems = [f"overdue: {job}" for job in jobs]
    if not has_schedules:
        problems.append("no sync schedules; the worker has never run")
    return _check("overdue_sync", problems, "all scheduled jobs are on time")


def failed_ingestion(session: Session, now: datetime) -> Check:
    latest = session.execute(
        select(IngestionRun.job, IngestionRun.params, IngestionRun.status)
        .where(
            IngestionRun.started_at >= now - FAILURE_WINDOW,
            IngestionRun.status != RunStatus.running,
        )
        .distinct(IngestionRun.job, IngestionRun.params)
        .order_by(IngestionRun.job, IngestionRun.params, IngestionRun.started_at.desc())
    ).all()
    problems = [f"{r.job} {r.params}: {r.status.value}" for r in latest
                if r.status != RunStatus.succeeded]  # fmt: skip
    return _check("failed_ingestion", problems, f"{len(latest)} recent job runs succeeded")


def stale_data(session: Session, now: datetime) -> Check:
    bad = {Freshness.stale, Freshness.unavailable}
    problems = [f"{d.dataset}: {d.status.value}" for d in dataset_freshness(session, now)
                if d.status in bad]  # fmt: skip
    return _check("stale_data", problems, "datasets are within their freshness policy")


def scoring(session: Session, now: datetime) -> Check:
    settled = (
        Game.status == GameStatus.final,
        Game.stats_finalized_at.is_not(None),
        Game.stats_finalized_at < now - SCORING_GRACE,
    )
    players = session.scalar(
        select(func.count())
        .select_from(Prediction)
        .join(Game, Game.id == Prediction.game_id)
        .join(
            PlayerGameStats,
            (PlayerGameStats.game_id == Prediction.game_id)
            & (PlayerGameStats.player_id == Prediction.player_id),
        )
        .where(
            *settled,
            Prediction.kind == PredictionKind.pregame,
            PlayerGameStats.minutes > 0,
            ~exists().where(PredictionEvaluation.prediction_id == Prediction.id),
        )
    )
    games = session.scalar(
        select(func.count())
        .select_from(GamePrediction)
        .join(Game, Game.id == GamePrediction.game_id)
        .where(
            *settled,
            ~exists().where(GamePredictionEvaluation.forecast_id == GamePrediction.id),
        )
    )
    problems = []
    if players:
        problems.append(f"{players} player forecasts are unscored")
    if games:
        problems.append(f"{games} game forecasts are unscored")
    return _check("scoring", problems, "finished games are scored")


def event_backlog(session: Session, now: datetime) -> Check:
    count = session.scalar(
        select(func.count())
        .select_from(SyncEvent)
        .where(SyncEvent.processed_at.is_(None), SyncEvent.created_at < now - EVENT_GRACE)
    )
    problems = [f"{count} sync events are waiting"] if count else []
    return _check("event_backlog", problems, "no sync events are waiting")


def live_scores(session: Session, now: datetime) -> Check:
    """Every live poll rewrites each game's live box score, timeouts and halftime included, so a
    game under way with no fresh snapshot means the live feed is failing. Games often tip off
    10 minutes or more after the listed time, so one still waiting counts only well past it."""
    under_way = Game.status == GameStatus.in_progress
    overdue = Game.status.in_((GameStatus.scheduled, GameStatus.delayed)) & (
        Game.tipoff_at < now - LATE_TIPOFF
    )
    rows = session.execute(
        select(Game.id, Game.status, LiveBoxScore.observed_at)
        .outerjoin(LiveBoxScore, LiveBoxScore.game_id == Game.id)
        .where(under_way | overdue, Game.tipoff_at > now - timedelta(hours=6))
    ).all()
    problems = []
    for game_id, status, seen in rows:
        if status != GameStatus.in_progress:
            late = LATE_TIPOFF.seconds // 60
            problems.append(f"{game_id} has not started {late} min after its listed tip-off")
        elif seen is None or seen < now - LIVE_STALE_AFTER:
            since = f"since {seen:%H:%M} UTC" if seen else "yet"
            problems.append(f"no live update for {game_id} {since}")
    return _check("live_scores", problems, "every game under way updated in the last 5 minutes")


def model(session: Session, artifacts_dir: Path) -> Check:
    try:
        release = active_release(session, artifacts_dir)
    except (ArtifactMismatch, LookupError, FileNotFoundError) as error:
        return Check("model", "fail", f"active release failed verification: {error}")
    if release is None:
        return Check("model", "fail", "no active release")
    return Check("model", "ok", f"{release.version} verified")


def sync_success(session: Session, now: datetime, days: int = 7) -> dict[str, Any]:
    """Share of scheduled ingestion runs that succeeded in the last `days`, overall and per job:
    the release plan's bar is 95% over a week. Runs still going are left out."""
    rows = session.execute(
        select(IngestionRun.job, IngestionRun.status, func.count())
        .where(
            IngestionRun.started_at.between(now - timedelta(days=days), now),
            IngestionRun.status != RunStatus.running,
        )
        .group_by(IngestionRun.job, IngestionRun.status)
    ).all()
    jobs: dict[str, dict[str, int]] = {}
    for job, status, count in rows:
        tally = jobs.setdefault(job, {"runs": 0, "succeeded": 0})
        tally["runs"] += count
        tally["succeeded"] += count if status == RunStatus.succeeded else 0
    runs = sum(t["runs"] for t in jobs.values())
    succeeded = sum(t["succeeded"] for t in jobs.values())
    rate = succeeded / runs if runs else None
    return {
        "days": days,
        "runs": runs,
        "succeeded": succeeded,
        "success_rate": round(rate, 4) if rate is not None else None,
        "target": SYNC_SUCCESS_TARGET,
        "meets_target": rate is not None and rate >= SYNC_SUCCESS_TARGET,
        "jobs": {
            job: {**t, "success_rate": round(t["succeeded"] / t["runs"], 4)}
            for job, t in sorted(jobs.items())
        },
    }


def run_checks(session: Session, now: datetime, artifacts_dir: Path) -> list[Check]:
    return [
        overdue_sync(session, now),
        failed_ingestion(session, now),
        stale_data(session, now),
        scoring(session, now),
        event_backlog(session, now),
        live_scores(session, now),
        model(session, artifacts_dir),
    ]
