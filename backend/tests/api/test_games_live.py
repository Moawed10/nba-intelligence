from datetime import date, datetime

import pytest
from sqlalchemy.orm import Session

from app.ingestion import jobs
from app.models import Game, GameStatus, LiveBoxScore
from tests.api.conftest import NOW, SCHEDULED
from tests.fixtures import FakeSource, scoreboard

pytestmark = pytest.mark.integration


@pytest.fixture
def live_game(client, loaded):
    game = SCHEDULED[0]
    source = FakeSource(live_frames=scoreboard([game], 2, "Q3 5:12", 61, 58))
    jobs.poll_live_scores(loaded, source, [date.fromisoformat(game.date)], NOW)
    return game


def test_a_live_game_reports_its_score_and_clock(client, live_game):
    body = client.get(f"/api/v1/games/{live_game.id}").json()
    assert body["status"] == "in_progress" and body["live_status"] == "Q3 5:12"
    assert (body["home"]["score"], body["away"]["score"]) == (61, 58)


def test_the_overview_lists_live_games_apart_from_upcoming_ones(client, live_game):
    body = client.get("/api/v1/overview").json()
    assert [g["id"] for g in body["live"]] == [live_game.id]
    assert live_game.id not in [g["id"] for g in body["upcoming"]]


def test_other_games_have_no_live_status(client):
    body = client.get("/api/v1/overview").json()
    assert body["live"] == []
    assert {g["live_status"] for g in [*body["upcoming"], *body["recent"]]} == {None}


def test_a_stopped_clock_says_why_only_while_the_game_is_live(client, loaded, live_game):
    with Session(loaded) as s, s.begin():
        game = s.get(Game, live_game.id)
        stoppage = {"reason": "foul", "team_id": live_game.home}
        game.provider_status = {**game.provider_status, "stoppage": stoppage}
    body = client.get(f"/api/v1/games/{live_game.id}").json()
    assert body["live_stoppage"] == {"reason": "foul", "team_id": live_game.home}
    overview = client.get("/api/v1/overview").json()
    assert overview["live"][0]["live_stoppage"]["reason"] == "foul"

    with Session(loaded) as s, s.begin():
        s.get(Game, live_game.id).status = GameStatus.final
    assert client.get(f"/api/v1/games/{live_game.id}").json()["live_stoppage"] is None


def test_a_live_game_says_when_the_live_feed_last_answered(client, loaded, live_game):
    assert client.get(f"/api/v1/games/{live_game.id}").json()["live_checked_at"] is None
    snapshot = {"period": 2, "clock": "5:12", "data": {"teams": []}, "source_endpoint": "test"}
    with Session(loaded) as s, s.begin():
        s.add(LiveBoxScore(game_id=live_game.id, observed_at=NOW, updated_at=NOW, **snapshot))
    body = client.get(f"/api/v1/games/{live_game.id}").json()
    assert datetime.fromisoformat(body["live_checked_at"]) == NOW
    overview = client.get("/api/v1/overview").json()
    assert overview["live"][0]["live_checked_at"] == body["live_checked_at"]

    with Session(loaded) as s, s.begin():
        s.get(Game, live_game.id).status = GameStatus.final
    assert client.get(f"/api/v1/games/{live_game.id}").json()["live_checked_at"] is None
