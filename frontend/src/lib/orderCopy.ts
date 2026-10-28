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
