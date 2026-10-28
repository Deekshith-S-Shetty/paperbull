import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { tradingApi } from "../api/trading";
import { EquityCurve } from "../components/EquityCurve";
import { HoldingsTable } from "../components/HoldingsTable";
import { priceQualityLabel } from "../lib/dataQuality";
import { formatMoney, formatPrice, formatQty, formatSignedMoney } from "../lib/money";
import { valuation } from "../lib/valuation";
import { NO_PORTFOLIO, usePortfolio } from "../portfolio/PortfolioContext";

export function PortfolioPage() {
  const {
    selectedId,
    select,
    isPending: portfoliosPending,
    isError: portfoliosError,
  } = usePortfolio();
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

  // `isPending` covers the portfolio list not having settled yet -- the very
  // first load, or paused offline -- for every user, not just one with no
  // portfolio. Reading selectedId === null on its own would flash "create a
  // portfolio" at everyone for a moment, portfolio or not. Same gate as
  // DashboardPage, OrdersPage and OrderTicket.
  if (portfoliosPending) {
    return <p className="text-slate-500">Loading…</p>;
  }
  // A failed list is not an empty one either -- offering to create a
  // portfolio here would be wrong for a user who already has one.
  if (portfoliosError) {
    return (
      <p role="alert" className="text-rose-600">
        Could not load your portfolios.
      </p>
    );
  }
  if (selectedId === null) {
    return <p className="text-slate-500">{NO_PORTFOLIO}</p>;
  }
  // A failed fetch of the portfolio itself must say so, not sit on "Loading…"
  // for as long as the user is prepared to wait.
  if (portfolio.isError) {
    return (
      <p role="alert" className="text-rose-600">
        {portfolio.error.message}
      </p>
    );
  }
  if (!portfolio.data) return <p className="text-slate-500">Loading…</p>;

  // Holdings must actually be in hand before valuation runs on them -- a
  // defaulted empty array here would let a holdings request that is still in
  // flight, or one that failed outright, pass for a portfolio with no
  // positions, understating the total with nothing on screen to say so. Same
  // distinction as DashboardPage: cash is known the moment the portfolio
  // resolves and keeps rendering; only the derived figures wait on holdings.
  const money = holdings.data ? valuation(portfolio.data.cash, holdings.data) : null;
  const unrealised = money ? formatSignedMoney(money.unrealised) : null;
  const realised = money ? formatSignedMoney(money.realised) : null;
  // Shown in place of a figure that needs holdings but hasn't gotten them yet.
  // Never a number, and never DASH -- DASH is this codebase's "no known
  // value" (an unpriced holding, a null limit price), which would read here
  // as a confident zero rather than "still arriving" or "something went
  // wrong", exactly the conflation this fix exists to remove.
  const derivedPlaceholder = holdings.isError ? "Unavailable" : "Loading…";

  return (
    <section className="space-y-6">
      <h1 className="text-2xl font-semibold">{portfolio.data.name}</h1>
      <dl className="grid grid-cols-2 gap-4 md:grid-cols-5">
        <div>
          <dt className="text-sm text-slate-500">Total value</dt>
          <dd className={`text-lg font-semibold ${money ? "" : "text-slate-400"}`}>
            {money ? formatMoney(money.total) : derivedPlaceholder}
          </dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Holdings value</dt>
          <dd className={`text-lg ${money ? "" : "text-slate-400"}`}>
            {money ? formatMoney(money.holdingsValue) : derivedPlaceholder}
          </dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Cash</dt>
          {/* Cash comes straight off the portfolio and never depends on
              holdings, so it renders the moment the portfolio does -- even
              while the figures beside it are still waiting on holdings, or
              holdings have failed outright. */}
          <dd className="text-lg">{formatMoney(portfolio.data.cash)}</dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Unrealised</dt>
          <dd
            className={`text-lg ${
              unrealised === null
                ? "text-slate-400"
                : unrealised.direction === "down"
                  ? "text-rose-600"
                  : unrealised.direction === "up"
                    ? "text-emerald-700"
                    : ""
            }`}
          >
            {unrealised ? unrealised.text : derivedPlaceholder}
          </dd>
        </div>
        <div>
          <dt className="text-sm text-slate-500">Realised</dt>
          <dd
            className={`text-lg ${
              realised === null
                ? "text-slate-400"
                : realised.direction === "down"
                  ? "text-rose-600"
                  : realised.direction === "up"
                    ? "text-emerald-700"
                    : ""
            }`}
          >
            {realised ? realised.text : derivedPlaceholder}
          </dd>
        </div>
      </dl>
      {holdings.isError && (
        // Said here too, not only down under "Holdings" -- a user reading
        // these figures should not have to scroll past them to learn that
        // four of the five are not actually known.
        <p role="alert" className="text-rose-600">
          {holdings.error.message}
        </p>
      )}
      {money && money.unpriced > 0 && (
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
        {holdings.isError ? (
          <p role="alert" className="text-rose-600">
            {holdings.error.message}
          </p>
        ) : holdings.data ? (
          <HoldingsTable holdings={holdings.data} />
        ) : (
          <p className="text-slate-500">Loading…</p>
        )}
      </div>

      <div className="space-y-2">
        <h2 className="text-lg font-semibold">Fills</h2>
        {/* "Fills", not "closed trades": M2a exposes no trade-level
            aggregation of buys against sells, so this lists fills with their
            own charge breakdown -- what the data actually supports. */}
        {fills.isError ? (
          <p role="alert" className="text-rose-600">
            {fills.error.message}
          </p>
        ) : !fills.data ? (
          <p className="text-slate-500">Loading…</p>
        ) : fills.data.length === 0 ? (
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
                  {/* Not "Price source": the field is `data_quality`, which
                      says how trustworthy the fill price was, not which
                      producer it came from. */}
                  <th scope="col" className="py-2">
                    Price quality
                  </th>
                </tr>
              </thead>
              <tbody>
                {fills.data.map((f) => (
                  <tr key={f.order_id} className="border-t border-slate-100">
                    <td className="py-2">{new Date(f.filled_at).toLocaleString("en-IN")}</td>
                    <td className="py-2 text-right">{formatQty(f.qty)}</td>
                    <td className="py-2 text-right">{formatPrice(f.price)}</td>
                    <td className="py-2 text-right">{formatMoney(f.charges_total)}</td>
                    <td className="py-2">{priceQualityLabel(f.data_quality)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="space-y-2">
        <h2 className="text-lg font-semibold">Equity curve</h2>
        <EquityCurve portfolioId={selectedId} />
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
