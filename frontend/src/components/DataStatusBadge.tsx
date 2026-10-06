import type { FeedStatus } from "../api/types";
import { priceQualityLabel } from "../lib/dataQuality";

type Look = { dot: string; text: string; className: string };

function look(feed: FeedStatus): Look {
  if (feed.state === "live")
    return {
      dot: "🟢",
      text: priceQualityLabel("live", feed.source),
      className: "bg-emerald-50 text-emerald-700",
    };
  if (feed.state === "delayed")
    // Was `Delayed · ${feed.source}`, which printed `yfinance` / `eod_close` /
    // `upstox_rest` at the user. The producer's name told them nothing; which
    // *kind* of stale it is tells them everything, and "eod_close" was hiding
    // exactly that behind the one word a trader reads as "about a quarter of an
    // hour". The full detail string is still in this badge's own `title`.
    //
    // Driven from the state rather than `feed.mode`: LivePrice narrows a badge
    // to "delayed" while leaving a quote's own `mode` on the status it passes
    // down, so reading the mode here could word a deliberately narrowed badge
    // "Live".
    return {
      dot: "🟡",
      text: priceQualityLabel("delayed", feed.source),
      className: "bg-amber-50 text-amber-800",
    };
  if (feed.state === "stale")
    return { dot: "🔴", text: "Stale — reconnecting", className: "bg-red-50 text-red-700" };
  if (feed.market_open === false)
    return { dot: "⚪", text: "Market closed", className: "bg-slate-100 text-slate-600" };
  return { dot: "⚪", text: "Not streaming", className: "bg-slate-100 text-slate-600" };
}

export function DataStatusBadge({ feed }: { feed: FeedStatus | null }) {
  if (!feed) return null;
  const { dot, text, className } = look(feed);
  return (
    <span role="status" title={feed.detail || undefined} className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs ${className}`}>
      <span aria-hidden="true">{dot}</span>
      {text}
    </span>
  );
}
