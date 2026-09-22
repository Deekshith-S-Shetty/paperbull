import { useQuery } from "@tanstack/react-query";
import { marketDataApi } from "../api/marketData";
import type { MoodPoint } from "../api/types";

function formatValue(point: MoodPoint): string {
  const value = Number(point.value);
  const fractionDigits = Math.abs(value) >= 1000 ? 2 : Math.abs(value) >= 10 ? 2 : 4;
  return value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: fractionDigits });
}

export function MarketMood() {
  const mood = useQuery({ queryKey: ["mood"], queryFn: () => marketDataApi.mood() });
  const points = mood.data?.points ?? [];

  return (
    <section className="space-y-2">
      <div className="flex items-baseline gap-2">
        <h2 className="text-lg font-semibold">Market mood</h2>
        {mood.data?.as_of && <span className="text-xs text-slate-500">as of {mood.data.as_of}</span>}
      </div>
      {points.length === 0 ? (
        <p className="text-sm text-slate-500">No market data yet — the daily jobs have not run.</p>
      ) : (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
          {points.map((point) => {
            const change = point.change_pct === null ? null : Number(point.change_pct);
            const color = change === null || change === 0 ? "text-slate-600" : change > 0 ? "text-emerald-700" : "text-red-700";
            return (
              <div key={point.key} data-testid={`mood-${point.key}`} className="rounded-lg border border-slate-200 bg-white p-3">
                <div className="text-xs text-slate-500">{point.label}</div>
                <div className="text-lg font-semibold">{formatValue(point)}</div>
                <div className={`text-xs ${color}`}>
                  {change === null ? "—" : `${change > 0 ? "+" : ""}${point.change_pct}%`}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
