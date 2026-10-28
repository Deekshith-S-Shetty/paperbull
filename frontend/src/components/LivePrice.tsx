import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { marketDataApi } from "../api/marketData";
import type { FeedStatus } from "../api/types";
import { formatPct, formatPrice } from "../lib/money";
import { useLiveTicks } from "../lib/useLiveTicks";
import { DataStatusBadge } from "./DataStatusBadge";

function istTime(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit" });
}

// YYYY-MM-DD in IST, so a timestamp's calendar day can be compared against
// "today" regardless of which side of midnight UTC the instant falls on.
function istDate(iso: string): string {
  return new Date(iso).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

// The synthesised "last known" quote carries the candle's own close instant,
// not now, precisely so a client can say "as of the 1 Oct close" rather than
// implying the price is current. `istTime` alone drops exactly that half --
// a stale close would read as a bare "15:30", indistinguishable from today.
function asOfLabel(iso: string): string {
  const time = `As of ${istTime(iso)} IST`;
  return istDate(iso) === istDate(new Date().toISOString()) ? time : `${time}, ${istDate(iso)}`;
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
  // The freshest quote we actually have for this instrument, tick before
  // seeded — a websocket tick is always more current than the 30s-polled
  // REST snapshot. `seeded` is no longer proof of a live price: the API now
  // synthesises one from the last daily close when the market is shut
  // (`mode="delayed"`, `source="eod_close"`), so it must narrow the badge
  // exactly as a tick does rather than being waved through as "we have real
  // data, trust the global feed" — that was the bug a closed-market price
  // was wearing a green Live badge.
  const effective = tick ?? seeded;

  // The badge must describe where the price actually on screen came from,
  // not just whatever the connection happens to be doing right now. `feed`
  // is a *global* status the socket can push independently of this
  // instrument's own quote — a healthy "live" feed says nothing about
  // whether THIS number is fresh. So once the price we're showing falls back
  // to the caller's EOD close prop (no tick, no seeded quote at all — the
  // /quotes request itself failed or omitted this id), never show 🟢/🟡 feed
  // wording over it: either the feed itself is already neutral (⚪ off), in
  // which case it's honest to keep showing it, or it isn't, in which case
  // suppress the badge entirely rather than claim this stale close is live
  // or delayed.
  const displayingFallback = !effective;
  const feedStatus = feed ?? seed.data?.feed ?? null;
  // The other half of the same rule: when we DO have a real quote (tick or
  // seeded), its own `mode`/`source` describe its provenance better than the
  // `data_status` frame does. That frame only arrives at connect and every 30s,
  // so a streamer that degrades from the websocket to yfinance mid-session
  // would otherwise leave the browser showing 🟢 Live over a quote whose own
  // payload already said `delayed` — for up to half a minute, or indefinitely
  // for a seeded `eod_close` fallback, which never has a tick to correct it.
  //
  // But a quote may only ever NARROW the badge, never widen it. `useLiveTicks`
  // keeps the last tick for the component's life — it is never cleared or aged
  // out — so a tick is sticky, while the feed status is the live statement
  // about whether anything is streaming *now* (the API derives 🔴 stale from
  // the clock, and ⚪ off from the session). Letting a stale 15:29 tick set the
  // badge would show 🟡 Delayed after the close, and — far worse — pin 🟢 Live
  // through a total mid-session outage, during which no new tick arrives at
  // all. So when the feed says `stale` or `off`, the feed wins outright; the
  // quote never asserts a session state of its own.
  const feedIsCertain = feedStatus !== null && (feedStatus.state === "live" || feedStatus.state === "delayed");
  const live = feedStatus?.state === "live" && effective?.mode === "live";
  const rawStatus: FeedStatus | null =
    effective && feedIsCertain
      ? {
          ...feedStatus,
          state: live ? "live" : "delayed",
          mode: effective.mode ?? feedStatus.mode,
          source: effective.source || feedStatus.source,
          delayed: !live,
        }
      : feedStatus;
  const status = !displayingFallback || rawStatus?.state === "off" ? rawStatus : null;
  // Through `money.ts` like every other price and percentage on every other
  // screen. `formatInr` and `formatMoney` disagree on negatives (`-₹120.25`
  // against `₹-120.25`), the literal "—" duplicated `DASH`, and a raw
  // `{changePct}%` printed a hyphen where the rest of the app prints U+2212 and
  // coloured it `red-700` where the rest of the app uses `rose-600`.
  const change = formatPct(changePct);
  const changeColor =
    change.direction === "up"
      ? "text-emerald-700"
      : change.direction === "down"
        ? "text-rose-600"
        : "text-slate-600";

  return (
    <div className="flex flex-wrap items-baseline gap-3">
      <span data-testid="live-price" className="text-3xl font-semibold">
        {formatPrice(price)}
      </span>
      {changePct !== null && (
        <span data-testid="live-change" className={changeColor}>
          {change.text}
        </span>
      )}
      <DataStatusBadge feed={status} />
      <span className="text-xs text-slate-500">
        {effective ? asOfLabel(effective.ts) : fallbackDate ? `Close on ${fallbackDate}` : ""}
      </span>
    </div>
  );
}
