import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useParams } from "react-router";
import { marketDataApi } from "../api/marketData";
import { LivePrice } from "../components/LivePrice";
import { OrderTicket } from "../components/OrderTicket";
import { PriceChart, toChartData } from "../components/PriceChart";
import { WatchToggle } from "../components/WatchToggle";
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

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-baseline gap-3">
        <h1 className="text-2xl font-semibold">{inst.symbol}</h1>
        <WatchToggle instrumentId={id} symbol={inst.symbol} />
        <span className="text-slate-600">{inst.name}</span>
        <span className="rounded bg-slate-100 px-2 py-0.5 text-xs">{inst.series}</span>
        {inst.is_sme && <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">SME</span>}
        {inst.is_t2t && <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">T2T</span>}
        {/* The ticket below will refuse an order for this instrument
            (`validation.py`), so the reason belongs here rather than only in
            the rejection message. `role="status"` because, unlike the two
            static classification chips above, this one changes what the user
            can do on this page. */}
        {inst.is_suspended && (
          <span role="status" className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">
            Suspended
          </span>
        )}
      </div>
      <LivePrice
        instrumentId={id}
        fallbackClose={last ? String(last.close) : null}
        fallbackDate={last?.trade_date ?? null}
      />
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
      {/* The stock page and its order ticket are one panel, not a modal: side
          by side on wide screens, stacked on narrow ones. */}
      <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
        <div>
          {candles.isError ? (
            <p role="alert">{(candles.error as Error).message}</p>
          ) : /* `isPending`, not `isLoading`: offline, a first load is paused,
                 so nothing is fetching and `isLoading` is false while `data` is
                 still undefined -- which falls straight through to "No price
                 history for this range yet", a claim about the instrument made
                 from a request that never ran. Same fix as the four other sites
                 on this branch. A range change on the same instrument keeps its
                 placeholder rows, so neither flag is pending there. */
            candles.isPending ? (
            <p className="text-slate-500">Loading chart…</p>
          ) : rows.length > 0 ? (
            <PriceChart candles={chartData} />
          ) : (
            <p className="text-slate-500">No price history for this range yet.</p>
          )}
        </div>
        <OrderTicket instrumentId={id} symbol={inst.symbol} />
      </div>
      <p className="text-xs text-slate-500">End-of-day NSE data. Prices adjusted for splits and bonuses.</p>
    </section>
  );
}
