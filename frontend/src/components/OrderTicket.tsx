import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { tradingApi } from "../api/trading";
import type { ExitPlanIn, Holding, OrderIn, OrderSide, OrderType, Validity } from "../api/types";
import { priceQualityLabel } from "../lib/dataQuality";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { formatMoney, formatQty } from "../lib/money";
import { NO_PORTFOLIO, usePortfolio } from "../portfolio/PortfolioContext";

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
  const { selectedId, isPending: portfolioPending, isError: portfolioError } = usePortfolio();
  const [side, setSide] = useState<OrderSide>("buy");
  const [type, setType] = useState<OrderType>("market");
  const [qty, setQty] = useState("");
  const [limitPrice, setLimitPrice] = useState("");
  const [validity, setValidity] = useState<Validity>("DAY");
  const [showCharges, setShowCharges] = useState(false);
  // The exit-plan inputs themselves. Plain strings, typed by the user and
  // validated/aligned by the server -- never parsed into a number here (no
  // money arithmetic in this file).
  const [stopLoss, setStopLoss] = useState("");
  const [target, setTarget] = useState("");
  const [exitDate, setExitDate] = useState("");
  // null until the user answers the keep/replace prompt (section 4.3). "keep" means
  // the PUT below must not fire at all; "replace" means the inputs are shown
  // (pre-filled from the existing plan) for the user to edit over.
  const [planDecision, setPlanDecision] = useState<"keep" | "replace" | null>(null);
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

  // Whether the user currently holds this instrument, and how much -- the
  // one piece of state the exit-plan section needs that the preview
  // endpoint cannot give it, since the preview only returns `holding_qty`
  // once a quantity has been typed. Fetched on **both** sides: a buy needs
  // it as much as a sell, because an exit plan is keyed on a holding and
  // only a fill creates one (`execute_fill`), so a buy that will be left
  // pending by a user who holds nothing has nothing to attach a plan to --
  // and offering the inputs anyway is what made `PUT /exit-plan` answer the
  // server's raw "No holding on instrument <id> in this portfolio" in the
  // panel where the figures were typed. The market is closed for most of a
  // day, so that was the ordinary path, not an edge case.
  const holdings = useQuery({
    queryKey: ["holdings", selectedId],
    queryFn: () => {
      if (selectedId === null) throw new Error("holdings query ran without a selected portfolio");
      return tradingApi.holdings(selectedId);
    },
    enabled: selectedId !== null,
    retry: false,
  });
  const heldQty = (holdings.data ?? []).find(
    (h: Holding) => h.instrument_id === instrumentId,
  )?.qty;
  const holdsPosition = heldQty !== undefined && Number(heldQty) !== 0;

  // The section exists on a buy, and on a sell only for someone who holds
  // the stock -- a sell by a non-holder is rejected before anything can be
  // attached to anything. What the section *offers* inside that is
  // `planAttachment` below, which is a different question.
  const showExitPlan = side === "buy" || holdsPosition;

  // 404 is the server's deliberate "no plan" signal (so a plan with every
  // field null stays distinguishable from no plan at all) and must resolve
  // exactly like one here, rather than surfacing as a fetch error -- an
  // error here is reserved for the fetch genuinely failing (e.g. a 503,
  // "we do not know"), which is a different fact from "no plan" and must
  // not render the same way.
  const exitPlan = useQuery({
    queryKey: ["exit-plan", selectedId, instrumentId],
    queryFn: async () => {
      if (selectedId === null) throw new Error("exit plan query ran without a selected portfolio");
      try {
        return await tradingApi.exitPlan(selectedId, instrumentId);
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) return null;
        throw err;
      }
    },
    enabled: selectedId !== null && showExitPlan,
    retry: false,
  });

  // Settled successfully (not still loading, not failed) is the only state
  // in which `exitPlan.data` can be trusted to mean what it says -- while
  // pending it is merely not-yet-known, which must not be read as "no plan"
  // either (that is exactly the 503-vs-404 conflation this screen exists to
  // avoid).
  const planKnown = !exitPlan.isPending && !exitPlan.isError;
  const planData = exitPlan.data;
  const hasExistingPlan = planKnown && planData !== null && planData !== undefined;

  // True while the quote on screen no longer corresponds to the order as
  // currently entered -- either the debounce timer hasn't caught up with the
  // latest keystroke, or the request for the settled value is still in
  // flight. Showing the previous quote through this window would be exactly
  // the stale figure the preview endpoint exists to prevent.
  const calculating = body !== null && (body !== debounced || preview.isFetching);

  // --- Will a holding exist for this instrument after this order, and does
  //     it already have a plan? -------------------------------------------
  //
  // Three facts were each defensible alone and together lost a user's
  // stop-loss: this section showed on a sell for anyone holding the stock,
  // the keep/replace prompt was gated on `side === "buy"` (so an existing
  // plan was invisible on the sell path, and the inputs were never
  // pre-filled there), and `PUT /exit-plan` is a full replace that sends
  // `null` for every blank field. A holder with a live stop and target who
  // sold part of the position and typed only a new target therefore wiped
  // the stop-loss silently -- against §4.3, which keeps the plan for the
  // remaining quantity, and which the engine honours (`fills.py` deletes
  // only at `qty == 0`). A *full* sell plus anything typed was worse: it
  // wrote a plan back onto the surviving zero-quantity holding, the one
  // state `fills.py` spends a commit making impossible.
  //
  // Patching those three separately would leave the question all of them
  // turn on unanswered, so it is answered once, here:
  //
  // | This order | Holding afterwards | Existing plan | What is offered |
  // |---|---|---|---|
  // | buy that fills now | yes | no | the three inputs |
  // | buy that fills now | yes | yes | keep/replace, pre-filled (§4.3) |
  // | buy left pending, holds nothing | none -- and none can be created | impossible | nothing, and it says a plan attaches once the shares are held |
  // | buy left pending, already holds | the existing one | either | inputs, or keep/replace: the holding is there now |
  // | sell of part of the position, fills now | yes | either | inputs, or keep/replace: §4.3 keeps it for the remainder |
  // | sell of the whole position, fills now | none | spent by the fill | nothing, and it says the plan goes with the position |
  // | sell left pending -- any quantity, or none typed yet (fills_now is false or not yet known) | unchanged for now | either | inputs, or keep/replace: a generic prompt, since whether this is partial is not yet known |
  //
  // `fills_now` is the server's verdict, never re-derived here, and it is
  // simply unknown until a quantity has been typed and the preview has
  // answered -- so there is a fourth state, and while the answer is unknown
  // this says so rather than offering fields whose fate it cannot predict.
  // Nothing can be dropped silently either way: `placeDisabled` below
  // requires `preview.data`, so by the time anything is sent the verdict is
  // always settled.
  //
  // An existing plan being *proof of a holding* is load-bearing: a plan is
  // keyed on a holding, only `execute_fill` creates one, and the engine
  // deletes it the moment the holding reaches zero -- so `hasExistingPlan`
  // means a position exists even before the holdings query has answered.
  const positionExists = holdsPosition || hasExistingPlan;
  const fillsNow = calculating || preview.data === undefined ? null : preview.data.fills_now;
  // Integer share counts, compared only to decide what this section
  // renders. No money arithmetic, and nothing computed here is stored or
  // sent -- the server owns the real comparison and rejects a sell larger
  // than the holding before anything fills.
  const sellClosesPosition =
    side === "sell" &&
    fillsNow === true &&
    qty.trim() !== "" &&
    heldQty !== undefined &&
    Number(qty) >= Number(heldQty);
  const planAttachment: "attachable" | "closing" | "needs-a-holding" | "unknown" =
    sellClosesPosition
      ? "closing"
      : positionExists || fillsNow === true
        ? "attachable"
        : fillsNow === false
          ? "needs-a-holding"
          : "unknown";

  // The keep/replace prompt (§4.3). No longer buy-only: its job is to make
  // an existing plan visible wherever that plan can be overwritten, and the
  // sell path can overwrite it just as thoroughly. Shown from the moment a
  // known existing plan meets an order that can carry one, until the user
  // actually answers it.
  const askKeepOrReplace =
    hasExistingPlan && planDecision === null && planAttachment === "attachable";

  // One boolean for "the three inputs are on screen", used by the render
  // below *and* by the PUT gate in `place.onSuccess`, so what the user can
  // see is exactly what can be sent. Keeping those two in step is the whole
  // point: typed values survive a side switch or a quantity change (Task
  // 15 made them persist deliberately), so a gate that re-derived its own
  // conditions could fire a PUT for inputs that are no longer displayed.
  const showPlanInputs =
    showExitPlan &&
    planAttachment === "attachable" &&
    planKnown &&
    !askKeepOrReplace &&
    planDecision !== "keep";

  const setPlan = useMutation({
    mutationFn: (args: { portfolioId: number; instrumentId: number; body: ExitPlanIn }) =>
      tradingApi.setExitPlan(args.portfolioId, args.instrumentId, args.body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["exit-plan", selectedId, instrumentId] });
      // Only now, since the write actually landed, is it safe to clear the
      // inputs and the keep/replace decision -- clearing them any earlier
      // (e.g. unconditionally in `place`'s onSuccess, right after firing
      // this mutate and without waiting for it) would mean a 422 below
      // finds them already blank, with nothing left on screen to show the
      // user what they typed or that anything went wrong.
      setStopLoss("");
      setTarget("");
      setExitDate("");
      setPlanDecision(null);
    },
    // Deliberately no onError here. A 422 means the previous plan is still
    // the one in force: resetting `planDecision` to null would bring the
    // keep/replace prompt back as though the Replace click had never
    // landed -- reverting is what makes it look that way -- while the old
    // plan stays silently live underneath. Leaving it exactly as answered
    // keeps the component on the branch that renders the inputs (and, just
    // below them, `setPlan.isError`'s alert with the server's own
    // message), and leaving the typed values untouched means the user can
    // still see, and fix, the exact figures the server objected to.
  });

  // What the form held right after the last placement attempt settled --
  // success or failure. On success, qty/limitPrice included (they get
  // cleared); on failure, the inputs exactly as submitted (nothing is
  // cleared). The confirmation or error below is only still true of what's
  // on screen while the inputs match this snapshot; any edit away from it
  // means that message now refers to an order that is no longer the one in
  // the form, so it needs to go.
  const placedSnapshot = useRef<{
    side: OrderSide;
    type: OrderType;
    qty: string;
    limitPrice: string;
    validity: Validity;
  } | null>(null);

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

      // The exit plan is written only now, after the order it belongs to
      // has actually gone through -- attaching it before placement would
      // let it outlive an order that got rejected. The gate is
      // `showPlanInputs`, the same boolean that puts the three fields on
      // screen: "keep" takes them away, so does a sell that closes the
      // position, and so does an order that will not fill for someone
      // holding nothing -- and in each of those cases there is nothing here
      // to send. Three blank fields is a no-op too: sending them would be
      // the empty-plan body the server rejects with 422, for no reason,
      // since nothing was actually asked for.
      let wrotePlan = false;
      if (selectedId !== null && showPlanInputs) {
        const typedSomething = stopLoss.trim() !== "" || target.trim() !== "" || exitDate.trim() !== "";
        if (typedSomething) {
          wrotePlan = true;
          setPlan.mutate({
            portfolioId: selectedId,
            instrumentId,
            body: {
              stop_loss: stopLoss.trim() === "" ? null : stopLoss.trim(),
              target: target.trim() === "" ? null : target.trim(),
              exit_date: exitDate.trim() === "" ? null : exitDate.trim(),
            },
          });
        }
      }
      // Only clear the exit-plan inputs and decision here when there is
      // nothing pending for them to describe -- "keep", or three blank
      // fields. When a PUT did fire, `setPlan`'s own onSuccess/onError
      // decide that instead: cleared once the write actually lands, left
      // exactly as submitted (with its error visible) if the server
      // rejects it -- so a rejected Replace neither reverts silently nor
      // strands the user retyping what they already typed.
      if (!wrotePlan) {
        setStopLoss("");
        setTarget("");
        setExitDate("");
        setPlanDecision(null);
      }

      setQty("");
      setLimitPrice("");
      placedSnapshot.current = { side, type, qty: "", limitPrice: "", validity };
    },
    // Any failed placement -- a rejection, a network error, the server
    // being unable to answer -- leaves the inputs exactly as submitted
    // (nothing is cleared), so the snapshot is the current, still-displayed
    // values. Without this, the error message from a failed placement
    // would survive every subsequent edit and sit beside an order it no
    // longer describes.
    onError: () => {
      placedSnapshot.current = { side, type, qty, limitPrice, validity };
    },
  });

  // Clears a stale confirmation or error the moment the form stops
  // describing the order it refers to. Compares against the snapshot taken
  // when the last attempt settled -- the post-clear values on success, the
  // submitted values unchanged on failure -- so the very re-render that
  // clears qty/limitPrice on success does not itself look like an edit and
  // wipe the confirmation it just produced.
  useEffect(() => {
    const snapshot = placedSnapshot.current;
    if (snapshot === null) return;
    const unchanged =
      side === snapshot.side &&
      type === snapshot.type &&
      qty === snapshot.qty &&
      limitPrice === snapshot.limitPrice &&
      validity === snapshot.validity;
    if (!unchanged) {
      place.reset();
      placedSnapshot.current = null;
    }
    // `place` itself is intentionally not a dependency: only the inputs the
    // user edits should retrigger this comparison. (No ESLint runs in this
    // project, so there is no disable comment here to earn its keep -- the
    // reason is the comment above.)
  }, [side, type, qty, limitPrice, validity]);

  if (portfolioError) {
    return (
      <p role="alert" className="text-sm text-rose-600">
        Could not load your portfolios right now, so an order cannot be priced or placed. Try
        again in a moment.
      </p>
    );
  }
  // Only once the list has definitely finished loading and is definitely
  // empty do we swap the form out for this message -- `usePortfolio` is
  // pending (not yet fetched) on first render for every mount, portfolio or
  // not, so gating on `selectedId === null` alone would show "create a
  // portfolio" to everyone for an instant, portfolio included.
  if (!portfolioPending && selectedId === null) {
    return <p className="text-slate-500">{NO_PORTFOLIO}</p>;
  }

  const placeDisabled =
    body === null || calculating || preview.isError || !preview.data || place.isPending;

  // A rejection (422 `order_rejected`) is a verdict on this order; anything
  // else (a 503, a dropped connection) is the system failing to answer at
  // all. Collapsing the two into one red "something's wrong" slot would make
  // an infrastructure outage read as a reason the order is bad.
  const rejected = preview.error instanceof ApiError && preview.error.code === "order_rejected";

  // Pending placement is styled and labelled distinctly -- a market order
  // confirms in green because it is settled in seconds; a pending order
  // needs the same attention whether the trader notices the sentence above
  // the button or not, because it will fill later, unattended, at a price
  // nobody has seen yet.
  // Gated on `!calculating` too: without it, the button and the promoted
  // block below would keep describing the *previous* order's pending state
  // while a newer edit is still being priced -- exactly the staleness
  // `calculating` exists to suppress, even though the button stays disabled
  // throughout so nothing is actionable in the meantime.
  const pendingPlacement = !calculating && preview.data !== undefined && !preview.data.fills_now;
  const placeLabel = place.isPending ? "Placing…" : pendingPlacement ? "Place pending order" : "Place order";
  const placeColor = pendingPlacement
    ? "bg-amber-500 text-amber-950"
    : side === "sell"
      ? "bg-rose-600 text-white"
      : "bg-emerald-600 text-white";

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

      {/* Every input below is disabled while `place.isPending`: without that,
          an edit landing between submit and settle (e.g. typing a different
          quantity while a 100-share order is still in flight) would leave a
          settle-time snapshot describing an order the form no longer shows.
          Disabling closes the race at its source, so the existing `onError`/
          `onSuccess` snapshots -- taken when the request settles -- stay
          correct without themselves needing to change. */}
      <div role="group" aria-label="Side" className="flex gap-2">
        <button
          type="button"
          aria-pressed={side === "buy"}
          onClick={() => setSide("buy")}
          disabled={place.isPending}
          className={`flex-1 rounded-md border px-3 py-2 text-sm font-medium disabled:opacity-50 ${
            side === "buy" ? "border-emerald-600 bg-emerald-50 text-emerald-700" : "border-slate-300"
          }`}
        >
          Buy
        </button>
        <button
          type="button"
          aria-pressed={side === "sell"}
          onClick={() => setSide("sell")}
          disabled={place.isPending}
          className={`flex-1 rounded-md border px-3 py-2 text-sm font-medium disabled:opacity-50 ${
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
            disabled={place.isPending}
            className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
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
            disabled={place.isPending}
            className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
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
            disabled={place.isPending}
            className="w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
          />
          {/* Sizing from available cash is meaningless on a sell -- it would
              size a quantity the backend then rejects for exceeding the
              holding -- so the helper simply does not apply to that side. */}
          {side === "buy" && (
            <button
              type="button"
              onClick={applyTenPercentOfCash}
              // Disabled while `calculating` too: it sizes a quantity from
              // `available_cash` and `estimated_price`, the very figures the
              // panel above is refusing to show because they no longer
              // describe the order as entered. Offering a button that reads
              // them anyway would quietly reintroduce the stale quote.
              disabled={!preview.data || calculating || place.isPending}
              className="whitespace-nowrap rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100 disabled:opacity-50"
            >
              Use 10% of cash
            </button>
          )}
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
            disabled={place.isPending}
            className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
          />
        </div>
      )}

      {/* An exit plan on a position the user neither has nor is opening is
          meaningless, so this whole section, fetch included, is gated on
          `showExitPlan` -- and what it offers inside that is `planAttachment`
          (see its table above), because "this section applies" and "a plan
          can be written right now" are two different questions. */}
      {showExitPlan && (
        <div className="space-y-3 rounded-md border border-slate-200 p-3">
          <h3 className="text-sm font-semibold text-slate-700">Exit plan</h3>
          {exitPlan.isError ? (
            // A 503 here means "we do not know", which must not look like
            // "no plan" -- that conflation is exactly what would invite a
            // user to set a stop they already have. So this branch shows
            // neither the prompt nor the inputs, only the fact that the
            // plan could not be read.
            <p role="alert" className="text-sm text-amber-700">
              Could not load this holding&rsquo;s exit plan right now, so it is unavailable:{" "}
              {exitPlan.error.message}
            </p>
          ) : !planKnown ? (
            // Ordered before the verdicts below on purpose: `planAttachment`
            // reads `hasExistingPlan`, so until the plan is known it would
            // be answering with half the facts.
            <p className="text-sm text-slate-500">Loading exit plan…</p>
          ) : planAttachment === "closing" ? (
            // The state the engine spends a commit making impossible, said
            // out loud instead of offered: a sell of the whole position
            // leaves no holding for a plan to belong to, and the plan it
            // had is spent by the same fill (fills.py).
            <p className="text-sm text-slate-600">
              This order sells your whole position, so there will be no holding left to attach an
              exit plan to.
              {hasExistingPlan
                ? " The plan now on it is cleared when the sell fills, exactly as it would be if a stop had done the selling."
                : ""}
            </p>
          ) : planAttachment === "needs-a-holding" ? (
            // Item 2: a plan is keyed on a holding and only a fill creates
            // one, so a `PUT` here would 404 with the server's raw message.
            // Saying so beforehand is the honest version -- the inputs are
            // not offered, so nothing the user typed can be dropped.
            <p className="text-sm text-slate-600">
              This order will be left pending, and a stop-loss, target or exit date attaches to
              shares you actually hold &mdash; so one cannot be set yet. Once this order fills,
              set it here or from the portfolio screen.
            </p>
          ) : planAttachment === "unknown" ? (
            <p className="text-sm text-slate-500">
              Enter a quantity: whether a stop-loss, target or exit date can be attached depends on
              whether this order fills, since a plan attaches to shares you hold.
            </p>
          ) : askKeepOrReplace ? (
            <div className="space-y-2 rounded-md bg-amber-50 p-3 text-sm text-amber-900">
              {/* The existing plan's own values, shown rather than
                  described. This prompt is the only thing standing between
                  a full-replace `PUT` and a stop-loss the user set last
                  week, so the figures at risk have to be on screen -- blank
                  fields beside the words "already has an exit plan" is what
                  read as "no plan set" on the sell path. */}
              <p>This holding already has an exit plan:</p>
              <ul className="list-inside list-disc">
                {planData?.stop_loss ? <li>Stop-loss {formatMoney(planData.stop_loss)}</li> : null}
                {planData?.target ? <li>Target {formatMoney(planData.target)}</li> : null}
                {planData?.exit_date ? <li>Exit date {planData.exit_date}</li> : null}
              </ul>
              <p>
                {/* §4.3's retention rule only actually applies once this is
                    known to be a partial sell that fills now -- `fillsNow`
                    unresolved (no quantity typed yet) or `false` (left
                    pending, the market-closed path most of a day takes)
                    means the typed quantity's relationship to the holding is
                    not yet settled, so asserting the rule here would be a
                    claim the engine has not actually made good on. */}
                {side === "sell" && fillsNow === true
                  ? "Selling part of your position keeps it for the shares you do not sell (section 4.3). Keep it, or replace it with what you set below?"
                  : "Keep it, or replace it with what you set below?"}
              </p>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setPlanDecision("keep")}
                  disabled={place.isPending}
                  className="rounded-md border border-slate-300 bg-white px-3 py-1 text-sm hover:bg-slate-100 disabled:opacity-50"
                >
                  Keep
                </button>
                <button
                  type="button"
                  onClick={() => {
                    // Pre-filled from the existing plan, not left blank --
                    // the user is editing what is already there, not
                    // starting over, so a field they leave untouched keeps
                    // its current value rather than silently clearing it.
                    setStopLoss(planData?.stop_loss ?? "");
                    setTarget(planData?.target ?? "");
                    setExitDate(planData?.exit_date ?? "");
                    setPlanDecision("replace");
                  }}
                  disabled={place.isPending}
                  className="rounded-md border border-slate-300 bg-white px-3 py-1 text-sm hover:bg-slate-100 disabled:opacity-50"
                >
                  Replace
                </button>
              </div>
            </div>
          ) : planDecision === "keep" ? (
            // Deliberately not the input branch: those fields would look
            // editable while having no effect, since "keep" already means
            // no PUT fires regardless of what ends up typed into them. That
            // gap between what the form shows and what it will do is
            // exactly the kind of silent-looking surprise this prompt
            // exists to prevent.
            <p className="text-sm text-slate-600">Keeping the existing exit plan.</p>
          ) : showPlanInputs ? (
            <>
              <div>
                <label htmlFor="exit-stop-loss" className="block text-sm font-medium text-slate-700">
                  Stop-loss
                </label>
                <input
                  id="exit-stop-loss"
                  type="text"
                  inputMode="decimal"
                  value={stopLoss}
                  onChange={(e) => setStopLoss(e.target.value)}
                  disabled={place.isPending}
                  className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
                />
              </div>
              <div>
                <label htmlFor="exit-target" className="block text-sm font-medium text-slate-700">
                  Target
                </label>
                <input
                  id="exit-target"
                  type="text"
                  inputMode="decimal"
                  value={target}
                  onChange={(e) => setTarget(e.target.value)}
                  disabled={place.isPending}
                  className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
                />
              </div>
              <div>
                <label htmlFor="exit-date" className="block text-sm font-medium text-slate-700">
                  Exit date
                </label>
                <input
                  id="exit-date"
                  type="date"
                  value={exitDate}
                  onChange={(e) => setExitDate(e.target.value)}
                  disabled={place.isPending}
                  className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm disabled:opacity-50"
                />
              </div>
              {/* The server validates and aligns these (tick size, stop <
                  target, no past exit date) -- its message is shown as-is,
                  never a client-side re-derivation of the same rules. */}
              {setPlan.isError && (
                <p role="alert" className="text-sm text-rose-600">
                  {setPlan.error.message}
                </p>
              )}
            </>
          ) : null}
        </div>
      )}

      {/* `aria-live="polite"` so a screen-reader user is told when these
          figures move under them -- the sighted path is covered by the
          "Calculating…" state replacing the panel outright, which is itself
          an update this announces. */}
      <div aria-live="polite" className="space-y-2 rounded-md bg-slate-50 p-3">
        {body === null ? (
          <p className="text-sm text-slate-500">Enter an order to see a quote.</p>
        ) : calculating ? (
          <p className="text-sm text-slate-500">Calculating…</p>
        ) : preview.isError ? (
          rejected ? (
            // The preview's verdict on this specific order -- the slot a
            // total would otherwise occupy.
            <p role="alert" className="text-sm text-rose-600">
              {preview.error.message}
            </p>
          ) : (
            // The system failing to answer at all is a different kind of
            // problem from a bad order, and must not read as one: amber, not
            // the rejection's red, and worded as the engine being unavailable
            // rather than a verdict.
            <p role="alert" className="text-sm text-amber-700">
              Could not price this order right now: {preview.error.message}
            </p>
          )
        ) : preview.data ? (
          <>
            <div className="flex items-center justify-between text-sm">
              <span>Estimated price</span>
              <span className="font-semibold">
                {formatMoney(preview.data.estimated_price)}
                {preview.data.data_quality !== "live" && (
                  <span
                    role="status"
                    className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-xs font-normal text-amber-800"
                  >
                    {priceQualityLabel(preview.data.data_quality)}
                  </span>
                )}
              </span>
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
                {Object.entries(preview.data.charges)
                  // `total` is a real key in this payload (ChargeBreakdown.to_json()
                  // carries it, kept deliberately per routes.py so the ticket and the
                  // blotter stay comparable key for key) -- it duplicates `charges_total`
                  // shown above, so listing it here would show the server's own total
                  // as a ninth component instead of the eight that actually sum to it.
                  .filter(([key]) => key !== "total")
                  .map(([key, value]) => (
                    <Fragment key={key}>
                      <dt className="text-slate-500">{chargeLabel(key)}</dt>
                      <dd className="text-right">{formatMoney(value)}</dd>
                    </Fragment>
                  ))}
              </dl>
            )}

            {/* Side-dependent, sourced from whichever field is actually true
                for that side -- never computed here. A buy reserves cash
                up front (`cash_required`, with its slippage buffer); a sell
                raises or costs cash depending on whether the flat DP charge
                exceeds the proceeds, which `net_cash_effect` already signs.
                Labelled by that sign, not by the side, so a loss-making sale
                reads as a debit instead of announcing a "credit" of a
                negative number. The label carries the direction, so the
                figure must carry only the magnitude -- rendering the signed
                string too would print "Estimated debit -₹14.39", a debit of
                minus ₹14.39, which is a credit and contradicts its own
                label. Stripping a leading "-" off a string the server sent is
                not money arithmetic (no Number, no operator), so this stays
                inside the no-client-arithmetic rule. */}
            {side === "sell" ? (
              <div className="flex items-center justify-between border-t border-slate-200 pt-2 text-sm">
                <span>
                  {preview.data.net_cash_effect.startsWith("-") ? "Estimated debit" : "Estimated credit"}
                </span>
                <span className="font-semibold">
                  {formatMoney(
                    preview.data.net_cash_effect.startsWith("-")
                      ? preview.data.net_cash_effect.slice(1)
                      : preview.data.net_cash_effect,
                  )}
                </span>
              </div>
            ) : (
              <div className="flex items-center justify-between border-t border-slate-200 pt-2 text-sm">
                <span>Total required</span>
                <span className="font-semibold">{formatMoney(preview.data.cash_required)}</span>
              </div>
            )}
            <div className="flex items-center justify-between text-sm text-slate-500">
              <span>Available cash</span>
              <span>{formatMoney(preview.data.available_cash)}</span>
            </div>

            {/* Only the filling case stays here as an ordinary line -- there
                is nothing to warn about. The non-filling case is promoted
                below, outside this panel, right above the button the user
                actually touches. */}
            {preview.data.fills_now && (
              <p className="text-sm text-slate-700">This order will fill now.</p>
            )}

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

      {/* Promoted out of the panel and given its own border, tint and
          role="status": said before the user places, not after, and said
          where it cannot be mistaken for an ordinary line among the money
          rows. What a user needs told here is *when* this order will fill,
          since it will not be now -- and unlike the page-level notice
          (`PENDING_ORDER_NOTICE`) this knows which order it is talking
          about, so it names the one path that applies instead of listing
          all of them. Until M2b built the fills this denied them outright,
          telling the user to cancel and re-place by hand; an order they had
          forgotten about would now fill at the next open, which is the
          opposite instruction. */}
      {!calculating && preview.data && !preview.data.fills_now && (
        <p role="status" className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
          {preview.data.market_open ? null : "The market is closed. "}
          This order will be accepted and left pending.{" "}
          {type === "limit"
            ? "It fills as soon as a tick reaches your limit price, or at the next session's open if the session opens past it."
            : "It fills at the next session's open, at the opening price plus or minus slippage."}
        </p>
      )}

      <button
        type="submit"
        disabled={placeDisabled}
        className={`w-full rounded-md px-3 py-2 text-sm font-semibold disabled:opacity-50 ${placeColor}`}
      >
        {placeLabel}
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
