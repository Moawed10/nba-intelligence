import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { GameSummary } from "@/lib/api/types";

const game = (live_status: string) =>
  ({ status: "in_progress", live_status, live_checked_at: "2099-11-10T02:00:00Z" }) as GameSummary;

describe("live games on the online copy", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.stubEnv("NEXT_PUBLIC_LIVE_UPDATES", "snapshot");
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

  it("asks for new scores once a minute instead of every five seconds", async () => {
    const live = await import("@/lib/live");
    expect([live.LIVE_POLL_MS, live.LIVE_BOX_POLL_MS]).toEqual([60_000, 60_000]);
  });
});
