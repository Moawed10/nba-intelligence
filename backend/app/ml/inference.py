"""Pregame inference with the active release (docs/model-methodology.md, Phase 7).

Features come from the same `build_features` used in training, over final games strictly before
the game date, so a served prediction sees exactly what a training row would have seen.
"""

import hashlib
import json
import math
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.ml.artifacts import load_artifact
from app.ml.availability import ABSENCE_FEATURES, expected_lines
from app.ml.conformal import MondrianConformal
from app.ml.dataset import LINES_SQL, MATCHUPS_SQL, TEAM_SQL
from app.ml.features import FEATURES, TARGETS, build_features
from app.ml.matchups import MATCHUP_FEATURES, POSITION_GAMES, ROSTER_DAYS
from app.models import (
    Game,
    GameStatus,
    ModelRelease,
    ModelVersion,
    Player,
    PlayerInjury,
    ReleaseStatus,
)
from app.stats import rest_days_from_gap

PLAYER_LINES_SQL = LINES_SQL + " AND s.player_id = :player_id AND g.game_date < :before"
# Both teams' recent games for rest, pace and defense, plus every team game the player appeared in
# (usage is relative to his team in that game, including former teams).
TEAMS_SQL = (
    TEAM_SQL
    + """ AND g.game_date < :before AND (
      t.team_id IN (:team_id, :opponent_id)
      OR (t.game_id, t.team_id) IN (
        SELECT game_id, team_id FROM player_game_stats WHERE player_id = :player_id))"""
)

# Everything the defender features read for one player, so a forecast needs no full-table scan: his
# own matchups, the last year or so of each defender who has guarded him (their team and rates), and
# the opponent's recent games. Producing the same values as training is covered by a test.
PLAYER_MATCHUPS_SQL = (
    MATCHUPS_SQL
    + """ AND g.game_date < :before AND (
      m.off_player_id = :player_id
      OR (g.game_date >= CAST(:before AS date) - :roster_days AND m.def_player_id IN (
        SELECT def_player_id FROM player_matchups WHERE off_player_id = :player_id))
      OR (m.def_team_id = :opponent_id AND m.game_id IN (
        SELECT o.id FROM games o
        WHERE o.status = 'final' AND o.game_date < :before
          AND :opponent_id IN (o.home_team_id, o.away_team_id)
          AND EXISTS (SELECT 1 FROM player_matchups x
                      WHERE x.game_id = o.id AND x.def_team_id = :opponent_id)
        ORDER BY o.game_date DESC, o.id LIMIT :position_games)))"""
)

TEAM_LINES_SQL = (
    LINES_SQL
    + " AND s.team_id IN (:team_id, :opponent_id) AND g.season_id = :season_id"
    + " AND g.game_date < :before"
)
OUT_STATUS = "Out"

# Inputs shown next to a forecast: the statistic's own recent form plus the shared context.
TEAM_TARGETS = ("team_pts", "home_win")

CONTEXT_INPUTS = (
    "season_games",
    "rest_days",
    "is_back_to_back",
    "is_home",
    "opp_def_rating_10",
    "opp_pace_10",
    "games_vs_opponent",
)


@dataclass(frozen=True)
class RegressionModel:
    model: Any
    conformal: MondrianConformal


@dataclass(frozen=True)
class ActiveRelease:
    id: uuid.UUID
    version: str
    feature_schema_version: str
    regressors: dict[str, RegressionModel]
    double_double: Any
    # Game score models ("team_pts" payload with conformal, "home_win" margin calibrator), if any.
    team: dict[str, Any] = field(default_factory=dict)
    # The inputs this release's models were trained on, in order; older releases have fewer.
    features: tuple[str, ...] = FEATURES

    @property
    def reads_matchups(self) -> bool:
        return not set(MATCHUP_FEATURES).isdisjoint(self.features)


@dataclass(frozen=True)
class Forecast:
    eligible: bool
    prior_games: int
    snapshot: dict[str, float | None]
    snapshot_sha256: str
    values: dict[str, tuple[float, float, float]]
    interval_level: float
    double_double_probability: float | None
    explanation: dict[str, Any]


_cache: dict[uuid.UUID, ActiveRelease] = {}
_lock = threading.Lock()


def active_release(session: Session, artifacts_dir: Path) -> ActiveRelease | None:
    """The active release with verified artifacts, loaded once per process; None if none is active.

    Raises ArtifactMismatch when stored bytes or the feature schema differ from the registry.
    """
    release = session.scalar(
        select(ModelRelease).where(ModelRelease.status == ReleaseStatus.active)
    )
    if release is None:
        return None
    if get_settings().read_only:
        return ActiveRelease(release.id, release.version, release.feature_schema_version, {}, None)
    with _lock:
        if release.id in _cache:
            return _cache[release.id]
        versions = session.scalars(
            select(ModelVersion).where(
                ModelVersion.release_id == release.id, ModelVersion.is_selected
            )
        ).all()
        regressors: dict[str, RegressionModel] = {}
        double_double = None
        team: dict[str, Any] = {}
        features = FEATURES
        for v in versions:
            payload = load_artifact(
                artifacts_dir / v.artifact_path, v.artifact_sha256, release.feature_schema_version
            )
            if v.target.value == "double_double":
                double_double = payload["model"]
            elif v.target.value in TEAM_TARGETS:
                team[v.target.value] = {**payload, "features": v.features}
            else:
                conformal = MondrianConformal.from_dict(
                    v.interval_calibration or payload["conformal"]
                )
                regressors[v.target.value] = RegressionModel(payload["model"], conformal)
                features = tuple(v.features)
        missing = set(TARGETS) - set(regressors)
        if missing:
            raise LookupError(
                f"release {release.version} has no selected model for {sorted(missing)}"
            )
        loaded = ActiveRelease(
            release.id,
            release.version,
            release.feature_schema_version,
            regressors,
            double_double,
            team,
            features,
        )
        _cache[release.id] = loaded
        return loaded


def _value(x: Any) -> float | None:
    """Full precision: JSON floats round-trip exactly, so a snapshot reproduces its input."""
    v = float(x)
    return None if math.isnan(v) else v


def snapshot_hash(snapshot: dict[str, float | None]) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _unavailable(
    session: Session, lines: pd.DataFrame, game_date: date, playing: int | None
) -> set[tuple[int, int]]:
    """(player, team) pairs who won't play: listed out past this date, or no longer on that team.
    `playing` is the player being forecast, who is assumed to play, as in training."""
    listed = set(
        session.scalars(
            select(PlayerInjury.player_id).where(
                PlayerInjury.status == OUT_STATUS,
                or_(PlayerInjury.return_date.is_(None), PlayerInjury.return_date > game_date),
            )
        )
    )
    pairs = lines[["player_id", "team_id"]].drop_duplicates()
    current = dict(
        session.execute(
            select(Player.id, Player.current_team_id).where(
                Player.id.in_([int(p) for p in pairs["player_id"].unique()])
            )
        ).all()
    )
    return {
        (int(r.player_id), int(r.team_id))
        for r in pairs.itertuples()
        if r.player_id != playing
        and (r.player_id in listed or current.get(r.player_id) != r.team_id)
    }


def team_lines_tonight(
    session: Session,
    *,
    team_id: int,
    opponent_id: int,
    game_id: str,
    game_date: date,
    season_id: int,
    playing: int | None = None,
) -> pd.DataFrame:
    """Both teams' lines this season before the game, plus who is expected to play in it."""
    lines = pd.read_sql(
        text(TEAM_LINES_SQL),
        session.connection(),
        params={
            "team_id": team_id,
            "opponent_id": opponent_id,
            "season_id": season_id,
            "before": game_date,
        },
        parse_dates=["game_date"],
    )
    return expected_lines(
        lines,
        game_id=game_id,
        game_date=pd.Timestamp(game_date),
        season_id=season_id,
        unavailable=_unavailable(session, lines, game_date, playing),
    )


def pregame_features(
    session: Session,
    *,
    player_id: int,
    team_id: int,
    opponent_id: int,
    is_home: bool,
    game_id: str,
    game_date: date,
    season_id: int,
    with_matchups: bool = True,
) -> pd.Series:
    connection = session.connection()
    params = {"player_id": player_id, "before": game_date}
    lines = pd.read_sql(
        text(PLAYER_LINES_SQL), connection, params=params, parse_dates=["game_date"]
    )
    teams = pd.read_sql(
        text(TEAMS_SQL),
        connection,
        params={**params, "team_id": team_id, "opponent_id": opponent_id},
        parse_dates=["game_date"],
    )
    if lines.empty:
        row = pd.Series({name: np.nan for name in FEATURES})
        row["prior_games"], row["eligible"] = 0, False
        return row
    target = pd.DataFrame(
        [
            {
                "game_id": game_id,
                "game_date": pd.Timestamp(game_date),
                "season_id": season_id,
                "player_id": player_id,
                "team_id": team_id,
                "opponent_id": opponent_id,
                "is_home": is_home,
            }
        ]
    )
    matchups = None
    if with_matchups:
        matchups = pd.read_sql(
            text(PLAYER_MATCHUPS_SQL),
            connection,
            params={
                **params,
                "opponent_id": opponent_id,
                "roster_days": ROSTER_DAYS,
                "position_games": POSITION_GAMES,
            },
            parse_dates=["game_date"],
        )
    tonight = team_lines_tonight(
        session,
        team_id=team_id,
        opponent_id=opponent_id,
        game_id=game_id,
        game_date=game_date,
        season_id=season_id,
        playing=player_id,
    )
    row = build_features(target, lines, teams, matchups, tonight).iloc[0]
    return _rest_from_schedule(session, row, team_id, game_date)


def _rest_from_schedule(
    session: Session, row: pd.Series, team_id: int, game_date: date
) -> pd.Series:
    """Rest counted from the team's previous game on the schedule. The features count from its last
    final game, which for a game further out skips the unplayed games before it and grows with the
    distance (Nov 3 data: 4, 6, then the 7-day cap for later games). The player is assumed to play
    those games, as the missing-player inputs assume. Training rows are unaffected: every earlier
    game there is final."""

    def latest(statuses: tuple[GameStatus, ...]) -> date | None:
        return session.scalar(
            select(func.max(Game.game_date)).where(
                or_(Game.home_team_id == team_id, Game.away_team_id == team_id),
                Game.game_date < game_date,
                Game.status.in_(statuses),
            )
        )

    previous = latest((GameStatus.scheduled, GameStatus.in_progress, GameStatus.final))
    finished = latest((GameStatus.final,))
    if previous is None or previous == finished:
        return row  # the next game: nothing unplayed in between, the features already hold
    gap = (game_date - previous).days
    rest = float(rest_days_from_gap(pd.Series([gap])).iloc[0])
    row = row.copy()
    row["team_rest_days"] = rest
    row["rest_days"] = rest
    row["is_back_to_back"] = float(gap == 1)
    return row


def predict(release: ActiveRelease, features: pd.Series) -> Forecast:
    names = release.features
    snapshot = {name: _value(features[name]) for name in names}
    digest = snapshot_hash(snapshot)
    prior = int(features["prior_games"])
    if not bool(features["eligible"]):
        return Forecast(False, prior, snapshot, digest, {}, 0.0, None, {})

    # The model reads the snapshot itself, so a stored snapshot always reproduces its prediction.
    X = pd.DataFrame(
        [[np.nan if snapshot[n] is None else snapshot[n] for n in names]], columns=list(names)
    )
    minutes = np.maximum(0, release.regressors["min"].model.predict(X))
    values: dict[str, tuple[float, float, float]] = {}
    level = 0.0
    for target in TARGETS:
        regressor = release.regressors[target]
        point = np.maximum(0, regressor.model.predict(X))
        lower, upper = regressor.conformal.interval(point, minutes)
        values[target] = (float(point[0]), float(lower[0]), float(upper[0]))
        level = 1 - regressor.conformal.alpha

    probability = None
    if release.double_double is not None:
        probability = float(release.double_double.predict_proba(X)[:, 1][0])

    explanation = {
        "method": "inputs",
        "inputs": {
            target: {
                name: snapshot[name]
                for name in (
                    f"{target}_avg_5",
                    f"{target}_avg_10",
                    f"{target}_season_avg",
                    f"{target}_vs_opponent",
                )  # fmt: skip
            }
            for target in TARGETS
        },
        "context": {
            name: snapshot[name]
            for name in (*CONTEXT_INPUTS, *MATCHUP_FEATURES, *ABSENCE_FEATURES)
            if name in snapshot
        },
    }
    return Forecast(True, prior, snapshot, digest, values, level, probability, explanation)


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def activate(session: Session, version: str, artifacts_dir: Path, now: datetime) -> ModelRelease:
    """Make `version` the serving release after verifying every selected artifact; the previously
    active release is retired. Admin operation (CLI), never exposed over HTTP."""
    release = session.scalar(select(ModelRelease).where(ModelRelease.version == version))
    if release is None:
        raise LookupError(f"No release {version}")
    versions = session.scalars(
        select(ModelVersion).where(ModelVersion.release_id == release.id, ModelVersion.is_selected)
    ).all()
    targets = {v.target.value for v in versions}
    if not set(TARGETS) <= targets:
        raise LookupError(
            f"Release {version} has no selected model for {sorted(set(TARGETS) - targets)}"
        )
    for v in versions:
        load_artifact(
            artifacts_dir / v.artifact_path, v.artifact_sha256, release.feature_schema_version
        )
    for current in session.scalars(
        select(ModelRelease).where(ModelRelease.status == ReleaseStatus.active)
    ):
        if current.id != release.id:
            current.status = ReleaseStatus.retired
    session.flush()
    release.status = ReleaseStatus.active
    release.activated_at = now
    session.flush()
    clear_cache()
    return release
