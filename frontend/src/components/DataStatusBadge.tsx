import type { FeedStatus } from "../api/types";

type Look = { dot: string; text: string; className: string };

function look(feed: FeedStatus): Look {
  if (feed.state === "live") return { dot: "🟢", text: "Live", className: "bg-emerald-50 text-emerald-700" };
  if (feed.state === "delayed")
    return { dot: "🟡", text: `Delayed · ${feed.source || "fallback"}`, className: "bg-amber-50 text-amber-800" };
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
