import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useParams } from "react-router";
import { marketDataApi } from "../api/marketData";
import { PriceChart, toChartData } from "../components/PriceChart";
import { formatChange, formatInr } from "../lib/format";
import { RANGES, rangeStart, todayIst, type RangeKey } from "../lib/ranges";

export function StockPage() {
  const params = useParams();
  const id = Number(params.instrumentId);
  const valid = Number.isInteger(id) && id > 0;
  const [range, setRange] = useState<RangeKey>("1Y");
  const today = todayIst();
  const from = rangeStart(range, today);

  const instrument = useQuery({
    queryKey: ["instrument", id],
    queryFn: () => marketDataApi.instrument(id),
    enabled: valid,
  });
  const candles = useQuery({
    queryKey: ["candles", id, from, today],
    queryFn: () => marketDataApi.candles(id, from, today),
    enabled: valid,
    // Only reuse the previous render's candles while the range changes for
    // the SAME instrument; never let a stale instrument's rows leak in.
    // (StockPage is also keyed by instrumentId in App.tsx, which remounts
    // the whole page — and this observer — on navigation; this is a second,
    // independent guard in case that key is ever removed.)
    placeholderData: (previous, previousQuery) => (previousQuery?.queryKey[1] === id ? previous : undefined),
  });
  const chartData = useMemo(() => toChartData(candles.data?.candles ?? []), [candles.data]);

  if (!valid) return <p role="alert">Unknown stock</p>;
  if (instrument.isError) return <p role="alert">{(instrument.error as Error).message}</p>;
  if (!instrument.data) return <p className="text-slate-500">Loading…</p>;

  const inst = instrument.data;
  const rows = candles.data?.candles ?? [];
  const last = rows.at(-1);
  const prev = rows.at(-2);
  const change = last && prev ? formatChange(Number(last.close), Number(prev.close)) : null;
  const changeColor = change?.direction === "up" ? "text-emerald-700" : change?.direction === "down" ? "text-red-700" : "text-slate-600";

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-baseline gap-3">
        <h1 className="text-2xl font-semibold">{inst.symbol}</h1>
        <span className="text-slate-600">{inst.name}</span>
        <span className="rounded bg-slate-100 px-2 py-0.5 text-xs">{inst.series}</span>
        {inst.is_sme && <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">SME</span>}
        {inst.is_t2t && <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">T2T</span>}
      </div>
      {last && (
        <div className="flex flex-wrap items-baseline gap-3">
          <span className="text-3xl font-semibold">{formatInr(Number(last.close))}</span>
          {change && (
            <span data-testid="price-change" className={changeColor}>
              {change.text}
            </span>
          )}
          <span className="text-xs text-slate-500">Close on {last.trade_date}</span>
        </div>
      )}
      <div role="group" aria-label="Chart range" className="flex gap-2">
        {RANGES.map((key) => (
          <button
            key={key}
            aria-pressed={key === range}
            onClick={() => setRange(key)}
            className={`rounded-md border px-3 py-1 text-sm ${key === range ? "border-emerald-600 bg-emerald-50 text-emerald-700" : "border-slate-300"}`}
          >
            {key}
          </button>
        ))}
      </div>
      {candles.isError ? (
        <p role="alert">{(candles.error as Error).message}</p>
      ) : candles.isLoading ? (
        <p className="text-slate-500">Loading chart…</p>
      ) : rows.length > 0 ? (
        <PriceChart candles={chartData} />
      ) : (
        <p className="text-slate-500">No price history for this range yet.</p>
      )}
      <p className="text-xs text-slate-500">End-of-day NSE data. Prices adjusted for splits and bonuses.</p>
    </section>
  );
}
