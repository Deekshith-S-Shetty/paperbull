import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import { Link } from "react-router";
import { marketDataApi } from "../api/marketData";
import { tradingApi } from "../api/trading";
import { priceQualityLabel } from "../lib/dataQuality";
import { formatPct, formatPrice } from "../lib/money";
import { useLiveTicks } from "../lib/useLiveTicks";

type Live = {
  price: string | null;
  changePct: string | null;
  mode: string | null;
  // Carried alongside the mode so the chip can say "At last close" rather than
  // a bare "Delayed" over a price that may be a year old -- see
  // `lib/dataQuality.ts`.
  source: string | null;
};

export function WatchlistPage() {
  const queryClient = useQueryClient();
  const watchlist = useQuery({ queryKey: ["watchlist"], queryFn: () => tradingApi.watchlist() });
  const ids = useMemo(() => (watchlist.data ?? []).map((w) => w.instrument_id), [watchlist.data]);

  // The REST quotes fill the first render; the socket takes over from there.
  const quotes = useQuery({
    queryKey: ["quotes", ids],
    queryFn: () => marketDataApi.quotes(ids),
    enabled: ids.length > 0,
  });
  const { ticks } = useLiveTicks(ids);

  const remove = useMutation({
    mutationFn: (instrumentId: number) => tradingApi.unwatch(instrumentId),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["watchlist"] }),
  });
  // Which row is in flight, so one removal does not disable the others.
  // `remove.variables` holds the last id passed to mutate, which is only the
  // in-flight one while `isPending`.
  const removingId = remove.isPending ? remove.variables ?? null : null;

  const byId = useMemo(() => {
    const map = new Map<number, Live>();
    for (const q of quotes.data?.quotes ?? []) {
      map.set(q.instrument_id, {
        price: q.price,
        changePct: q.change_pct,
        mode: q.mode,
        source: q.source,
      });
    }
    // A tick is newer than the quote that seeded the row, so it wins.
    for (const [id, tick] of Object.entries(ticks)) {
      map.set(Number(id), {
        price: tick.price,
        changePct: tick.changePct,
        mode: tick.mode,
        source: tick.source,
      });
    }
    return map;
  }, [quotes.data, ticks]);

  if (watchlist.isError) {
    return (
      <p role="alert" className="text-rose-600">
        {watchlist.error.message}
      </p>
    );
  }

  // A list not yet fetched is not an empty one -- see PortfolioSwitcher.tsx
  // for the full reasoning (this is the third place in this milestone the
  // same conflation has turned up). `isPending`, not `isLoading`: offline, a
  // first load is paused, so it is pending without fetching while `data` is
  // still undefined.
  const rows = watchlist.data ?? [];

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Watchlist</h1>
      {remove.isError && (
        <p role="alert" className="text-rose-600">
          {remove.error.message}
        </p>
      )}
      {quotes.isError && (
        // The rows still render -- the list itself loaded -- but every Last and
        // Day change cell in them is a dash, and a column of dashes with no
        // explanation reads as "these stocks have no price" rather than as one
        // failed request. Said once above the table, not per row.
        <p role="alert" className="text-rose-600">
          {quotes.error.message}
        </p>
      )}
      {watchlist.isPending ? (
        // Said, not left blank: the Dashboard, Portfolio and Stock screens all
        // say "Loading…" here, and an empty section reads as an empty list.
        <p className="text-slate-500">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-slate-500">
          Nothing on your watchlist yet — open a stock and choose Watch to add it.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-slate-500">
              <tr>
                <th scope="col" className="py-2">Stock</th>
                <th scope="col" className="py-2 text-right">Last</th>
                <th scope="col" className="py-2 text-right">Day change</th>
                <th scope="col" className="py-2" />
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const live = byId.get(row.instrument_id);
                const mode = live?.mode ?? null;
                const change = formatPct(live?.changePct ?? null);
                return (
                  <tr key={row.instrument_id} className="border-t border-slate-100">
                    <th scope="row" className="py-2 text-left font-normal">
                      <Link to={`/stocks/${row.instrument_id}`} className="font-medium text-emerald-700">
                        {row.symbol}
                      </Link>
                      <span className="ml-2 text-slate-500">{row.name}</span>
                      {mode !== null && mode !== "live" && (
                        <span role="status" className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-xs text-amber-800">
                          {priceQualityLabel(mode, live?.source)}
                        </span>
                      )}
                    </th>
                    <td className="py-2 text-right">{formatPrice(live?.price ?? null)}</td>
                    <td className={`py-2 text-right ${change.direction === "down" ? "text-rose-600" : change.direction === "up" ? "text-emerald-700" : ""}`}>
                      {change.text}
                    </td>
                    <td className="py-2 text-right">
                      <button
                        aria-label={`Remove ${row.symbol}`}
                        onClick={() => remove.mutate(row.instrument_id)}
                        // Only the row being removed is disabled, not all of
                        // them: one shared mutation would otherwise freeze
                        // every Remove button on the page because a different
                        // row is mid-flight. Same per-row shape as
                        // OrdersTable's `cancellingId`.
                        disabled={removingId === row.instrument_id}
                        className="rounded border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-100"
                      >
                        Remove
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
