"""Pushes changes from the full local database to the compact online copy, in one transaction per
batch. The local database is only read. A manifest file beside it remembers what was sent, so an
unchanged row costs nothing online and a push with no changes never connects."""

import logging
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from sqlalchemy import make_url

from app.online.handover import NotReady, lock, take_back
from app.online.schema import COMPACT_SCHEMA

log = logging.getLogger(__name__)

BACKEND = Path(__file__).resolve().parents[2]
LIVE_PUSH_INTERVAL = timedelta(minutes=3)
IDLE_PUSH_INTERVAL = timedelta(hours=1)
LIVE_LEAD = timedelta(minutes=30)
PRUNE_RUNS_AFTER_DAYS = 14
ANALYZE_AFTER = 5_000
KEEP_COLUMNS_NULL = ("ingestion_run_id",)
IGNORED_CHANGES = ("updated_at", "ingestion_run_id")

FULL_TABLES = (
    "seasons", "teams", "players", "games", "team_game_stats", "player_game_stats",
    "team_seasons", "player_seasons", "player_injuries", "fan_posts", "model_releases",
    "model_versions", "model_evaluations", "game_predictions", "game_prediction_evaluations",
)  # fmt: skip

LIVE_BOXES = """
    SELECT b.* FROM live_box_scores b JOIN games g ON g.id = b.game_id
    WHERE g.status = 'in_progress'"""
RUNS = f"""
    SELECT * FROM ingestion_runs r
    WHERE r.status <> 'running' AND (
        r.started_at > now() - interval '{PRUNE_RUNS_AFTER_DAYS} days'
        OR r.id IN (SELECT max(id) FROM ingestion_runs WHERE status = 'succeeded' GROUP BY job))"""

FORECAST_KEYS = """
    SELECT p.id::text AS k, concat_ws('|', g.status = 'final', e.evaluated_at) AS h
    FROM predictions p
    JOIN games g ON g.id = p.game_id
    LEFT JOIN prediction_evaluations e ON e.prediction_id = p.id AND e.stat = 'pts'
    WHERE NOT EXISTS (SELECT 1 FROM predictions n WHERE n.supersedes_prediction_id = p.id)"""
FORECAST_ROWS = """
    SELECT p.id, p.player_id, p.game_id, p.release_id, p.kind, p.data_cutoff_at, p.created_at,
           p.double_double_probability,
           CASE WHEN p.kind = 'pregame' AND g.status <> 'final' THEN p.feature_snapshot END
               AS feature_snapshot,
           CASE WHEN p.kind = 'pregame' AND g.status <> 'final' THEN p.explanation END
               AS explanation,
           CASE WHEN p.kind = 'pregame' AND g.status <> 'final' THEN p.feature_snapshot_sha256 END
               AS feature_snapshot_sha256,
           v.point, v.lower, v.upper, e.actual, e.evaluated_at
    FROM predictions p
    JOIN games g ON g.id = p.game_id
    JOIN LATERAL (
        SELECT array_agg(point ORDER BY stat) AS point, array_agg(lower ORDER BY stat) AS lower,
               array_agg(upper ORDER BY stat) AS upper
        FROM prediction_values WHERE prediction_id = p.id) v ON true
    LEFT JOIN LATERAL (
        SELECT array_agg(actual ORDER BY stat) AS actual, max(evaluated_at) AS evaluated_at
        FROM prediction_evaluations WHERE prediction_id = p.id) e ON true
    WHERE p.id::text = ANY(%s)"""

MATCHUP_KEYS = """
    SELECT game_id AS k, concat_ws('|', count(*), max(updated_at)) AS h
    FROM player_matchups GROUP BY game_id"""
MATCHUP_ROWS = """
    SELECT off_player_id, def_player_id, game_id::integer AS game,
           (partial_possessions * 10)::smallint AS possessions_x10, pts,
           def_team_id, ast, fg3m
    FROM player_matchups WHERE game_id = ANY(%s) ORDER BY game_id"""


class UnsafeTarget(RuntimeError):
    pass


@dataclass(frozen=True)
class Changes:
    table: str
    upserts: list[str]
    deletes: list[str]
    hashes: dict[str, str]


def plain_url(url: str) -> str:
    parsed = make_url(url).set(drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


def _identity(conn: psycopg.Connection) -> tuple[Any, ...]:
    return (
        conn.execute(
            "SELECT current_database(), system_identifier FROM pg_control_system()"
        ).fetchone()
        or ()
    )


def _tables(conn: psycopg.Connection) -> set[str]:
    rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {r[0] for r in rows}


def _guard(source: psycopg.Connection, target: psycopg.Connection) -> None:
    try:
        with target.transaction():
            same = _identity(source) == _identity(target)
    except psycopg.errors.InsufficientPrivilege:
        same = False
    if same:
        raise UnsafeTarget("The online database is the local database.")
    tables = _tables(target)
    if tables and "online_state" not in tables:
        raise UnsafeTarget("The online database holds tables this tool did not create.")


def build(source_url: str, target_url: str, manifest_path: Path) -> uuid.UUID:
    """Creates the copy's tables in an empty database, or recreates a copy built here before."""
    from alembic import command
    from alembic.config import Config

    target_plain = plain_url(target_url)
    with (
        psycopg.connect(plain_url(source_url), autocommit=True) as source,
        psycopg.connect(target_plain, autocommit=True) as target,
    ):
        _guard(source, target)
        if _tables(target):
            target.execute("DROP SCHEMA public CASCADE")
            target.execute("CREATE SCHEMA public")

    config = Config(str(BACKEND / "alembic.ini"))
    config.config_file_name = None
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    url = make_url(target_plain).set(drivername="postgresql+psycopg")
    config.set_main_option(
        "sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%")
    )
    command.upgrade(config, "head")

    build_id = uuid.uuid4()
    with psycopg.connect(target_plain) as target:
        target.execute(COMPACT_SCHEMA)
        target.execute(
            "INSERT INTO online_state SELECT %s, version_num, NULL FROM alembic_version",
            (build_id,),
        )
    manifest_path.unlink(missing_ok=True)
    with closing(_manifest(manifest_path)) as manifest, manifest:
        manifest.execute("INSERT INTO build VALUES (?)", (str(build_id),))
    return build_id


def _manifest(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS build (id TEXT);
        CREATE TABLE IF NOT EXISTS sent (tbl TEXT, k TEXT, h TEXT, PRIMARY KEY (tbl, k))
            WITHOUT ROWID;""")
    return conn


def _primary_key(conn: psycopg.Connection, table: str) -> list[str]:
    rows = conn.execute(
        """SELECT a.attname FROM pg_index i
           JOIN unnest(i.indkey) WITH ORDINALITY AS k (attnum, position) ON true
           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
           WHERE i.indrelid = %s::regclass AND i.indisprimary ORDER BY k.position""",
        (table,),
    ).fetchall()
    return [r[0] for r in rows]


def _columns(conn: psycopg.Connection, table: str) -> list[str]:
    rows = conn.execute(
        """SELECT attname FROM pg_attribute
           WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum""",
        (table,),
    ).fetchall()
    return [r[0] for r in rows]


def _value(table: str, column: str) -> sql.Composable:
    name = sql.Identifier(column)
    if column in KEEP_COLUMNS_NULL:
        return sql.SQL("NULL AS {}").format(name)
    if (table, column) == ("ingestion_runs", "error"):
        return sql.SQL("split_part({0}, ':', 1) AS {0}").format(name)
    return name


def _key(primary: list[str]) -> sql.Composable:
    parts = sql.SQL(", ").join(sql.SQL("{}::text").format(sql.Identifier(c)) for c in primary)
    return sql.SQL("concat_ws('|', {})").format(parts)


def _copy(
    source: psycopg.Connection, target: psycopg.Connection, query: Any, params: Any,
    into: sql.Composable,
) -> None:  # fmt: skip
    copy_out = sql.SQL("COPY ({}) TO STDOUT").format(query)
    copy_in = sql.SQL("COPY {} FROM STDIN").format(into)
    with (
        source.cursor() as reader,
        target.cursor() as writer,
        reader.copy(copy_out, params) as out,
        writer.copy(copy_in) as into_copy,
    ):
        for chunk in out:
            into_copy.write(chunk)


@dataclass(frozen=True)
class Table:
    """One table copied row by row, keyed by its primary key."""

    name: str
    target: str
    select: str
    columns: list[str]
    primary: list[str]

    def keys(self, source: psycopg.Connection) -> dict[str, str]:
        if self.name == "predictions":
            return dict(source.execute(FORECAST_KEYS).fetchall())
        compared = [c for c in self.columns if c not in IGNORED_CHANGES]
        query = sql.SQL("SELECT {}, md5(ROW({})::text) FROM ({}) q").format(
            _key(self.primary),
            sql.SQL(", ").join(sql.Identifier(c) for c in compared),
            sql.SQL(self.select),  # type: ignore[arg-type]
        )
        return dict(source.execute(query).fetchall())

    def rows(self) -> sql.Composable:
        if self.name == "predictions":
            return sql.SQL(FORECAST_ROWS)
        return sql.SQL("SELECT {} FROM ({}) q WHERE {} = ANY(%s)").format(
            sql.SQL(", ").join(_value(self.name, c) for c in self.columns),
            sql.SQL(self.select),  # type: ignore[arg-type]
            _key(self.primary),
        )

    def apply(
        self, source: psycopg.Connection, target: psycopg.Connection, changes: Changes
    ) -> None:
        name = sql.Identifier(self.target)
        columns = sql.SQL(", ").join(sql.Identifier(c) for c in self.columns)
        if changes.deletes:
            target.execute(
                sql.SQL("DELETE FROM {} WHERE {} = ANY(%s)").format(name, _key(self.primary)),
                (changes.deletes,),
            )
        if not changes.upserts:
            return
        staging = sql.Identifier(f"staging_{self.target}")
        target.execute(
            sql.SQL("CREATE TEMP TABLE {} ON COMMIT DROP AS SELECT {} FROM {} WITH NO DATA").format(
                staging, columns, name
            )
        )
        _copy(source, target, self.rows(), (changes.upserts,), sql.SQL("{}").format(staging))
        updated = sql.SQL(", ").join(
            sql.SQL("{0} = excluded.{0}").format(sql.Identifier(c))
            for c in self.columns
            if c not in self.primary
        )
        target.execute(
            sql.SQL(
                "INSERT INTO {} ({}) SELECT {} FROM {} ON CONFLICT ({}) DO UPDATE SET {}"
            ).format(
                name,
                columns,
                columns,
                staging,
                sql.SQL(", ").join(sql.Identifier(c) for c in self.primary),
                updated,
            )  # fmt: skip
        )


@dataclass(frozen=True)
class Matchups:
    """Who guarded whom, replaced a whole game at a time."""

    name: str = "player_matchups"

    def keys(self, source: psycopg.Connection) -> dict[str, str]:
        return dict(source.execute(MATCHUP_KEYS).fetchall())

    def apply(
        self, source: psycopg.Connection, target: psycopg.Connection, changes: Changes
    ) -> None:
        games = [int(k) for k in (*changes.upserts, *changes.deletes)]
        known = target.execute(
            "DELETE FROM online_matchup_games WHERE game = ANY(%s) RETURNING game", (games,)
        ).fetchall()
        if known:
            target.execute(
                "DELETE FROM online_matchups WHERE game = ANY(%s)", ([r[0] for r in known],)
            )
        if not changes.upserts:
            return
        columns = "off_player_id, def_player_id, game, possessions_x10, pts, def_team_id, ast, fg3m"
        into = sql.SQL("online_matchups ({})").format(sql.SQL(columns))  # type: ignore[arg-type]
        _copy(source, target, sql.SQL(MATCHUP_ROWS), (changes.upserts,), into)
        target.execute(
            "INSERT INTO online_matchup_games SELECT unnest(%s::integer[])",
            ([int(k) for k in changes.upserts],),
        )


@dataclass(frozen=True)
class Artifacts:
    """The active release's model files, so forecasts can be made while this machine sleeps."""

    directory: Path
    name: str = "online_artifacts"

    def keys(self, source: psycopg.Connection) -> dict[str, str]:
        rows = source.execute(
            """SELECT v.artifact_path, v.artifact_sha256 FROM model_versions v
               JOIN model_releases r ON r.id = v.release_id
               WHERE r.status = 'active' AND v.is_selected"""
        ).fetchall()
        return {path: sha for path, sha in rows if (self.directory / path).is_file()}

    def apply(
        self, source: psycopg.Connection, target: psycopg.Connection, changes: Changes
    ) -> None:
        for path in changes.upserts:
            target.execute(
                """INSERT INTO online_artifacts VALUES (%s, %s)
                   ON CONFLICT (path) DO UPDATE SET data = excluded.data""",
                (path, (self.directory / path).read_bytes()),
            )


def _datasets(
    source: psycopg.Connection, artifacts: Path | None
) -> Iterator[Table | Matchups | Artifacts]:
    for name in FULL_TABLES:
        select = f"SELECT * FROM {name}"
        yield Table(name, name, select, _columns(source, name), _primary_key(source, name))
    for name, select in (("live_box_scores", LIVE_BOXES), ("ingestion_runs", RUNS)):
        yield Table(name, name, select, _columns(source, name), _primary_key(source, name))
    columns = [
        "id", "player_id", "game_id", "release_id", "kind", "data_cutoff_at", "created_at",
        "double_double_probability", "feature_snapshot", "explanation",
        "feature_snapshot_sha256", "point", "lower", "upper",
        "actual", "evaluated_at",
    ]  # fmt: skip
    yield Table("predictions", "online_forecasts", "", columns, ["id"])
    yield Matchups()
    if artifacts is not None:
        yield Artifacts(artifacts)


def _changes(manifest: sqlite3.Connection, table: str, current: dict[str, str]) -> Changes:
    sent = dict(manifest.execute("SELECT k, h FROM sent WHERE tbl = ?", (table,)).fetchall())
    upserts = [k for k, h in current.items() if sent.get(k) != h]
    deletes = [k for k in sent if k not in current]
    return Changes(table, upserts, deletes, {k: current[k] for k in upserts})


def _pending(
    source: psycopg.Connection, manifest: sqlite3.Connection, artifacts: Path | None
) -> list[tuple[Table | Matchups | Artifacts, Changes]]:
    datasets = list(_datasets(source, artifacts))
    batches = [(d, _changes(manifest, d.name, d.keys(source))) for d in datasets]
    return [(d, c) for d, c in batches if c.upserts or c.deletes]


def _connect_source(source_url: str) -> psycopg.Connection:
    source = psycopg.connect(plain_url(source_url), options="-c timezone=UTC")
    source.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    source.read_only = True
    return source


def push(
    source_url: str,
    target_url: str,
    manifest_path: Path,
    now: datetime | None = None,
    artifacts: Path | None = None,
) -> dict[str, dict[str, int]]:
    """Sends every change since the last push and returns the rows sent and removed per table."""
    if not manifest_path.exists():
        raise UnsafeTarget("The online copy has not been built from this machine yet.")
    with closing(_manifest(manifest_path)) as manifest:
        with _connect_source(source_url) as source:
            if not _pending(source, manifest, artifacts):
                return {}
        with psycopg.connect(plain_url(target_url), connect_timeout=30) as target:
            target.execute("SET LOCAL timezone TO 'UTC'")
            lock(target)
            build_id = manifest.execute("SELECT id FROM build").fetchone()
            state = target.execute("SELECT build_id::text FROM online_state FOR UPDATE").fetchone()
            if build_id is None or state != build_id:
                raise UnsafeTarget("The online copy was built elsewhere; rebuild it from here.")
            take_back(plain_url(source_url), target, manifest)
            with _connect_source(source_url) as source:
                batches = _pending(source, manifest, artifacts)
                for dataset, changes in batches:
                    dataset.apply(source, target, changes)
            target.execute(
                """UPDATE online_state
                   SET pushed_at = %s, standby_since = NULL, standby_at = NULL""",
                (now or datetime.now(UTC),),
            )
        if sum(len(c.upserts) for _, c in batches) >= ANALYZE_AFTER:
            with psycopg.connect(plain_url(target_url), autocommit=True) as target:
                target.execute("ANALYZE")
        with manifest:
            for _, changes in batches:
                manifest.executemany(
                    "DELETE FROM sent WHERE tbl = ? AND k = ?",
                    [(changes.table, k) for k in changes.deletes],
                )
                manifest.executemany(
                    "INSERT OR REPLACE INTO sent VALUES (?, ?, ?)",
                    [(changes.table, k, h) for k, h in changes.hashes.items()],
                )
    return {c.table: {"sent": len(c.upserts), "removed": len(c.deletes)} for _, c in batches}


def next_push_in(source_url: str) -> timedelta:
    """A few minutes while a game is on or about to start, an hour otherwise: the online database
    sleeps between pushes, and its free compute is counted by the hours it is awake."""
    with psycopg.connect(plain_url(source_url)) as conn:
        active = conn.execute(
            """SELECT EXISTS (SELECT 1 FROM games WHERE status = 'in_progress'
               OR (status IN ('scheduled', 'delayed')
                   AND tipoff_at BETWEEN now() - interval '3 hours' AND now() + %s))""",
            (LIVE_LEAD,),
        ).fetchone()
    return LIVE_PUSH_INTERVAL if active and active[0] else IDLE_PUSH_INTERVAL


RETRY_AFTER = timedelta(minutes=5)


def run_forever(source_url: str, target_url: str, manifest_path: Path, artifacts: Path) -> None:
    while True:
        try:
            sent = push(source_url, target_url, manifest_path, artifacts=artifacts)
            log.info("online copy pushed", extra={"tables": sent})
            wait = next_push_in(source_url)
        except UnsafeTarget:
            raise
        except Exception as error:
            detail = str(error) if isinstance(error, NotReady) else None
            log.warning(
                "online push failed", extra={"error": type(error).__name__, "detail": detail}
            )
            wait = RETRY_AFTER
        time.sleep(wait.total_seconds())
