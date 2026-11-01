import { Link } from "react-router";
import type { Order, OrderStatus } from "../api/types";
import { DASH, formatMoney, formatPrice, formatQty } from "../lib/money";
import { cancelReasonLabel } from "../lib/orderCopy";

// A pending order is *waiting*, not in flight: it fills at the next session's
// open, or when a tick reaches its limit, so it reads neutral rather than
// hopeful. Rejected and expired are terminal and muted; only filled is a
// success colour.
const PILL: Record<OrderStatus, string> = {
  pending: "bg-slate-100 text-slate-700",
  filled: "bg-emerald-100 text-emerald-800",
  cancelled: "bg-slate-100 text-slate-500",
  rejected: "bg-rose-100 text-rose-800",
  expired: "bg-slate-100 text-slate-500",
};
// `order.status` is cast from a plain string below, so a status the backend
// emits before this map has caught up would otherwise look up as undefined
// and leave a stray "undefined" token in the pill's className. Falling back
// to the same neutral slate used for pending/cancelled/expired keeps that
// cosmetic -- the raw status text next to it still renders correctly either way.
const UNKNOWN_PILL = "bg-slate-100 text-slate-500";

export function OrdersTable({
  orders,
  onCancel,
  cancellingId,
  limit,
}: {
  orders: Order[];
  onCancel?: (id: number) => void;
  cancellingId?: number | null;
  limit?: number;
}) {
  if (orders.length === 0) return <p className="text-slate-500">No orders yet.</p>;
  const rows = limit === undefined ? orders : orders.slice(0, limit);

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-slate-500">
          <tr>
            <th scope="col" className="py-2">Stock</th>
            <th scope="col" className="py-2">Side</th>
            <th scope="col" className="py-2">Type</th>
            <th scope="col" className="py-2 text-right">Qty</th>
            <th scope="col" className="py-2 text-right">Limit</th>
            <th scope="col" className="py-2">Status</th>
            <th scope="col" className="py-2 text-right">Reserved</th>
            <th scope="col" className="py-2" />
          </tr>
        </thead>
        <tbody>
          {rows.map((order) => {
            const status = order.status as OrderStatus;
            return (
              <tr key={order.id} className="border-t border-slate-100">
                <th scope="row" className="py-2 text-left font-normal">
                  <Link to={`/stocks/${order.instrument_id}`} className="font-medium text-emerald-700">
                    {order.symbol}
                  </Link>
                </th>
                <td className="py-2 capitalize">{order.side}</td>
                <td className="py-2 capitalize">{order.type}</td>
                <td className="py-2 text-right">{formatQty(order.qty)}</td>
                <td className="py-2 text-right">
                  {order.limit_price === null ? DASH : formatPrice(order.limit_price)}
                </td>
                <td className="py-2">
                  <span className={`rounded px-1.5 py-0.5 text-xs capitalize ${PILL[status] ?? UNKNOWN_PILL}`}>
                    {status}
                  </span>
                  {order.rejection_reason !== null && (
                    <p className="mt-1 text-xs text-rose-700">{order.rejection_reason}</p>
                  )}
                  {/* Mirrors the block above structurally -- same place, same
                      size, under the status pill -- but slate rather than
                      rose, deliberately. A rejection is the engine refusing
                      the trader's instruction; a `cancel_reason` is the
                      engine reporting something that happened *to* a valid
                      order, which is informational and reads wrong in an
                      error colour. `cancelled`'s own pill is already muted
                      for the same reason. */}
                  {order.cancel_reason !== null && (
                    <p className="mt-1 text-xs text-slate-600">
                      {cancelReasonLabel(order.cancel_reason)}
                    </p>
                  )}
                </td>
                <td className="py-2 text-right">
                  {order.reserved_amount === null ? DASH : formatMoney(order.reserved_amount)}
                </td>
                <td className="py-2 text-right">
                  {status === "pending" && onCancel !== undefined && (
                    <button
                      onClick={() => onCancel(order.id)}
                      disabled={cancellingId === order.id}
                      className="rounded border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-100"
                    >
                      Cancel
                    </button>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
