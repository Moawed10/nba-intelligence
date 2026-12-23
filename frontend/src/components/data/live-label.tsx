"use client";

import { useEffect, useRef, useState } from "react";

import type { GameSummary } from "@/lib/api/types";
import {
  formatLiveClock,
  isDelayed,
  liveLabel,
  parseLiveClock,
  runningClock,
  SNAPSHOT_MODE,
  type LiveClock,
  updatedAgo,
} from "@/lib/live";

type Stamp = { clock: LiveClock; at: number };

export function LiveLabel({ game }: { game: GameSummary }) {
  const stamps = useRef<{ latest: Stamp | null; previous: Stamp | null }>({ latest: null, previous: null });
  const [shown, setShown] = useState<{ from: string; text: string } | null>(null);
  const status = game.live_status;
  const [delayed, setDelayed] = useState(false);
  const [updated, setUpdated] = useState<string | null>(null);
  const stopped = SNAPSHOT_MODE || game.live_stoppage != null || delayed;

  useEffect(() => {
    const timer = setInterval(() => {
      setDelayed(isDelayed(game, Date.now()));
      if (SNAPSHOT_MODE) setUpdated(updatedAgo(game, Date.now()));
    }, 1_000);
    return () => clearInterval(timer);
  }, [game]);

  useEffect(() => {
    const clock = parseLiveClock(status);
    if (!status || !clock || stopped) {
      stamps.current = { latest: null, previous: null };
      return;
    }
    const seen = stamps.current.latest;
    if (!seen || formatLiveClock(seen.clock) !== formatLiveClock(clock)) {
      stamps.current = { latest: { clock, at: Date.now() }, previous: seen };
    }
    const timer = setInterval(() => {
      const { latest, previous } = stamps.current;
      if (!latest) return;
      const text = formatLiveClock(
        runningClock(latest.clock, previous?.clock ?? null, Date.now() - latest.at),
      );
      setShown({ from: status, text });
    }, 1_000);
    return () => clearInterval(timer);
  }, [status, stopped]);

  const running = !stopped && shown?.from === status;
  return <>{liveLabel({ ...game, live_status: running ? shown.text : status }, delayed, updated)}</>;
}
