from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.ingestion.client import NonRetryableSourceError
from app.ingestion.live_boxscore import STATS
from app.main import create_app
from app.online import push, standby
from app.online.handover import NotReady
from app.services import prediction_lifecycle
from tests.api.conftest import NOW, STAR
from tests.api.test_predictions import NEXT_GAME, client, league, serving  # noqa: F401
from tests.conftest import TEST_URL, _recreate_database
from tests.fixtures import ABBR, BOX, player_id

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


class Feed:
    def __init__(self, games):
        self.games = games

    def fetch_schedule(self):
        days = [
            {
                "games": [
                    {
                        "gameId": g.id,
                        "gameStatus": 3,
                        "gameStatusText": "Final",
                        "gameDateEst": f"{g.date}T00:00:00Z",
                        "gameDateTimeUTC": f"{g.date}T00:30:00Z",
                        "postponedStatus": "N",
                        "homeTeam": {"teamId": g.home, "score": 60},
                        "awayTeam": {"teamId": g.away, "score": 55},
                    }
                    for g in self.games
                ]
            }
        ]
        return {"leagueSchedule": {"gameDates": days}}

    def fetch_live(self, endpoint_cls, game_id):
        game = next((g for g in self.games if g.id == game_id), None)
        if game is None:
            raise NonRetryableSourceError("HTTP 403")

        def line(scale, minutes, extra):
            stats = {theirs: BOX[ours.upper()] * scale for ours, theirs in STATS.items()}
            stats |= {"reboundsPersonal": stats["reboundsTotal"]}
            return stats | {"turnoversTotal": stats["turnovers"], "minutes": minutes, **extra}

        def side(team, score):
            return {
                "teamId": team,
                "teamTricode": ABBR[team],
                "score": score,
                "statistics": line(5, "PT240M00.00S", {}),
                "players": [
                    {
                        "personId": player_id(team, slot),
                        "name": f"Test Player {slot}",
                        "played": "1",
                        "statistics": line(1, "PT48M00.00S", {"plusMinusPoints": 0.0}),
                    }
                    for slot in range(5)
                ],
            }

        home, away = side(game.home, BOX["PTS"] * 5), side(game.away, BOX["PTS"] * 5 - 1)
        away["score"] = BOX["PTS"] * 5 - 1
        return {
            "game": {
                "gameId": game_id,
                "gameStatus": 3,
                "gameEt": f"{game.date}T19:30:00-05:00",
                "homeTeam": home,
                "awayTeam": away,
            }
        }


def _standby(now, games=(NEXT_GAME,)):
    return standby.run(TARGET, Feed(list(games)), injuries=lambda: {"injuries": []}, now=now)


def test_the_standby_stays_out_of_the_way_while_pushes_arrive(copy):
    push.push(SOURCE, TARGET, copy, NOW)
    assert _standby(NOW + timedelta(minutes=60))["status"] == "not needed"
    assert _online("SELECT standby_since FROM online_state") == [(None,)]


def test_the_standby_finishes_games_and_the_main_machine_wins_when_it_returns(
    serving, league, copy  # noqa: F811
):  # fmt: skip
    body = {"player_id": STAR, "game_id": NEXT_GAME.id}
    serving.post("/api/v1/predictions", json=body)
    push.push(SOURCE, TARGET, copy, NOW)
    later = datetime.fromisoformat(f"{NEXT_GAME.date}T06:00:00+00:00")

    first = _standby(later)
    assert "failed" not in first and first["box_scores"] == 1
    lines = f"SELECT pts, minutes::int FROM player_game_stats WHERE game_id = '{NEXT_GAME.id}'"
    assert _online(lines) == [(BOX["PTS"], 48)] * 10
    assert _online("SELECT count(*) FROM prediction_evaluations") == [(0,)]

    with psycopg.connect(push.plain_url(TARGET)) as conn:
        conn.execute(
            """UPDATE player_game_stats SET updated_at = now() - interval '1 hour'
               WHERE game_id = %s""",
            (NEXT_GAME.id,),
        )
        conn.execute("UPDATE online_state SET standby_since = now() - interval '2 hours'")
    second = _standby(later + timedelta(hours=2))
    assert (second["settled"], second["scored_forecasts"]) == (1, 1)
    assert _online("SELECT count(*) FROM prediction_evaluations") == [(8,)]

    with league.begin() as conn:
        conn.execute(text("UPDATE players SET position = 'G' WHERE id = :p"), {"p": STAR})
    with pytest.raises(NotReady):
        push.push(SOURCE, TARGET, copy, NOW)
    with league.begin() as conn:
        for job in ("schedule", "game_logs"):
            conn.execute(
                text("""INSERT INTO ingestion_runs (job, params, status, started_at)
                        VALUES (:j, '{}', 'succeeded', :t)"""),
                {"j": job, "t": later + timedelta(hours=3)},
            )
    push.push(SOURCE, TARGET, copy, NOW)
    with league.connect() as conn:
        for table in ("games", "player_game_stats", "team_game_stats"):
            key = "id" if table == "games" else "game_id"
            query = f"SELECT {key}, count(*) FROM {table} GROUP BY 1 ORDER BY 1"
            assert _online(query) == [tuple(r) for r in conn.execute(text(query))]
        status = f"SELECT status::text FROM games WHERE id = '{NEXT_GAME.id}'"
        assert _online(status) == [tuple(r) for r in conn.execute(text(status))]


def test_forecasts_made_while_asleep_come_home(serving, league, copy, tmp_path):  # noqa: F811
    push.push(SOURCE, TARGET, copy, NOW, artifacts=tmp_path)
    now = datetime.fromisoformat(f"{NEXT_GAME.date}T00:00:00+00:00")
    report = _standby(now, games=())
    assert report["slate_forecasts"] > 0
    made = _online("SELECT id FROM predictions WHERE kind = 'pregame' ORDER BY id")
    with league.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM predictions")).scalar() == 0
        for job in ("schedule", "game_logs"):
            conn.execute(
                text("""INSERT INTO ingestion_runs (job, params, status, started_at)
                        VALUES (:j, '{}', 'succeeded', :t)"""),
                {"j": job, "t": now + timedelta(hours=1)},
            )
    push.push(SOURCE, TARGET, copy, NOW, artifacts=tmp_path)
    with league.connect() as conn:
        home = conn.execute(text("SELECT id FROM predictions ORDER BY id")).all()
        assert [tuple(r) for r in home] == made == _online("SELECT id FROM predictions ORDER BY id")
        values = "SELECT prediction_id, stat::text, point FROM prediction_values ORDER BY 1, 2"
        assert _online(values) == [tuple(r) for r in conn.execute(text(values))]
