// What happens to an order that does not fill on placement, said once.
//
// Five surfaces used to carry their own copy of this sentence -- the order
// ticket, the orders page, the dashboard, the orders table's comment and the
// `POST /orders` docstring -- and all five went stale together the moment
// M2b built the thing they denied ("nothing fills a pending order"). The
// screens that make the identical statement now share this constant, so the
// next change to what the engine does has one fewer place to miss. The
// ticket's own notice stays separate on purpose: it is addressed to one
// order whose type and market-open state it already knows, so it can say
// something more specific than a page-level paragraph can.
//
// Every clause is something the engine now actually does:
//   - a queued market order fills at the next session's open
//     (`fill_at_session_open`, the `session-open-fills` beat at 09:17 IST)
//   - a pending limit order fills when a tick reaches its price
//     (`fill_crossing_limits`, on the tick path)
//   - stop-loss and target triggers are evaluated on every tick and against
//     the opening price (`evaluate_triggers_for`, `evaluate_open`)
// It deliberately claims nothing about the equity curve, portfolio snapshots
// or the Nifty benchmark: those are drawn directly on the Dashboard and
// Portfolio screens (EquityCurve, Task 11), not described in copy here.
export const PENDING_ORDER_NOTICE =
  "An order that cannot fill immediately is accepted and left pending. A pending market " +
  "order fills at the next session's open, and a pending limit order fills as soon as a " +
  "tick reaches its price. Stop-loss and target triggers are evaluated on every tick.";

const CORPORATE_ACTION = "corporate_action";

/**
 * A sentence explaining a cancellation the trader did not make.
 *
 * `Order.cancel_reason` is set **only** by the engine, never by a trader's own
 * `POST /orders/{id}/cancel` -- which stays `null`, as does
 * `reset_portfolio`'s bulk cancel. So a non-null value always means "something
 * other than you did this", and that is the one thing every message here has
 * to convey, whether or not this map recognises the specific reason.
 *
 * **The scope of the corporate-action message is load-bearing and narrower
 * than it looks.** The applier cancels only pending *limit* orders on the
 * affected instrument placed **at or before** the application's own recorded
 * time -- it fences on `placed_at <= applied_at`, because §3.4's reason for
 * cancelling is that the order's price was chosen against a share count that
 * no longer exists. An order placed *after* the split survives. So "this
 * order" is accurate while "all your pending orders" or "every order on this
 * stock" would be false, which is why the test asserts the **absence** of
 * `every` / `all your` and not only the presence of the sentence.
 *
 * An unrecognised reason is **named, not dropped and not printed raw**.
 * `cancel_reason` is an enum with exactly one member today, so a value this
 * map does not know means a later milestone added one without coming back
 * here. Printing the raw token would put `some_new_reason` in front of a
 * user; printing nothing would silently undo the point of storing it at all,
 * which is the trap M2d's `trigger_reason` fell into -- stored, filterable,
 * never displayed.
 */
export function cancelReasonLabel(reason: string): string {
  if (reason === CORPORATE_ACTION) {
    return "This order was cancelled because of a corporate action.";
  }
  const named = reason
    .split("_")
    .filter((word) => word.length > 0)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
  return `This order was cancelled automatically (${named}).`;
}
