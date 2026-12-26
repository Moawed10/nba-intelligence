import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { GameSummary } from "@/lib/api/types";

const game = (live_status: string) =>
  ({ status: "in_progress", live_status, live_checked_at: "2099-11-10T02:00:00Z" }) as GameSummary;

describe("live games on the online copy", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.stubEnv("NEXT_PUBLIC_ONLINE_COPY", "true");
    vi.useFakeTimers();
    vi.setSystemTime(Date.parse("2099-11-10T02:03:10Z"));
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  it("says how old the score is and never runs the clock", async () => {
    const { LiveLabel } = await import("@/components/data/live-label");
    const { rerender } = render(<LiveLabel game={game("Q2 6:40")} />);
    rerender(<LiveLabel game={game("Q2 6:25")} />);
    act(() => vi.advanceTimersByTime(4_000));
    expect(screen.getByText("Live · Q2 6:25 · updated 3 min ago")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(8 * 60_000));
    expect(screen.getByText("Live · Q2 6:25 · updates delayed")).toBeInTheDocument();
  });

  it("runs the clock while the live feed is answering", async () => {
    const { LiveLabel } = await import("@/components/data/live-label");
    const now = (live_status: string) => ({
      ...game(live_status),
      live_checked_at: new Date(Date.now()).toISOString(),
    });
    const { rerender } = render(<LiveLabel game={now("Q2 6:40")} />);
    rerender(<LiveLabel game={now("Q2 6:25")} />);
    act(() => vi.advanceTimersByTime(4_000));
    expect(screen.getByText("Live · Q2 6:21")).toBeInTheDocument();
  });

  it("puts the live feed's score over the stored one, but never over a final", async () => {
    const { mergeLive } = await import("@/lib/live");
    const stored = (status: string) =>
      ({ id: "1", status, home: { score: 10 }, away: { score: 8 } }) as unknown as GameSummary;
    const score = {
      id: "1",
      status: "in_progress" as const,
      live_status: "Q1 2:00",
      live_stoppage: null,
      live_checked_at: null,
      home_score: 21,
      away_score: 19,
    };
    const [live] = mergeLive([stored("scheduled")], [score]);
    expect([live.status, live.home.score, live.away.score]).toEqual(["in_progress", 21, 19]);
    expect(mergeLive([stored("final")], [score])[0].home.score).toBe(10);
  });
});
