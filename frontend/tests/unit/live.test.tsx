import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveLabel } from "@/components/data/live-label";
import type { GameSummary } from "@/lib/api/types";
import {
  CLOCK_COAST_MS,
  formatLiveClock,
  isDelayed,
  LIVE_DELAYED_MS,
  liveLabel,
  parseLiveClock,
  runningClock,
  stoppageText,
} from "@/lib/live";

describe("live clock", () => {
  it("reads the period and the time left from the live status", () => {
    expect(parseLiveClock("Q2 6:25")).toEqual({ period: "Q2", seconds: 385 });
    expect(parseLiveClock("OT1 0:04")).toEqual({ period: "OT1", seconds: 4 });
    expect(parseLiveClock("Half")).toBeNull();
    expect(parseLiveClock(null)).toBeNull();
    expect(formatLiveClock({ period: "Q4", seconds: 65 })).toBe("Q4 1:05");
  });

  it("runs down only after the clock has been seen moving", () => {
    const latest = { period: "Q2", seconds: 385 };
    expect(runningClock(latest, null, 5_000)).toEqual(latest);
    expect(runningClock(latest, { period: "Q2", seconds: 385 }, 5_000)).toEqual(latest);
    expect(runningClock(latest, { period: "Q1", seconds: 3 }, 5_000)).toEqual(latest);
    expect(runningClock(latest, { period: "Q2", seconds: 400 }, 5_400).seconds).toBe(380);
  });

  it("goes back to the last stamp when no new one comes, and never goes below zero", () => {
    const previous = { period: "Q3", seconds: 50 };
    const latest = { period: "Q3", seconds: 40 };
    expect(runningClock(latest, previous, CLOCK_COAST_MS).seconds).toBe(40 - CLOCK_COAST_MS / 1000);
    expect(runningClock(latest, previous, CLOCK_COAST_MS + 1)).toEqual(latest);
    expect(runningClock(latest, previous, 600_000)).toEqual(latest);
    expect(runningClock({ period: "Q3", seconds: 3 }, { period: "Q3", seconds: 9 }, 10_000).seconds).toBe(0);
  });
});

const game = (live_status: string | null) => ({ status: "in_progress", live_status }) as GameSummary;

describe("LiveLabel", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("ticks between updates once the clock moves, and snaps to each new update", () => {
    const { rerender } = render(<LiveLabel game={game("Q2 6:40")} />);
    expect(screen.getByText("Live · Q2 6:40")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(3_000));
    expect(screen.getByText("Live · Q2 6:40")).toBeInTheDocument();

    rerender(<LiveLabel game={game("Q2 6:25")} />);
    expect(screen.getByText("Live · Q2 6:25")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(4_000));
    expect(screen.getByText("Live · Q2 6:21")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(60_000));
    expect(screen.getByText("Live · Q2 6:25")).toBeInTheDocument();

    rerender(<LiveLabel game={game("Q2 6:10")} />);
    expect(screen.getByText("Live · Q2 6:10")).toBeInTheDocument();
  });

  it("shows a break in play as the source gives it", () => {
    render(<LiveLabel game={game("Half")} />);
    act(() => vi.advanceTimersByTime(5_000));
    expect(screen.getByText("Live · Half")).toBeInTheDocument();
  });
});

const stopped = (reason: "timeout" | "foul" | "free_throws" | "review", team_id: number | null) =>
  ({
    status: "in_progress",
    live_status: "Q1 3:07",
    live_stoppage: { reason, team_id },
    home: { team: { id: 1, name: "76ers" }, score: 20 },
    away: { team: { id: 2, name: "Grizzlies" }, score: 13 },
  }) as GameSummary;

describe("why the clock stopped", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("names the reason and the team in plain words", () => {
    expect(liveLabel(stopped("timeout", 2))).toBe("Live · Q1 3:07 · Grizzlies timeout");
    expect(liveLabel(stopped("timeout", null))).toBe("Live · Q1 3:07 · Timeout");
    expect(liveLabel(stopped("foul", 1))).toBe("Live · Q1 3:07 · Foul on the 76ers");
    expect(liveLabel(stopped("free_throws", 2))).toBe("Live · Q1 3:07 · Grizzlies free throws");
    expect(liveLabel(stopped("review", 1))).toBe("Live · Q1 3:07 · Replay review");
    expect(stoppageText(game("Q1 3:07"))).toBeNull();
  });

  it("holds the clock while the game is stopped", () => {
    const { rerender } = render(<LiveLabel game={game("Q1 3:20")} />);
    rerender(<LiveLabel game={game("Q1 3:07")} />);
    act(() => vi.advanceTimersByTime(3_000));
    expect(screen.getByText("Live · Q1 3:04")).toBeInTheDocument();

    rerender(<LiveLabel game={stopped("timeout", 2)} />);
    expect(screen.getByText("Live · Q1 3:07 · Grizzlies timeout")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(5_000));
    expect(screen.getByText("Live · Q1 3:07 · Grizzlies timeout")).toBeInTheDocument();
  });
});

describe("a live feed that stops answering", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  const checked = (iso: string | null) =>
    ({ status: "in_progress", live_status: "Q2 6:25", live_checked_at: iso }) as GameSummary;

  it("counts as delayed two minutes after the feed last answered", () => {
    const at = Date.parse("2099-11-10T02:00:00Z");
    expect(isDelayed(checked("2099-11-10T02:00:00Z"), at + LIVE_DELAYED_MS)).toBe(false);
    expect(isDelayed(checked("2099-11-10T02:00:00Z"), at + LIVE_DELAYED_MS + 1)).toBe(true);
    expect(isDelayed(checked(null), at + 3_600_000)).toBe(false);
    expect(liveLabel(checked(null), true)).toBe("Live · Q2 6:25 · updates delayed");
  });

  it("says so, and stops the clock, while the feed is quiet", () => {
    vi.setSystemTime(Date.parse("2099-11-10T02:01:00Z"));
    render(<LiveLabel game={checked("2099-11-10T02:00:00Z")} />);
    expect(screen.getByText("Live · Q2 6:25")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(62_000));
    expect(screen.getByText("Live · Q2 6:25 · updates delayed")).toBeInTheDocument();
  });
});
