import { useQuery } from "@tanstack/react-query";
import { marketDataApi } from "../api/marketData";
import type { MoodPoint } from "../api/types";
import { formatPct } from "../lib/money";

function formatValue(point: MoodPoint): string {
  const value = Number(point.value);
  const fractionDigits = Math.abs(value) >= 1000 ? 2 : Math.abs(value) >= 10 ? 2 : 4;
  return value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: fractionDigits });
}

export function MarketMood() {
  const mood = useQuery({ queryKey: ["mood"], queryFn: () => marketDataApi.mood() });

  return (
    <section className="space-y-2">
      <div className="flex items-baseline gap-2">
        <h2 className="text-lg font-semibold">Market mood</h2>
        {mood.data?.as_of && <span className="text-xs text-slate-500">as of {mood.data.as_of}</span>}
      </div>
      {/* "The daily jobs have not run" is a claim about the server, and
          `mood.data?.points ?? []` made it from a request that had not
          answered yet or had failed outright -- the same conflation this wave
          fixed on the Dashboard's own figures, in a component the Dashboard
          renders above them. */}
      {mood.isError ? (
        <p role="alert" className="text-sm text-rose-600">
          {mood.error.message}
        </p>
      ) : !mood.data ? (
        <p className="text-sm text-slate-500">Loading…</p>
      ) : mood.data.points.length === 0 ? (
        <p className="text-sm text-slate-500">No market data yet — the daily jobs have not run.</p>
      ) : (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
          {mood.data.points.map((point) => {
            // Through `money.ts`, so a fall reads with the same minus sign and
            // the same red as every other fall in the app -- this component
            // had its own hyphen and its own `red-700`, both on the Dashboard,
            // directly above tiles using U+2212 and `rose-600`.
            const change = formatPct(point.change_pct);
            const color =
              change.direction === "up"
                ? "text-emerald-700"
                : change.direction === "down"
                  ? "text-rose-600"
                  : "text-slate-600";
            return (
              <div key={point.key} data-testid={`mood-${point.key}`} className="rounded-lg border border-slate-200 bg-white p-3">
                <div className="text-xs text-slate-500">{point.label}</div>
                <div className="text-lg font-semibold">{formatValue(point)}</div>
                <div className={`text-xs ${color}`}>{change.text}</div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
