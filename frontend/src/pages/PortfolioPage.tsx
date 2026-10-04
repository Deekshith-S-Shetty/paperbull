import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { tradingApi } from "../api/trading";
import { HoldingsTable } from "../components/HoldingsTable";
import { formatMoney, formatPrice, formatQty, formatSignedMoney } from "../lib/money";
import { valuation } from "../lib/valuation";
import { usePortfolio } from "../portfolio/PortfolioContext";

export function PortfolioPage() {
  const { selectedId, select } = usePortfolio();
  const [confirming, setConfirming] = useState(false);
  const queryClient = useQueryClient();

  // `enabled` keeps each query from running while selectedId is null, but that
  // gate is invisible to the type checker -- narrow for real inside queryFn
  // rather than asserting it away, so a future bug here fails loudly instead
  // of silently calling the API with a bad id.
  const portfolio = useQuery({
    queryKey: ["portfolio", selectedId],
    queryFn: () => {
      if (selectedId === null) throw new Error("portfolio query ran without a selected portfolio");
      return tradingApi.portfolio(selectedId);
    },
    enabled: selectedId !== null,
  });
  const holdings = useQuery({
    queryKey: ["holdings", selectedId],
    queryFn: () => {
      if (selectedId === null) throw new Error("holdings query ran without a selected portfolio");
      return tradingApi.holdings(selectedId);
    },
    enabled: selectedId !== null,
  });
  const fills = useQuery({
    queryKey: ["fills", selectedId],
    queryFn: () => {
      if (selectedId === null) throw new Error("fills query ran without a selected portfolio");
      return tradingApi.fills(selectedId);
    },
    enabled: selectedId !== null,
  });

  const reset = useMutation({
    mutationFn: () => {
      if (selectedId === null) throw new Error("reset ran without a selected portfolio");
      return tradingApi.resetPortfolio(selectedId);
    },
    onSuccess: (fresh) => {
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      // Reset archives the portfolio we were just looking at and creates a new
      // one -- landing the user back on the id they already had would put them
      // on the now read-only archive, which is exactly the bug the portfolio
      // context went through three review rounds to prevent.
      select(fresh.id);
      setConfirming(false);
    },
  });

  if (selectedId === null) {
    return <p className="text-slate-500">Create a portfolio to start trading.</p>;
  }
  if (!portfolio.data) return <p className="text-slate-500">Loading…</p>;

  const money = valuation(portfolio.data.cash, holdings.data ?? []);
  const unrealised = formatSignedMoney(money.unrealised);
  const realised = formatSignedMoney(money.realised);

  return (
    <section className="space-y-6">
      <h1 className="text-2xl font-semibold">{portfolio.data.name}</h1>
      <dl className="grid grid-cols-2 gap-4 md:grid-cols-5">
        <div>
          <dt className="text-sm text-slate-500">Total value</dt>
          <dd className="text-lg font-semibold">{formatMoney(money.total)}</dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Invested</dt>
          <dd className="text-lg">{formatMoney(money.invested)}</dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Cash</dt>
          <dd className="text-lg">{formatMoney(portfolio.data.cash)}</dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Unrealised</dt>
          <dd
            className={`text-lg ${
              unrealised.direction === "down"
                ? "text-rose-600"
                : unrealised.direction === "up"
                  ? "text-emerald-700"
                  : ""
            }`}
          >
            {unrealised.text}
          </dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Realised</dt>
          <dd
            className={`text-lg ${
              realised.direction === "down"
                ? "text-rose-600"
                : realised.direction === "up"
                  ? "text-emerald-700"
                  : ""
            }`}
          >
            {realised.text}
          </dd>
        </div>
      </dl>
      {money.unpriced > 0 && (
        // A missing price is not a zero price: this says plainly that some
        // positions were left out, rather than letting the total above look
        // complete when it is actually understated.
        <p className="text-sm text-amber-700">
          {money.unpriced} position{money.unpriced === 1 ? " has" : "s have"} no known price, so{" "}
          {money.unpriced === 1 ? "it is" : "they are"} left out of the total above.
        </p>
      )}

      <div className="space-y-2">
        <h2 className="text-lg font-semibold">Holdings</h2>
        <HoldingsTable holdings={holdings.data ?? []} />
      </div>

      <div className="space-y-2">
        <h2 className="text-lg font-semibold">Fills</h2>
        {/* "Fills", not "closed trades": M2a exposes no trade-level
            aggregation of buys against sells, so this lists fills with their
            own charge breakdown -- what the data actually supports. */}
        {(fills.data ?? []).length === 0 ? (
          <p className="text-slate-500">No fills yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-slate-500">
                <tr>
                  <th scope="col" className="py-2">
                    Filled
                  </th>
                  <th scope="col" className="py-2 text-right">
                    Qty
                  </th>
                  <th scope="col" className="py-2 text-right">
                    Price
                  </th>
                  <th scope="col" className="py-2 text-right">
                    Charges
                  </th>
                  <th scope="col" className="py-2">
                    Price source
                  </th>
                </tr>
              </thead>
              <tbody>
                {(fills.data ?? []).map((f) => (
                  <tr key={f.order_id} className="border-t border-slate-100">
                    <td className="py-2">{new Date(f.filled_at).toLocaleString("en-IN")}</td>
                    <td className="py-2 text-right">{formatQty(f.qty)}</td>
                    <td className="py-2 text-right">{formatPrice(f.price)}</td>
                    <td className="py-2 text-right">{formatMoney(f.charges_total)}</td>
                    <td className="py-2">{f.data_quality}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {reset.error && (
        <p role="alert" className="text-rose-600">
          {reset.error.message}
        </p>
      )}
      {confirming ? (
        <div className="space-y-2 rounded-md border border-amber-300 bg-amber-50 p-4">
          <p className="text-sm text-amber-900">
            This portfolio will be <strong>archived</strong> read-only — its orders and fills stay
            visible but nothing can trade through it again — and a new one will be created with
            ₹10,00,000 of fresh cash.
          </p>
          <div className="flex gap-2">
            <button
              onClick={() => reset.mutate()}
              disabled={reset.isPending}
              className="rounded-md bg-amber-600 px-3 py-1 text-sm text-white"
            >
              Reset portfolio
            </button>
            <button
              onClick={() => setConfirming(false)}
              className="rounded-md border border-slate-300 px-3 py-1 text-sm"
            >
              Keep it
            </button>
          </div>
        </div>
      ) : (
        <button
          onClick={() => setConfirming(true)}
          className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100"
        >
          Reset this portfolio
        </button>
      )}
    </section>
  );
}
