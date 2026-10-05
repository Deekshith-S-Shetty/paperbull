import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { tradingApi } from "../api/trading";
import { HoldingsTable } from "../components/HoldingsTable";
import { MarketMood } from "../components/MarketMood";
import { OrdersTable } from "../components/OrdersTable";
import { formatMoney, formatSignedMoney } from "../lib/money";
import { valuation } from "../lib/valuation";
import { usePortfolio } from "../portfolio/PortfolioContext";

export function DashboardPage() {
  const { selectedId, isPending, isError } = usePortfolio();

  // `enabled` keeps each query from running while selectedId is null, but that
  // gate is invisible to the type checker -- narrow for real inside queryFn
  // rather than asserting it away, so a future bug here fails loudly instead
  // of silently calling the API with a bad id. Same pattern as OrdersPage.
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
  const orders = useQuery({
    // Matches OrdersPage's "all" key so one ["orders"] invalidation after
    // placing or cancelling an order refreshes both screens.
    queryKey: ["orders", selectedId, "all"],
    queryFn: () => {
      if (selectedId === null) throw new Error("orders query ran without a selected portfolio");
      return tradingApi.orders(selectedId);
    },
    enabled: selectedId !== null,
  });

  // `isPending` covers the portfolio list not having settled yet -- the very
  // first load, or paused offline -- for every user, not just one with no
  // portfolio. Reading selectedId === null on its own would flash "create a
  // portfolio" at everyone for a moment, portfolio or not.
  if (isPending) {
    return (
      <section className="space-y-4">
        <MarketMood />
        <h1 className="text-2xl font-semibold">Dashboard</h1>
        <p className="text-slate-500">Loading…</p>
      </section>
    );
  }

  // A failed list is not an empty one either -- offering to create a
  // portfolio here would be wrong for a user who already has one.
  if (isError) {
    return (
      <section className="space-y-4">
        <MarketMood />
        <h1 className="text-2xl font-semibold">Dashboard</h1>
        <p role="alert" className="text-rose-600">
          Could not load your portfolios.
        </p>
      </section>
    );
  }

  if (selectedId === null) {
    return (
      <section className="space-y-4">
        <MarketMood />
        <h1 className="text-2xl font-semibold">Dashboard</h1>
        <p className="text-slate-500">Create a portfolio to start paper trading.</p>
      </section>
    );
  }

  const money = portfolio.data ? valuation(portfolio.data.cash, holdings.data ?? []) : null;
  const unrealised = money ? formatSignedMoney(money.unrealised) : null;
  const realised = money ? formatSignedMoney(money.realised) : null;

  return (
    <section className="space-y-6">
      <MarketMood />
      <h1 className="text-2xl font-semibold">Dashboard</h1>

      {portfolio.isError ? (
        <p role="alert" className="text-rose-600">
          {portfolio.error.message}
        </p>
      ) : money && portfolio.data && unrealised && realised ? (
        <>
          <dl className="grid grid-cols-2 gap-4 md:grid-cols-5">
            <div>
              <dt className="text-sm text-slate-500">Portfolio value</dt>
              <dd className="text-xl font-semibold">{formatMoney(money.total)}</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Cash</dt>
              <dd className="text-xl">{formatMoney(portfolio.data.cash)}</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Invested</dt>
              <dd className="text-xl">{formatMoney(money.invested)}</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Unrealised</dt>
              <dd
                className={`text-xl ${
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
                className={`text-xl ${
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
            // Same rule as PortfolioPage: a missing price is not a zero price,
            // so this says plainly that some positions were left out instead
            // of letting the total above look complete when it understates it.
            <p className="text-sm text-amber-700">
              {money.unpriced} position{money.unpriced === 1 ? " has" : "s have"} no known price, so{" "}
              {money.unpriced === 1 ? "it is" : "they are"} left out of the total above.
            </p>
          )}
        </>
      ) : (
        <p className="text-slate-500">Loading…</p>
      )}

      {/* Stated rather than drawn: an equity curve needs portfolio_snapshots,
          which the next milestone adds. An empty chart would read as broken. */}
      <p className="text-sm text-slate-600">
        The equity curve and the comparison against Nifty 50 arrive with the next milestone, once
        daily portfolio snapshots are recorded.
      </p>

      <div className="space-y-2">
        <div className="flex items-baseline justify-between">
          <h2 className="text-lg font-semibold">Open positions</h2>
          <Link to="/portfolio" className="text-sm text-emerald-700">
            View portfolio
          </Link>
        </div>
        {holdings.isError ? (
          <p role="alert" className="text-rose-600">
            {holdings.error.message}
          </p>
        ) : holdings.data ? (
          <HoldingsTable holdings={holdings.data} limit={5} />
        ) : (
          <p className="text-slate-500">Loading…</p>
        )}
      </div>

      <div className="space-y-2">
        <div className="flex items-baseline justify-between">
          <h2 className="text-lg font-semibold">Recent orders</h2>
          <Link to="/orders" className="text-sm text-emerald-700">
            View all orders
          </Link>
        </div>
        <p className="text-sm text-slate-600">
          An order that cannot fill immediately is accepted and left pending. In this milestone
          nothing fills a pending order — session-open fills and stop-loss and target triggers
          arrive in the next one.
        </p>
        {orders.isError ? (
          <p role="alert" className="text-rose-600">
            {orders.error.message}
          </p>
        ) : orders.data ? (
          <OrdersTable orders={orders.data} limit={5} />
        ) : (
          <p className="text-slate-500">Loading…</p>
        )}
      </div>
    </section>
  );
}
