import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { marketDataApi } from "../api/marketData";
import { formatInr } from "../lib/format";
import { useLiveTicks } from "../lib/useLiveTicks";
import { DataStatusBadge } from "./DataStatusBadge";

function istTime(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit" });
}

export function LivePrice({
  instrumentId,
  fallbackClose,
  fallbackDate,
}: {
  instrumentId: number;
  fallbackClose?: string | null;
  fallbackDate?: string | null;
}) {
  const ids = useMemo(() => [instrumentId], [instrumentId]);
  const seed = useQuery({
    queryKey: ["quotes", instrumentId],
    queryFn: () => marketDataApi.quotes(ids),
    refetchInterval: 30_000,
  });
  const { ticks, feed } = useLiveTicks(ids);
  const tick = ticks[instrumentId];

  // Block on the placeholder only for the window where we genuinely don't
  // know anything yet: the very first attempt at the seed request, before it
  // has either succeeded or failed once. A known fallback close carries no
  // badge and is labelled "Close on <date>", so it was never dishonest — the
  // wrong trade is hiding it for the several seconds a flaky connection can
  // spend retrying (React Query keeps `isLoading` true across every
  // automatic retry, not just the first). So the instant the first attempt
  // fails, fall through and show what we already know rather than waiting
  // for every retry to exhaust; a caller with no fallback still waits out
  // the whole loading window, since there is nothing else to show.
  const stillOnFirstAttempt = seed.failureCount === 0;
  if (seed.isLoading && !tick && (!fallbackClose || stillOnFirstAttempt)) {
    return (
      <div role="status" className="flex flex-wrap items-baseline gap-3 text-slate-400">
        Loading price…
      </div>
    );
  }

  const seeded = seed.data?.quotes.find((q) => q.instrument_id === instrumentId);
  const price = tick?.price ?? seeded?.price ?? fallbackClose ?? null;
  const changePct = tick?.changePct ?? seeded?.change_pct ?? null;
  const status = feed ?? seed.data?.feed ?? null;
  const changeNumber = changePct === null ? null : Number(changePct);
  const changeColor =
    changeNumber === null || changeNumber === 0
      ? "text-slate-600"
      : changeNumber > 0
        ? "text-emerald-700"
        : "text-red-700";

  return (
    <div className="flex flex-wrap items-baseline gap-3">
      <span data-testid="live-price" className="text-3xl font-semibold">
        {price === null ? "—" : formatInr(Number(price))}
      </span>
      {changePct !== null && (
        <span data-testid="live-change" className={changeColor}>
          {changeNumber !== null && changeNumber > 0 ? "+" : ""}
          {changePct}%
        </span>
      )}
      <DataStatusBadge feed={status} />
      <span className="text-xs text-slate-500">
        {tick || seeded
          ? `As of ${istTime(tick?.ts ?? seeded!.ts)} IST`
          : fallbackDate
            ? `Close on ${fallbackDate}`
            : ""}
      </span>
    </div>
  );
}
