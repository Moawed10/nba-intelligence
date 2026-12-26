import type { GameSummary, LiveScore } from "@/lib/api/types";

export const ONLINE_COPY = process.env.NEXT_PUBLIC_ONLINE_COPY === "true";
export const LIVE_POLL_MS = 5_000;
export const PAGE_POLL_MS = ONLINE_COPY ? 180_000 : LIVE_POLL_MS;
export const LIVE_BOX_POLL_MS = 30_000;
const CURRENT_MS = 60_000;
export const IDLE_POLL_MS = 60_000;
const LONGEST_GAME_MS = 6 * 60 * 60_000;
const BEFORE_TIPOFF_MS = 15 * 60_000;

export function isLive(game: GameSummary): boolean {
  if (game.status !== "in_progress") return false;
  return !game.tipoff_at || Date.now() - Date.parse(game.tipoff_at) < LONGEST_GAME_MS;
}

export function shouldFollow(game: GameSummary): boolean {
  if (isLive(game)) return true;
  if (game.status !== "scheduled" || !game.tipoff_at) return false;
  const untilTipoff = Date.parse(game.tipoff_at) - Date.now();
  return untilTipoff < BEFORE_TIPOFF_MS && untilTipoff > -LONGEST_GAME_MS;
}

export function stoppageText(game: GameSummary): string | null {
  const stoppage = game.live_stoppage;
  if (!stoppage) return null;
  const team = [game.home.team, game.away.team].find((t) => t.id === stoppage.team_id)?.name;
  switch (stoppage.reason) {
    case "timeout":
      return team ? `${team} timeout` : "Timeout";
    case "foul":
      return team ? `Foul on the ${team}` : "Foul";
    case "free_throws":
      return team ? `${team} free throws` : "Free throws";
    case "review":
      return "Replay review";
  }
}

export const LIVE_DELAYED_MS = ONLINE_COPY ? 10 * 60_000 : 120_000;

/** The live feed answers every few seconds, timeouts and halftime included, so a game it hasn't
 * answered for in two minutes shows its last score as delayed rather than as current. */
export function isDelayed(game: GameSummary, now: number): boolean {
  if (game.status !== "in_progress" || !game.live_checked_at) return false;
  return now - Date.parse(game.live_checked_at) > LIVE_DELAYED_MS;
}

export function updatedAgo(game: GameSummary, now: number): string | null {
  if (!ONLINE_COPY || !isLive(game) || !game.live_checked_at) return null;
  const age = now - Date.parse(game.live_checked_at);
  return age < CURRENT_MS ? null : `updated ${Math.floor(age / 60_000)} min ago`;
}

export function mergeLive(games: GameSummary[], scores: LiveScore[] | undefined): GameSummary[] {
  if (!scores?.length) return games;
  const byId = new Map(scores.map((s) => [s.id, s]));
  return games.map((game) => {
    const score = byId.get(game.id);
    if (!score || game.status === "final") return game;
    return {
      ...game,
      status: score.status,
      live_status: score.live_status,
      live_stoppage: score.live_stoppage,
      live_checked_at: score.live_checked_at,
      home: { ...game.home, score: score.home_score ?? game.home.score },
      away: { ...game.away, score: score.away_score ?? game.away.score },
    };
  });
}

export function liveLabel(game: GameSummary, delayed = false, updated: string | null = null): string {
  if (!isLive(game)) return "Waiting for the final score";
  const why = delayed ? "updates delayed" : stoppageText(game);
  const parts = ["Live", game.live_status, why, delayed ? null : updated].filter(Boolean);
  return parts.join(" · ");
}

const CLOCK = /^(.*\S)\s+(\d{1,2}):(\d{2})$/;
export const CLOCK_COAST_MS = 12_000;

export type LiveClock = { period: string; seconds: number };

export function parseLiveClock(status: string | null | undefined): LiveClock | null {
  const match = status ? CLOCK.exec(status.trim()) : null;
  if (!match) return null;
  return { period: match[1], seconds: Number(match[2]) * 60 + Number(match[3]) };
}

export function formatLiveClock({ period, seconds }: LiveClock): string {
  return `${period} ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

/**
 * The feed stamps the clock at each play, so between plays the shown clock runs on from the last
 * stamp, but only once the clock has been seen moving. During play a new stamp comes every few
 * seconds; none for CLOCK_COAST_MS means a timeout or free throws, so the clock goes back to the
 * last stamp instead of resting on a time the game never reached.
 */
export function runningClock(
  latest: LiveClock,
  previous: LiveClock | null,
  sinceLatestMs: number,
): LiveClock {
  const moving = previous !== null && previous.period === latest.period && previous.seconds > latest.seconds;
  if (!moving || sinceLatestMs > CLOCK_COAST_MS) return latest;
  const elapsed = Math.floor(Math.max(sinceLatestMs, 0) / 1000);
  return { period: latest.period, seconds: Math.max(latest.seconds - elapsed, 0) };
}
