from datetime import UTC, datetime

import pytest

from app.api.errors import ApiError
from app.ingestion.client import NonRetryableSourceError
from app.models import GameStatus
from app.services.live_feed import LiveFeed
from tests.fixtures import FixtureGame, live_board, live_box

GAME = FixtureGame(1, "2099-11-10", home=1, away=2)
NOW = datetime(2099, 11, 11, 1, tzinfo=UTC)


class Source:
    def __init__(self):
        self.calls = []
        self.box = live_box(GAME, 2, "Q2 7:01", 30, 28, "PT07M01.00S")
        game = self.box["game"]
        game["period"] = 2
        for side in ("homeTeam", "awayTeam"):
            game[side] = {**game[side], "players": []}
        self.refused = False

    def fetch_live(self, endpoint_cls, **params):
        name = endpoint_cls.__name__
        self.calls.append(name)
        if self.refused:
            raise NonRetryableSourceError("HTTP 403")
        if name == "BoxScore":
            return self.box
        if name == "PlayByPlay":
            action = {"orderNumber": 1, "period": 2, "clock": "PT07M01.00S",
                      "actionType": "timeout", "teamId": 2}  # fmt: skip
            return {"game": {"actions": [action]}}
        return live_board([GAME], 2, "2nd Qtr", 20, 20, "PT09M00.00S")


@pytest.fixture
def feed():
    ticks = [0.0]
    feed = LiveFeed(client=Source(), clock=lambda: ticks[0], now=lambda: NOW)
    feed.ticks = ticks
    return feed


def test_every_visitor_within_a_few_seconds_shares_one_reading(feed):
    first = feed.games()
    assert first[GAME.id].game.scores == {1: 30, 2: 28}
    assert first[GAME.id].game.status_text == "Q2 7:01"
    calls = list(feed.client.calls)
    assert feed.games() is first and feed.client.calls == calls


def test_a_clock_that_has_not_moved_says_why(feed):
    assert feed.games()[GAME.id].game.stoppage is None
    assert "PlayByPlay" not in feed.client.calls
    feed.ticks[0] = 5.0
    assert feed.games()[GAME.id].game.stoppage == {"reason": "timeout", "team_id": 2}


def test_only_games_on_the_scoreboard_can_be_asked_for(feed):
    assert feed.box("0099999999") is None
    assert "BoxScore" not in feed.client.calls


def test_a_refused_feed_is_an_error_the_site_can_fall_back_from(feed):
    feed.client.refused = True
    with pytest.raises(ApiError) as error:
        feed.games()
    assert error.value.status == 503


def test_a_final_game_is_reported_as_final(feed):
    feed.client.box["game"] |= {"gameStatus": 3, "gameStatusText": "Final"}
    assert feed.games()[GAME.id].game.status == GameStatus.final
