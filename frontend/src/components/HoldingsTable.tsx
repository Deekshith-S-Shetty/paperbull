import { useMemo } from "react";
import { Link } from "react-router";
import type { Holding } from "../api/types";
import { priceQualityLabel } from "../lib/dataQuality";
import { useLiveTicks } from "../lib/useLiveTicks";
import { formatMoney, formatPrice, formatQty, formatSignedMoney } from "../lib/money";

type Row = {
  holding: Holding;
  price: string | null;
  value: string | null;
  unrealised: string | null;
  quality: string | null;
  // Only a tick carries one. `HoldingOut` publishes the mode but not the
  // producer, so an EOD-close valuation can only be worded "Delayed" here --
  // see the M2c deferred note.
  source: string | null;
};

// The holdings response is already internally consistent: last_price,
// market_value and unrealised_pnl were all computed together on the server.
// A tick is strictly newer than that snapshot, so when one has arrived it
// wins -- but only for what is shown. Absent a tick, the server's own figures
// are shown untouched; recomputing them from last_price here would be
// redundant at best, and risks disagreeing with a server-side rounding rule
// at worst. Either way, nothing computed here is ever sent back or stored --
// the server remains the only thing that owns money it persists.
function rowFor(
  holding: Holding,
  tick: { price: string; mode: string; source: string } | undefined,
): Row {
  if (tick === undefined) {
    return {
      holding,
      price: holding.last_price,
      value: holding.market_value,
      unrealised: holding.unrealised_pnl,
      quality: holding.data_quality,
      source: null,
    };
  }
  const qty = Number(holding.qty);
  const value = (Number(tick.price) * qty).toFixed(2);
  const unrealised = ((Number(tick.price) - Number(holding.avg_cost)) * qty).toFixed(2);
  return { holding, price: tick.price, value, unrealised, quality: tick.mode, source: tick.source };
}

export function HoldingsTable({ holdings, limit }: { holdings: Holding[]; limit?: number }) {
  const ids = useMemo(() => holdings.map((h) => h.instrument_id), [holdings]);
  const { ticks } = useLiveTicks(ids);
  const rows = useMemo(
    () =>
      (limit === undefined ? holdings : holdings.slice(0, limit)).map((h) => rowFor(h, ticks[h.instrument_id])),
    [holdings, limit, ticks],
  );

  if (holdings.length === 0) {
    return <p className="text-slate-500">No holdings yet — place an order to get started.</p>;
  }

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-slate-500">
          <tr>
            <th scope="col" className="py-2">Stock</th>
            <th scope="col" className="py-2 text-right">Qty</th>
            <th scope="col" className="py-2 text-right">Avg cost</th>
            <th scope="col" className="py-2 text-right">Last</th>
            <th scope="col" className="py-2 text-right">Value</th>
            <th scope="col" className="py-2 text-right">Unrealised</th>
            <th scope="col" className="py-2 text-right">Realised</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ holding, price, value, unrealised, quality, source }) => {
            const pnl = formatSignedMoney(unrealised);
            const realised = formatSignedMoney(holding.realised_pnl);
            return (
              <tr key={holding.instrument_id} className="border-t border-slate-100">
                <th scope="row" className="py-2 text-left font-normal">
                  <Link to={`/stocks/${holding.instrument_id}`} className="font-medium text-emerald-700">
                    {holding.symbol}
                  </Link>
                  {/* Spec Section 4.5: the engine freezes a suspended position
                      -- a sell is refused and the valuation sticks at the last
                      known price -- so the row has to say why, or the user
                      finds out by trying to sell. Same amber chip as the data
                      quality marker beside it. */}
                  {holding.is_suspended && (
                    <span role="status" className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-xs text-amber-800">
                      Suspended
                    </span>
                  )}
                  {quality !== null && quality !== "live" && (
                    <span role="status" className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-xs text-amber-800">
                      {priceQualityLabel(quality, source)}
                    </span>
                  )}
                </th>
                <td className="py-2 text-right">{formatQty(holding.qty)}</td>
                <td className="py-2 text-right">{formatPrice(holding.avg_cost)}</td>
                <td className="py-2 text-right">{formatPrice(price)}</td>
                <td className="py-2 text-right">{formatMoney(value)}</td>
                <td className={`py-2 text-right ${pnl.direction === "down" ? "text-rose-600" : pnl.direction === "up" ? "text-emerald-700" : ""}`}>
                  {pnl.text}
                </td>
                <td className={`py-2 text-right ${realised.direction === "down" ? "text-rose-600" : realised.direction === "up" ? "text-emerald-700" : ""}`}>
                  {realised.text}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
