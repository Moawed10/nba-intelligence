import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

import { ApiErrorView } from "@/components/data/api-error";
import { CompareBar } from "@/components/data/compare-bar";
import { GameTicker } from "@/components/data/game-ticker";
import { InjuryStatus, ReturnEstimate, injuryLabel, isOut } from "@/components/data/injury-note";
import { LiveRefresh } from "@/components/data/live-refresh";
import { Unavailable, kindForError } from "@/components/data/unavailable";
import { clientGet, clientPost } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import type { GameSummary, InjuryReport } from "@/lib/api/types";
import { LIVE_POLL_MS, isLive, liveLabel, shouldFollow } from "@/lib/live";

const withQueries = {
  wrapper: ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
  ),
};

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const team = (id: number, abbreviation: string) => ({
  id,
  abbreviation,
  city: `${abbreviation} City`,
  name: abbreviation,
  primary_color: null,
  secondary_color: null,
});

const game = (overrides: Partial<GameSummary>): GameSummary =>
  ({
    id: "0022500001",
    game_date: "2099-11-10",
    tipoff_at: null,
    status: "scheduled",
    live_status: null,
    away: { team: team(2, "BBB"), score: null },
    home: { team: team(1, "AAA"), score: null },
    ...overrides,
  }) as GameSummary;

const injury = (overrides: Partial<InjuryReport>): InjuryReport =>
  ({
    status: "Out",
    side: null,
    injury: null,
    detail: null,
    return_date: null,
    ...overrides,
  }) as InjuryReport;

const format = (v: number | null) => (v == null ? "—" : v.toFixed(1));

describe("CompareBar", () => {
  it("names the leader for screen readers and in its marker", () => {
    render(<CompareBar label="Points" left={25} right={20} format={format} names={["Ann", "Bea"]} />);
    expect(screen.getByText(", Ann leads")).toBeInTheDocument();
    expect(screen.getByText("25.0")).toBeInTheDocument();
    expect(screen.getByText("20.0")).toBeInTheDocument();
  });

  it("lets the lower value lead when lower is better", () => {
    render(
      <CompareBar
        label="Turnovers"
        left={3}
        right={2}
        format={format}
        better="lower"
        names={["Ann", "Bea"]}
      />,
    );
    expect(screen.getByText(", Bea leads")).toBeInTheDocument();
  });

  it("names no leader for ties, missing values or stats where neither side is better", () => {
    const { rerender, container } = render(
      <CompareBar label="Pace" left={99} right={97} format={format} better="neither" />,
    );
    expect(container).not.toHaveTextContent("leads");
    rerender(<CompareBar label="Points" left={20} right={20} format={format} />);
    expect(container).not.toHaveTextContent("leads");
    rerender(<CompareBar label="Points" left={null} right={20} format={format} />);
    expect(container).not.toHaveTextContent("leads");
    expect(screen.getByText("—")).toBeInTheDocument();
  });
});

describe("GameTicker", () => {
  it("renders nothing when there are no games", () => {
    const { container } = render(<GameTicker games={[]} label="Scores" />, withQueries);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows a final with both scores and links each game to its page", () => {
    render(
      <GameTicker
        label="Scores"
        games={[
          game({
            status: "final",
            away: { team: team(2, "BBB"), score: 101 },
            home: { team: team(1, "AAA"), score: 99 },
          }),
        ]}
      />,
      withQueries,
    );
    const link = screen.getByRole("link");
    expect(link).toHaveAttribute("href", "/games/0022500001");
    expect(link).toHaveTextContent("BBB");
    expect(link).toHaveTextContent("101");
    expect(link).toHaveTextContent("99");
    expect(link).toHaveTextContent("Final");
    expect(screen.getByText("99")).toHaveClass("text-muted-foreground");
    expect(screen.getByText("101")).not.toHaveClass("text-muted-foreground");
  });

  it("shows no score before tip-off", () => {
    const { container } = render(
      <GameTicker label="Scores" games={[game({ tipoff_at: "2099-11-11T00:30:00Z" })]} />, withQueries);
    expect(screen.getByRole("link")).toHaveTextContent("BBB");
    expect(screen.getByRole("link")).not.toHaveTextContent("Final");
    expect(container.querySelector(".numeral")).toBeNull();
  });
});

describe("injury notes", () => {
  it("joins side, injury and detail into one sentence-case label", () => {
    expect(injuryLabel(injury({ side: "Left", injury: "Hip", detail: "Strain" }))).toBe("Left hip strain");
    expect(injuryLabel(injury({}))).toBe("Reason not given");
  });

  it("marks only an Out status as out, and always shows the status word", () => {
    expect(isOut(injury({ status: "OUT" }))).toBe(true);
    expect(isOut(injury({ status: "Questionable" }))).toBe(false);
    render(<InjuryStatus injury={injury({ status: "Questionable" })} />);
    expect(screen.getByText("Questionable")).toHaveClass("border-primary");
  });

  it("says when there is no return estimate", () => {
    render(<ReturnEstimate injury={injury({})} />);
    expect(screen.getByText("No return estimate")).toBeInTheDocument();
  });
});

describe("Unavailable", () => {
  it("maps each API failure to the state the user should see", () => {
    expect(kindForError(new ApiError(0, "network_error", "x"))).toBe("offline");
    expect(kindForError(new ApiError(429, "rate_limited", "x"))).toBe("rate_limited");
    expect(kindForError(new ApiError(503, "model_unavailable", "x"))).toBe("no_model");
    expect(kindForError(new ApiError(500, "internal_error", "x"))).toBe("error");
  });

  it("announces failures as alerts and other states as status", () => {
    const { rerender } = render(
      <Unavailable kind="error" title="Scores couldn't load" action={<button type="button">Retry</button>}>
        Try again.
      </Unavailable>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Scores couldn't load");
    expect(screen.getByRole("alert")).toHaveTextContent("Try again.");
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    rerender(<Unavailable kind="no_games" title="No games today" />);
    expect(screen.getByRole("status")).toHaveTextContent("No games today");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("ApiErrorView", () => {
  it("shows plain-language text, not the raw error", () => {
    render(<ApiErrorView error={new ApiError(0, "network_error", "fetch failed: ECONNREFUSED")} />);
    expect(document.body).not.toHaveTextContent("ECONNREFUSED");
    expect(document.body.textContent?.length).toBeGreaterThan(0);
  });
});

describe("live games", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2099-11-11T01:00:00Z"));
    refresh.mockClear();
  });
  afterEach(() => vi.useRealTimers());

  it("follows a game from shortly before tip-off until it can no longer be running", () => {
    expect(isLive(game({ status: "in_progress", tipoff_at: "2099-11-11T00:00:00Z" }))).toBe(true);
    expect(isLive(game({ status: "in_progress", tipoff_at: "2099-11-10T12:00:00Z" }))).toBe(false);
    expect(isLive(game({ status: "in_progress" }))).toBe(true);
    expect(shouldFollow(game({ status: "scheduled", tipoff_at: "2099-11-11T01:10:00Z" }))).toBe(true);
    expect(shouldFollow(game({ status: "scheduled", tipoff_at: "2099-11-11T03:00:00Z" }))).toBe(false);
    expect(shouldFollow(game({ status: "scheduled" }))).toBe(false);
    expect(shouldFollow(game({ status: "final", tipoff_at: "2099-11-11T00:00:00Z" }))).toBe(false);
  });

  it("labels a live game with its status, and a stalled one as waiting", () => {
    expect(liveLabel(game({ status: "in_progress", live_status: "Q3 4:12" }))).toBe("Live · Q3 4:12");
    expect(liveLabel(game({ status: "in_progress" }))).toBe("Live");
    expect(liveLabel(game({ status: "in_progress", tipoff_at: "2099-11-10T12:00:00Z" }))).toBe(
      "Waiting for the final score",
    );
  });

  it("refreshes the page while a game is live and the tab is visible", () => {
    const { rerender } = render(<LiveRefresh games={[game({ status: "in_progress" })]} />);
    act(() => vi.advanceTimersByTime(LIVE_POLL_MS));
    expect(refresh).toHaveBeenCalledTimes(1);

    rerender(<LiveRefresh games={[game({ status: "final" })]} />);
    act(() => vi.advanceTimersByTime(LIVE_POLL_MS * 3));
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("doesn't refresh a hidden tab", () => {
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    render(<LiveRefresh games={[game({ status: "in_progress" })]} />);
    act(() => vi.advanceTimersByTime(LIVE_POLL_MS * 2));
    expect(refresh).not.toHaveBeenCalled();
    visibility.mockRestore();
  });
});

describe("api client failures", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("turns a failed connection into a typed, retryable network error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    const get = clientGet("/players");
    await expect(get).rejects.toBeInstanceOf(ApiError);
    await expect(get).rejects.toMatchObject({ status: 0 });
    await expect(clientPost("/predictions", { player_id: 1 })).rejects.toMatchObject({ status: 0 });
  });

  it("passes a cancelled read through unchanged", async () => {
    const abort = new DOMException("aborted", "AbortError");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(abort));
    await expect(clientGet("/players")).rejects.toBe(abort);
  });

  it("posts JSON and returns the parsed body", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ id: "p1" }), {
          status: 201,
          headers: { "content-type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetch);
    await expect(clientPost("/predictions", { player_id: 1 })).resolves.toEqual({ id: "p1" });
    const [url, init] = fetch.mock.calls[0];
    expect(url).toBe("/api/v1/predictions");
    expect(init).toMatchObject({ method: "POST", body: JSON.stringify({ player_id: 1 }) });
  });
});
