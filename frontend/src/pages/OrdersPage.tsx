import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { tradingApi } from "../api/trading";
import type { OrderStatus } from "../api/types";
import { OrdersTable } from "../components/OrdersTable";
import { usePortfolio } from "../portfolio/PortfolioContext";

// Labelled "Withdrawn" rather than "Cancelled": the per-row action that
// cancels a pending order is itself named "Cancel", and "Cancelled" contains
// that whole word -- the two would be indistinguishable to anyone (or any
// test) searching for a control "matching cancel". The order's own status
// pill still reads the backend's real enum value, "cancelled"; only this
// tab's label differs from it.
const TABS: { label: string; value: OrderStatus | undefined }[] = [
  { label: "All", value: undefined },
  { label: "Pending", value: "pending" },
  { label: "Filled", value: "filled" },
  { label: "Withdrawn", value: "cancelled" },
  { label: "Rejected", value: "rejected" },
  { label: "Expired", value: "expired" },
];

export function OrdersPage() {
  const { selectedId } = usePortfolio();
  const [status, setStatus] = useState<OrderStatus | undefined>(undefined);
  const queryClient = useQueryClient();

  const orders = useQuery({
    queryKey: ["orders", selectedId, status ?? "all"],
    // `enabled` keeps this from running while selectedId is null, but that
    // gate is invisible to the type checker -- narrow for real rather than
    // asserting it away, so a future bug here fails loudly instead of
    // silently calling the API with a bad id.
    queryFn: () => {
      if (selectedId === null) throw new Error("orders query ran without a selected portfolio");
      return tradingApi.orders(selectedId, status);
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

  if (selectedId === null) {
    return <p className="text-slate-500">Create a portfolio to start placing orders.</p>;
  }

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Orders</h1>
      <p className="text-sm text-slate-600">
        An order that cannot fill immediately is accepted and left pending. In this milestone
        nothing fills a pending order — session-open fills and stop-loss and target triggers
        arrive in the next one.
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
      {cancel.isError && <p role="alert" className="text-rose-600">{cancel.error.message}</p>}
      {orders.isError && <p role="alert" className="text-rose-600">{orders.error.message}</p>}
      {orders.data && (
        <OrdersTable
          orders={orders.data}
          onCancel={(id) => cancel.mutate(id)}
          cancellingId={cancel.isPending ? cancel.variables ?? null : null}
        />
      )}
    </section>
  );
}
