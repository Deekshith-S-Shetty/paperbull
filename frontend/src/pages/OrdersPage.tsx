import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { tradingApi } from "../api/trading";
import type { OrderStatus, TriggerReason } from "../api/types";
import { OrdersTable } from "../components/OrdersTable";
import { NO_PORTFOLIO, usePortfolio } from "../portfolio/PortfolioContext";
import { PENDING_ORDER_NOTICE } from "../lib/orderCopy";
import { useLiveOrders } from "../lib/useLiveOrders";

// Labels match the backend's own status values, which are also the words a
// trader expects to read. "Cancelled" sits next to a per-row "Cancel" action,
// so a test querying loosely for /cancel/i matches both -- that is the test's
// problem to state precisely, not a reason to call the status something a
// brokerage never would.
const TABS: { label: string; value: OrderStatus | undefined }[] = [
  { label: "All", value: undefined },
  { label: "Pending", value: "pending" },
  { label: "Filled", value: "filled" },
  { label: "Cancelled", value: "cancelled" },
  { label: "Rejected", value: "rejected" },
  { label: "Expired", value: "expired" },
];

// Labelled "All reasons" rather than bare "All" so it reads unambiguously
// next to the status tabs' own "All" -- the two rows sit one above the
// other, not side by side, but the words alone should not collide either.
// Values match `TriggerReason` (backend `trading/enums.py`) exactly. A
// hand-placed order carries none of these, so this filter only ever narrows
// to orders the engine itself placed -- it cannot select "manual" orders.
const TRIGGER_TABS: { label: string; value: TriggerReason | undefined }[] = [
  { label: "All reasons", value: undefined },
  { label: "Stop-loss", value: "stop_loss" },
  { label: "Target", value: "target" },
  { label: "Exit date", value: "exit_date" },
];

export function OrdersPage() {
  const { selectedId, isPending: portfoliosPending, isError: portfoliosError } = usePortfolio();
  const [status, setStatus] = useState<OrderStatus | undefined>(undefined);
  const [triggerReason, setTriggerReason] = useState<TriggerReason | undefined>(undefined);
  const queryClient = useQueryClient();

  // Keeps this screen live: an order_update, fill or trigger_fired frame for
  // the selected portfolio invalidates the queries below so the refetch
  // picks up the change, without reloading or merging the frame's own
  // payload into the cache.
  useLiveOrders(selectedId);

  const orders = useQuery({
    queryKey: ["orders", selectedId, status ?? "all", triggerReason ?? "all"],
    // `enabled` keeps this from running while selectedId is null, but that
    // gate is invisible to the type checker -- narrow for real rather than
    // asserting it away, so a future bug here fails loudly instead of
    // silently calling the API with a bad id.
    queryFn: () => {
      if (selectedId === null) throw new Error("orders query ran without a selected portfolio");
      return tradingApi.orders(selectedId, status, triggerReason);
    },
    enabled: selectedId !== null,
  });

  const cancel = useMutation({
    mutationFn: (orderId: number) => tradingApi.cancelOrder(orderId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["orders"] });
      // A cancel releases reserved cash, so the portfolio's balance changed too.
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
    },
  });

  // `isPending` covers the portfolio list not having settled yet -- the very
  // first load, or paused offline -- for every user, not just one with no
  // portfolio. Reading selectedId === null on its own would flash "create a
  // portfolio" at everyone for a moment, portfolio or not. Same gate as
  // DashboardPage, PortfolioPage and OrderTicket.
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

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Orders</h1>
      <p className="text-sm text-slate-600">
        {PENDING_ORDER_NOTICE}
      </p>
      <div className="flex flex-wrap gap-1">
        {TABS.map((tab) => (
          <button
            key={tab.label}
            onClick={() => setStatus(tab.value)}
            aria-pressed={status === tab.value}
            className={`rounded-md px-3 py-1 text-sm ${
              status === tab.value ? "bg-emerald-50 font-semibold text-emerald-700" : "text-slate-600 hover:bg-slate-100"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>
      {/* A second, independent row -- each wraps on its own at phone width
          rather than the two filters fighting over one row's space. */}
      <div className="flex flex-wrap gap-1">
        {TRIGGER_TABS.map((tab) => (
          <button
            key={tab.label}
            onClick={() => setTriggerReason(tab.value)}
            aria-pressed={triggerReason === tab.value}
            className={`rounded-md px-3 py-1 text-sm ${
              triggerReason === tab.value ? "bg-emerald-50 font-semibold text-emerald-700" : "text-slate-600 hover:bg-slate-100"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>
      {cancel.isError && (
        <p role="alert" className="text-rose-600">
          {cancel.error.message}
        </p>
      )}
      {orders.isError ? (
        <p role="alert" className="text-rose-600">
          {orders.error.message}
        </p>
      ) : orders.data ? (
        <OrdersTable
          orders={orders.data}
          onCancel={(id) => cancel.mutate(id)}
          cancellingId={cancel.isPending ? cancel.variables ?? null : null}
        />
      ) : (
        // Said, not left blank: the other screens all say "Loading…" here, and
        // an empty space under the tabs reads as "no orders" rather than as a
        // request that has not answered yet.
        <p className="text-slate-500">Loading…</p>
      )}
    </section>
  );
}
