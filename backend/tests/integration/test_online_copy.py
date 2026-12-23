from datetime import UTC, datetime

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.main import create_app
from app.online import push
from app.services import prediction_lifecycle
from tests.api.conftest import NOW, STAR
from tests.api.test_predictions import NEXT_GAME, client, league, serving  # noqa: F401
from tests.conftest import TEST_URL, _recreate_database

pytestmark = pytest.mark.integration
ONLINE_URL = make_url(TEST_URL).set(database=f"{make_url(TEST_URL).database}_online")
SOURCE = make_url(TEST_URL).render_as_string(hide_password=False)
TARGET = ONLINE_URL.render_as_string(hide_password=False)


@pytest.fixture
def copy(serving, league, tmp_path):  # noqa: F811
    _recreate_database(TARGET)
    manifest = tmp_path / "online.sqlite"
    push.build(SOURCE, TARGET, manifest)
    return manifest


@pytest.fixture
def online_client(copy, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "read_only", True)
    engine = create_engine(TARGET, execution_options={"postgresql_readonly": True})
    app = create_app(engine)
    app.state.api.clock = lambda: NOW
    app.state.api.artifacts_dir = tmp_path / "no-models-here"
    with TestClient(app) as test_client:
        yield test_client
    engine.dispose()


def _online(statement: str) -> list[tuple]:
    with psycopg.connect(push.plain_url(TARGET)) as conn:
        return conn.execute(statement).fetchall()


def test_a_push_sends_changes_once_and_then_nothing(copy, league):  # noqa: F811
    first = push.push(SOURCE, TARGET, copy, NOW)
    assert first["players"]["sent"] > 0 and first["games"]["sent"] > 0
    assert push.push(SOURCE, TARGET, copy, NOW) == {}

    with league.begin() as conn:
        conn.execute(text("UPDATE players SET position = 'F-C' WHERE id = :p"), {"p": STAR})
        conn.execute(text("UPDATE players SET updated_at = now()"))
    assert push.push(SOURCE, TARGET, copy, NOW) == {"players": {"sent": 1, "removed": 0}}
    assert _online(f"SELECT position FROM players WHERE id = {STAR}") == [("F-C",)]


def test_matchups_keep_their_values_and_replace_a_corrected_game(copy, league):  # noqa: F811
    with league.begin() as conn:
        game, home, away = conn.execute(
            text("SELECT id, home_team_id, away_team_id FROM games WHERE status = 'final' LIMIT 1")
        ).one()
        conn.execute(
            text("""INSERT INTO player_matchups (game_id, off_player_id, def_player_id, off_team_id,
                    def_team_id, seconds, partial_possessions, pts, ast, tov, fgm, fga, fg3m, fg3a,
                    source_endpoint)
                    VALUES (:g, :p, 201, :h, :a, 60, 12.7, 9, 0, 0, 0, 0, 0, 0, 'test')"""),
            {"g": game, "p": STAR, "h": home, "a": away},
        )
    push.push(SOURCE, TARGET, copy, NOW)
    read = "SELECT game_id, def_team_id, partial_possessions::float, pts FROM player_matchups"
    assert _online(read) == [(game, away, 12.7, 9)]

    with league.begin() as conn:
        conn.execute(text("UPDATE player_matchups SET pts = 11, updated_at = now()"))
    push.push(SOURCE, TARGET, copy, NOW)
    assert _online(read) == [(game, away, 12.7, 11)]


def test_the_online_site_shows_the_stored_forecast_and_never_makes_one(
    serving, copy, online_client  # noqa: F811
):  # fmt: skip
    body = {"player_id": STAR, "game_id": NEXT_GAME.id}
    push.push(SOURCE, TARGET, copy, NOW)
    missing = online_client.post("/api/v1/predictions", json=body)
    assert (missing.status_code, missing.json()["error"]["code"]) == (422, "not_forecast_yet")

    get_settings().read_only = False
    made = serving.post("/api/v1/predictions", json=body).json()
    get_settings().read_only = True
    push.push(SOURCE, TARGET, copy, NOW)
    shown = online_client.post("/api/v1/predictions", json=body)
    assert shown.status_code == 200
    assert shown.json() == made


def test_scored_forecasts_match_the_full_database(serving, league, copy, monkeypatch):  # noqa: F811
    serving.post("/api/v1/predictions", json={"player_id": STAR, "game_id": NEXT_GAME.id})
    with league.begin() as conn:
        conn.execute(text("UPDATE games SET status = 'final' WHERE id = :g"), {"g": NEXT_GAME.id})
        conn.execute(
            text("""INSERT INTO player_game_stats
                    SELECT (jsonb_populate_record(
                        s, jsonb_build_object('game_id', CAST(:g AS text)))).*
                    FROM player_game_stats s WHERE player_id = :p LIMIT 1"""),
            {"g": NEXT_GAME.id, "p": STAR},
        )
    with Session(league) as session, session.begin():
        assert prediction_lifecycle.score_game(session, NEXT_GAME.id, NOW) == 8
    push.push(SOURCE, TARGET, copy, NOW)
    for table, order in (("prediction_values", "stat"), ("prediction_evaluations", "stat")):
        columns = (
            "stat::text, point, lower, upper, interval_level"
            if table == "prediction_values"
            else "stat::text, actual, abs_error, within_interval, evaluated_at"
        )
        query = f"SELECT {columns} FROM {table} ORDER BY {order}"
        with league.connect() as conn:
            assert _online(query) == [tuple(r) for r in conn.execute(text(query))]


def test_a_database_it_did_not_build_is_never_touched(league, tmp_path):  # noqa: F811
    manifest = tmp_path / "online.sqlite"
    with pytest.raises(push.UnsafeTarget):
        push.build(SOURCE, SOURCE, manifest)
    _recreate_database(TARGET)
    with psycopg.connect(push.plain_url(TARGET)) as conn:
        conn.execute("CREATE TABLE keep_me (id int)")
    with pytest.raises(push.UnsafeTarget):
        push.build(SOURCE, TARGET, manifest)
    assert _online("SELECT count(*) FROM keep_me") == [(0,)]


def test_pushes_come_every_few_minutes_only_around_games(league):  # noqa: F811
    assert push.next_push_in(SOURCE) == push.IDLE_PUSH_INTERVAL
    with league.begin() as conn:
        conn.execute(
            text("UPDATE games SET status = 'scheduled', tipoff_at = :t WHERE id = :g"),
            {"t": datetime.now(UTC), "g": NEXT_GAME.id},
        )
    assert push.next_push_in(SOURCE) == push.LIVE_PUSH_INTERVAL
