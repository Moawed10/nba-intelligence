"""Live scores read straight from cdn.nba.com for the online site, where the database may be minutes
behind. One fetch serves every visitor for a few seconds; the browser never calls the NBA."""

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from app.api.errors import ApiError
from app.ingestion.client import NBAStatsClient, StatsSource, StatsSourceError
from app.ingestion.live_boxscore import box_snapshot
from app.ingestion.transforms import (
    LiveGame,
    live_clock_at,
    transform_live_boxscore,
    transform_live_scoreboard,
    transform_stoppage,
)
from app.models import GameStatus

log = logging.getLogger(__name__)

FEED_TTL_SECONDS = 4.0
SCOREBOARD_TTL_SECONDS = 30.0
WORKERS = 8


def live_client() -> StatsSource:
    return NBAStatsClient(max_attempts=1, timeout=5.0, interval=0.0)


@dataclass(frozen=True)
class FeedGame:
    game: LiveGame
    home_team_id: int
    away_team_id: int
    checked_at: datetime


@dataclass
class LiveFeed:
    client: StatsSource = field(default_factory=live_client)
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _board: tuple[float, dict[str, Any]] | None = None
    _games: tuple[float, dict[str, FeedGame]] | None = None
    _boxes: dict[str, tuple[float, datetime, dict[str, Any]]] = field(default_factory=dict)
    _held: dict[str, tuple[int, int]] = field(default_factory=dict)

    def games(self) -> dict[str, FeedGame]:
        """Every game on the NBA's scoreboard that has started, with its score and clock now."""
        with self._lock:
            if self._games and self.clock() - self._games[0] < FEED_TTL_SECONDS:
                return self._games[1]
            games = self._read()
            self._games = (self.clock(), games)
            return games

    def box(self, game_id: str) -> tuple[datetime, dict[str, Any]] | None:
        """The box score of a game under way or just finished; None before tip-off or if refused."""
        with self._lock:
            stored = self._boxes.get(game_id)
            if stored and self.clock() - stored[0] < FEED_TTL_SECONDS:
                return stored[1], stored[2]
            if game_id not in {g["gameId"] for g in self._scoreboard()}:
                return None
            payload = self._fetch_box(game_id)
        if payload is None:
            return None
        snapshot = box_snapshot(payload)
        return (self.now(), snapshot) if any(t["players"] for t in snapshot["teams"]) else None

    def _scoreboard(self) -> list[dict[str, Any]]:
        from nba_api.live.nba.endpoints.scoreboard import ScoreBoard

        if self._board is None or self.clock() - self._board[0] >= SCOREBOARD_TTL_SECONDS:
            try:
                self._board = (self.clock(), self.client.fetch_live(ScoreBoard))
            except StatsSourceError as error:
                log.warning("live scoreboard refused", extra={"detail": str(error)[:200]})
                raise ApiError(
                    503, "live_feed_unavailable", "Live scores are not available right now."
                ) from None
        return (self._board[1].get("scoreboard") or {}).get("games") or []

    def _fetch_box(self, game_id: str) -> dict[str, Any] | None:
        from nba_api.live.nba.endpoints.boxscore import BoxScore

        try:
            payload = self.client.fetch_live(BoxScore, game_id=game_id)
        except StatsSourceError:
            return None
        self._boxes[game_id] = (self.clock(), self.now(), box_snapshot(payload))
        return payload

    def _started(self, game: dict[str, Any]) -> bool:
        if game.get("gameStatus") != 1:
            return True
        try:
            tipoff = datetime.fromisoformat(str(game["gameTimeUTC"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            return False
        return tipoff <= self.now()

    def _read(self) -> dict[str, FeedGame]:
        board = self._scoreboard()
        _, seen = transform_live_scoreboard({"scoreboard": {"games": board}})
        teams = {
            g["gameId"]: (g["homeTeam"]["teamId"], g["awayTeam"]["teamId"])
            for g in board
            if self._started(g)
        }
        following = [g for g in teams if g not in seen or seen[g].status != GameStatus.final]
        with ThreadPoolExecutor(WORKERS) as pool:
            fresh = dict(zip(following, pool.map(self._follow, following), strict=True))
        out = {}
        for game_id, (home, away) in teams.items():
            game = fresh.get(game_id) or seen.get(game_id)
            if game is not None and game.status != GameStatus.scheduled:
                out[game_id] = FeedGame(game, home, away, self.now())
        return out

    def _follow(self, game_id: str) -> LiveGame | None:
        payload = self._fetch_box(game_id)
        if payload is None:
            return None
        game = transform_live_boxscore(payload).get(game_id)
        at = live_clock_at(payload)
        held = at is not None and self._held.get(game_id) == at
        if at is not None:
            self._held[game_id] = at
        if game is None or not held or game.status != GameStatus.in_progress:
            return game
        return replace(game, stoppage=self._stoppage(game_id, at))

    def _stoppage(self, game_id: str, at: tuple[int, int] | None) -> dict[str, Any] | None:
        from nba_api.live.nba.endpoints.playbyplay import PlayByPlay

        if at is None:
            return None
        try:
            return transform_stoppage(self.client.fetch_live(PlayByPlay, game_id=game_id), at)
        except StatsSourceError:
            return None
