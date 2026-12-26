"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";

import { clientGet } from "@/lib/api/client";
import type { GameSummary, LiveScores } from "@/lib/api/types";
import { IDLE_POLL_MS, LIVE_POLL_MS, mergeLive, ONLINE_COPY, shouldFollow } from "@/lib/live";

export function useLiveGames(games: GameSummary[]): GameSummary[] {
  const { data } = useQuery({
    queryKey: ["live-scores"],
    queryFn: ({ signal }) => clientGet<LiveScores>("/games/live", undefined, signal),
    enabled: ONLINE_COPY && games.some(shouldFollow),
    refetchInterval: (query) =>
      mergeLive(games, query.state.data?.games).some(shouldFollow) ? LIVE_POLL_MS : IDLE_POLL_MS,
    staleTime: 0,
    retry: false,
  });
  return useMemo(() => mergeLive(games, data?.games), [games, data]);
}
