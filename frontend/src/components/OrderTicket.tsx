import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useMemo, useState } from "react";
import { tradingApi } from "../api/trading";
import type { OrderIn, OrderSide, OrderType, Validity } from "../api/types";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { formatMoney, formatQty } from "../lib/money";
import { usePortfolio } from "../portfolio/PortfolioContext";

// Friendly labels for the charge components the preview endpoint returns.
// Falling back to the raw key (rather than hiding it) means a rate the
// backend adds later still shows up here, just under a plainer name, instead
// of silently vanishing from the breakdown.
const CHARGE_LABELS: Record<string, string> = {
  stt: "STT",
  exchange_txn: "Exchange transaction charge",
  ipft: "IPFT",
  sebi: "SEBI fee",
  stamp_duty: "Stamp duty",
  gst: "GST",
  dp: "DP charges",
  brokerage: "Brokerage",
};

function chargeLabel(key: string): string {
  return CHARGE_LABELS[key] ?? key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

// Narrowing a controlled <select>'s own value back to the literal union it
// offers -- the option list is ours, so this is a real check, not a guess.
function parseOrderType(value: string): OrderType {
  return value === "limit" ? "limit" : "market";
}

function parseValidity(value: string): Validity {
  return value === "GTC" ? "GTC" : "DAY";
}

export function OrderTicket({ instrumentId, symbol }: { instrumentId: number; symbol: string }) {
  const { selectedId, isPending: portfolioPending } = usePortfolio();
  const [side, setSide] = useState<OrderSide>("buy");
  const [type, setType] = useState<OrderType>("market");
  const [qty, setQty] = useState("");
  const [limitPrice, setLimitPrice] = useState("");
  const [validity, setValidity] = useState<Validity>("DAY");
  const [showCharges, setShowCharges] = useState(false);
  const queryClient = useQueryClient();

  // The body is built once and used for both the preview and the placement,
  // so what the user agreed to is exactly what gets sent.
  const body = useMemo<OrderIn | null>(() => {
    if (selectedId === null || qty.trim() === "") return null;
    if (type === "limit" && limitPrice.trim() === "") return null;
    return {
      portfolio_id: selectedId,
      instrument_id: instrumentId,
      side,
      type,
      qty: qty.trim(),
      limit_price: type === "limit" ? limitPrice.trim() : null,
      validity,
    };
  }, [selectedId, instrumentId, side, type, qty, limitPrice, validity]);

  // Debounced so typing a quantity does not fire a request per keystroke.
  const debounced = useDebouncedValue(body, 300);

  const preview = useQuery({
    queryKey: ["order-preview", debounced],
    queryFn: () => {
      // `enabled` below keeps this from ever running with a null body, but
      // that gate is invisible to the type checker -- narrow for real here
      // rather than asserting it away.
      if (debounced === null) throw new Error("order preview query ran without a prepared order");
      return tradingApi.previewOrder(debounced);
    },
    enabled: debounced !== null,
    retry: false,
  });

  const place = useMutation({
    mutationFn: () => {
      if (body === null) throw new Error("place order ran without a prepared order");
      return tradingApi.placeOrder(body);
    },
    onSuccess: () => {
      // Cash, holdings and the blotter all moved.
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      void queryClient.invalidateQueries({ queryKey: ["holdings"] });
      void queryClient.invalidateQueries({ queryKey: ["orders"] });
      setQty("");
    },
  });

  // Only once the list has definitely finished loading and is definitely
  // empty do we swap the form out for this message -- `usePortfolio` is
  // pending (not yet fetched) on first render for every mount, portfolio or
  // not, so gating on `selectedId === null` alone would show "create a
  // portfolio" to everyone for an instant, portfolio included.
  if (!portfolioPending && selectedId === null) {
    return <p className="text-slate-500">Create a portfolio to start trading.</p>;
  }

  // True while the quote on screen no longer corresponds to the order as
  // currently entered -- either the debounce timer hasn't caught up with the
  // latest keystroke, or the request for the settled value is still in
  // flight. Showing the previous quote through this window would be exactly
  // the stale figure the preview endpoint exists to prevent.
  const calculating = body !== null && (body !== debounced || preview.isFetching);
  const placeDisabled =
    body === null || calculating || preview.isError || !preview.data || place.isPending;

  // Named without a `use` prefix on purpose: this is a plain click handler,
  // not a hook, even though it reads the preview's own numbers.
  function applyTenPercentOfCash() {
    if (!preview.data) return;
    const cash = Number(preview.data.available_cash);
    const price = Number(preview.data.estimated_price);
    if (!(price > 0)) return;
    // Arithmetic on figures the server already supplied, for an input field --
    // not a charge calculation, so doing it here does not violate the "never
    // compute a charge on the client" rule.
    setQty(String(Math.floor((0.1 * cash) / price)));
  }

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        place.mutate();
      }}
      className="space-y-4 rounded-lg border border-slate-200 bg-white p-4"
    >
      <h2 className="text-lg font-semibold">Trade {symbol}</h2>

      <div role="group" aria-label="Side" className="flex gap-2">
        <button
          type="button"
          aria-pressed={side === "buy"}
          onClick={() => setSide("buy")}
          className={`flex-1 rounded-md border px-3 py-2 text-sm font-medium ${
            side === "buy" ? "border-emerald-600 bg-emerald-50 text-emerald-700" : "border-slate-300"
          }`}
        >
          Buy
        </button>
        <button
          type="button"
          aria-pressed={side === "sell"}
          onClick={() => setSide("sell")}
          className={`flex-1 rounded-md border px-3 py-2 text-sm font-medium ${
            side === "sell" ? "border-rose-600 bg-rose-50 text-rose-700" : "border-slate-300"
          }`}
        >
          Sell
        </button>
      </div>

      <div className="grid grid-cols-2 gap-3">
        <div>
          <label htmlFor="order-type" className="block text-sm font-medium text-slate-700">
            Order type
          </label>
          <select
            id="order-type"
            value={type}
            onChange={(e) => setType(parseOrderType(e.target.value))}
            className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
          >
            <option value="market">Market</option>
            <option value="limit">Limit</option>
          </select>
        </div>
        <div>
          <label htmlFor="order-validity" className="block text-sm font-medium text-slate-700">
            Validity
          </label>
          <select
            id="order-validity"
            value={validity}
            onChange={(e) => setValidity(parseValidity(e.target.value))}
            className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
          >
            <option value="DAY">Day</option>
            <option value="GTC">Good till cancelled</option>
          </select>
        </div>
      </div>

      <div>
        <label htmlFor="order-qty" className="block text-sm font-medium text-slate-700">
          Quantity
        </label>
        <div className="mt-1 flex gap-2">
          <input
            id="order-qty"
            type="text"
            inputMode="decimal"
            value={qty}
            onChange={(e) => setQty(e.target.value)}
            className="w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
          />
          <button
            type="button"
            onClick={applyTenPercentOfCash}
            disabled={!preview.data}
            className="whitespace-nowrap rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100 disabled:opacity-50"
          >
            Use 10% of cash
          </button>
        </div>
        {preview.data && (
          <p className="mt-1 text-xs text-slate-500">
            Current holding: {formatQty(preview.data.holding_qty)} shares
          </p>
        )}
      </div>

      {type === "limit" && (
        <div>
          <label htmlFor="order-limit-price" className="block text-sm font-medium text-slate-700">
            Limit price
          </label>
          <input
            id="order-limit-price"
            type="text"
            inputMode="decimal"
            required
            value={limitPrice}
            onChange={(e) => setLimitPrice(e.target.value)}
            className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
          />
        </div>
      )}

      <div className="space-y-2 rounded-md bg-slate-50 p-3">
        {body === null ? (
          <p className="text-sm text-slate-500">Enter an order to see a quote.</p>
        ) : calculating ? (
          <p className="text-sm text-slate-500">Calculating…</p>
        ) : preview.isError ? (
          <p role="alert" className="text-sm text-rose-600">
            {preview.error.message}
          </p>
        ) : preview.data ? (
          <>
            <div className="flex items-center justify-between text-sm">
              <span>Estimated price</span>
              <span className="font-semibold">{formatMoney(preview.data.estimated_price)}</span>
            </div>
            <div className="flex items-center justify-between text-sm text-slate-500">
              <span>Reference price</span>
              <span>{formatMoney(preview.data.reference_price)}</span>
            </div>

            <div className="flex items-center justify-between text-sm">
              <span>Charges</span>
              <span>{formatMoney(preview.data.charges_total)}</span>
            </div>
            <button
              type="button"
              aria-expanded={showCharges}
              onClick={() => setShowCharges((v) => !v)}
              className="text-sm text-sky-700 underline"
            >
              {showCharges ? "Hide charges breakdown" : "Show charges breakdown"}
            </button>
            {showCharges && (
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-sm">
                {Object.entries(preview.data.charges).map(([key, value]) => (
                  <Fragment key={key}>
                    <dt className="text-slate-500">{chargeLabel(key)}</dt>
                    <dd className="text-right">{formatMoney(value)}</dd>
                  </Fragment>
                ))}
              </dl>
            )}

            <div className="flex items-center justify-between border-t border-slate-200 pt-2 text-sm">
              <span>Total required</span>
              <span className="font-semibold">{formatMoney(preview.data.cash_required)}</span>
            </div>
            <div className="flex items-center justify-between text-sm text-slate-500">
              <span>Available cash</span>
              <span>{formatMoney(preview.data.available_cash)}</span>
            </div>

            {/* Said before the user places, not after: nothing in this
                milestone fills a pending order, so an order that will not
                fill now would otherwise just sit there unexplained. */}
            <p className="text-sm text-slate-700">
              {preview.data.fills_now
                ? "This order will fill now."
                : preview.data.market_open
                  ? "This order will not fill immediately — it will sit pending until it can be matched."
                  : "The market is closed — this order will sit pending until the next session opens."}
            </p>

            {preview.data.warnings.length > 0 && (
              <ul className="list-inside list-disc space-y-1 text-sm text-amber-700">
                {preview.data.warnings.map((warning, i) => (
                  <li key={i}>{warning}</li>
                ))}
              </ul>
            )}
          </>
        ) : null}
      </div>

      <button
        type="submit"
        disabled={placeDisabled}
        className="w-full rounded-md bg-emerald-600 px-3 py-2 text-sm font-semibold text-white disabled:opacity-50"
      >
        {place.isPending ? "Placing…" : "Place order"}
      </button>

      {place.isError && (
        <p role="alert" className="text-sm text-rose-600">
          {place.error.message}
        </p>
      )}
      {place.isSuccess && (
        <p role="status" className="text-sm text-emerald-700">
          Order {place.data.order.status}
          {place.data.fill ? ` at ${formatMoney(place.data.fill.price)}` : ""}.
        </p>
      )}
    </form>
  );
}
