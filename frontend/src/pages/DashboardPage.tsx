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

  // Holdings must actually be in hand before valuation runs on them -- a
  // defaulted empty array here would let a holdings request that is still in
  // flight, or one that failed outright, pass for a portfolio with no
  // positions, understating the total with nothing on screen to say so.
  const money = portfolio.data && holdings.data ? valuation(portfolio.data.cash, holdings.data) : null;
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
      <MarketMood />
      <h1 className="text-2xl font-semibold">Dashboard</h1>

      {portfolio.isError ? (
        <p role="alert" className="text-rose-600">
          {portfolio.error.message}
        </p>
      ) : portfolio.data ? (
        <>
          <dl className="grid grid-cols-2 gap-4 md:grid-cols-5">
            <div>
              <dt className="text-sm text-slate-500">Portfolio value</dt>
              <dd className={`text-xl font-semibold ${money ? "" : "text-slate-400"}`}>
                {money ? formatMoney(money.total) : derivedPlaceholder}
              </dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Cash</dt>
              {/* Cash comes straight off the portfolio and never depends on
                  holdings, so it renders the moment the portfolio does --
                  even while the four figures below it are still waiting on
                  holdings, or holdings have failed outright. */}
              <dd className="text-xl">{formatMoney(portfolio.data.cash)}</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Invested</dt>
              <dd className={`text-xl ${money ? "" : "text-slate-400"}`}>
                {money ? formatMoney(money.invested) : derivedPlaceholder}
              </dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Unrealised</dt>
              <dd
                className={`text-xl ${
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
                className={`text-xl ${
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
            // Said here too, not only down in "Open positions" -- a user
            // reading this summary should not have to scroll past it to
            // learn that four of its five tiles are not actually known.
            <p role="alert" className="text-rose-600">
              {holdings.error.message}
            </p>
          )}
          {money && money.unpriced > 0 && (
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
