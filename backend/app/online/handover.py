"""Hands the online copy back to this machine after the standby has kept it going.

Forecasts the standby made before tip-off come home first, because they can't be made again. Then
this machine's rows win everywhere: whatever the standby touched is sent again, or removed."""

import logging
import sqlite3
from datetime import datetime

import psycopg

log = logging.getLogger(__name__)

TOUCHED = {
    "games": "SELECT id FROM games WHERE updated_at >= %(since)s",
    "seasons": "SELECT id::text FROM seasons ORDER BY id DESC LIMIT 1",
    "players": "SELECT id::text FROM players WHERE updated_at >= %(since)s",
    "team_game_stats": """SELECT concat_ws('|', game_id, team_id) FROM team_game_stats
        WHERE updated_at >= %(since)s""",
    "player_game_stats": """SELECT concat_ws('|', game_id, player_id) FROM player_game_stats
        WHERE updated_at >= %(since)s""",
    "player_injuries": "SELECT player_id::text FROM player_injuries",
    "predictions": """SELECT id::text FROM online_forecasts
        WHERE created_at >= %(since)s OR evaluated_at >= %(since)s""",
    "game_predictions": "SELECT id::text FROM game_predictions WHERE created_at >= %(since)s",
    "game_prediction_evaluations": """SELECT forecast_id::text FROM game_prediction_evaluations
        WHERE evaluated_at >= %(since)s""",
    "ingestion_runs": "SELECT id::text FROM ingestion_runs WHERE started_at >= %(since)s",
}

FORECAST = (
    "id, player_id, game_id, release_id, kind, status, feature_schema_version, feature_snapshot, "
    "feature_snapshot_sha256, explanation, data_cutoff_at, created_at, double_double_probability"
)
GAME_FORECAST = (
    "id, game_id, release_id, home_pts, home_lower, home_upper, away_pts, away_lower, away_upper, "
    "home_win_probability, feature_snapshot, feature_snapshot_sha256, data_cutoff_at, created_at"
)
AS_TEXT = ("kind", "status", "feature_snapshot", "explanation")


class NotReady(RuntimeError):
    """The online copy is in use, or holds newer results than this machine has fetched so far."""


def lock(conn: psycopg.Connection) -> None:
    """One writer at a time: this machine's push or the standby, never both."""
    held = conn.execute("SELECT pg_try_advisory_lock(hashtext('online-writer'))").fetchone()
    if not held or not held[0]:
        raise NotReady("the online copy is being updated by another writer")


def _made_since(conn: psycopg.Connection, table: str, columns: str, since: datetime) -> list[dict]:
    names = columns.split(", ")
    selected = ", ".join(f"{n}::text" if n in AS_TEXT else n for n in names)
    query = f"SELECT {selected} FROM {table} WHERE created_at >= %s ORDER BY created_at"
    return [
        dict(zip(names, row, strict=True))
        for row in conn.execute(query, (since,)).fetchall()  # type: ignore[arg-type]
    ]


def _bring(home: psycopg.Connection, table: str, row: dict, match: tuple[str, ...]) -> bool:
    """Adds one forecast to the full database as the newest of its kind, unless this machine has
    made a newer one since."""
    same = " AND ".join(f"p.{c} = %({c})s" for c in match)
    newest = home.execute(
        f"""SELECT id, created_at FROM {table} p
            WHERE {same}
              AND NOT EXISTS (SELECT 1 FROM {table} n WHERE n.supersedes_prediction_id = p.id)
            ORDER BY created_at DESC LIMIT 1""",  # type: ignore[arg-type]
        row,
    ).fetchone()
    if newest and newest[1] >= row["created_at"]:
        return False
    names = [*row, "supersedes_prediction_id"]
    values = {**row, "supersedes_prediction_id": newest[0] if newest else None}
    added = home.execute(
        f"""INSERT INTO {table} ({", ".join(names)})
            VALUES ({", ".join(f"%({n})s" for n in names)}) ON CONFLICT DO NOTHING""",  # type: ignore[arg-type]
        values,
    )
    return added.rowcount == 1


def bring_home(source_url: str, target: psycopg.Connection, since: datetime) -> dict[str, int]:
    forecasts = _made_since(target, "predictions", FORECAST, since)
    values = target.execute(
        """SELECT v.prediction_id, v.stat::text, v.point, v.lower, v.upper, v.interval_level
           FROM prediction_values v JOIN predictions p ON p.id = v.prediction_id
           WHERE p.created_at >= %s""",
        (since,),
    ).fetchall()
    games = _made_since(target, "game_predictions", GAME_FORECAST, since)
    match = ("player_id", "game_id", "release_id", "kind")
    with psycopg.connect(source_url) as home:
        kept = {row["id"] for row in forecasts if _bring(home, "predictions", row, match)}
        with home.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO prediction_values VALUES (%s, %s, %s, %s, %s, %s)",
                [v for v in values if v[0] in kept],
            )
        kept_games = sum(
            _bring(home, "game_predictions", row, ("game_id", "release_id")) for row in games
        )
    return {"player_forecasts": len(kept), "game_forecasts": kept_games}


def take_back(source_url: str, target: psycopg.Connection, manifest: sqlite3.Connection) -> None:
    state = target.execute("SELECT standby_since, standby_at FROM online_state").fetchone()
    if state is None or state[0] is None:
        return
    since, last = state
    with psycopg.connect(source_url) as home:
        caught_up = home.execute(
            """SELECT count(DISTINCT job) = 2 FROM ingestion_runs
               WHERE job IN ('schedule', 'game_logs') AND status = 'succeeded'
                 AND started_at > %s""",
            (last,),
        ).fetchone()
    if not caught_up or not caught_up[0]:
        raise NotReady("waiting for this machine to fetch what it missed")
    log.info("standby forecasts kept", extra=bring_home(source_url, target, since))
    with manifest:
        for table, query in TOUCHED.items():
            keys = target.execute(query, {"since": since}).fetchall()  # type: ignore[arg-type]
            manifest.executemany(
                "INSERT OR REPLACE INTO sent VALUES (?, ?, 'standby')",
                [(table, k) for (k,) in keys],
            )
