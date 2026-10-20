import { apiFetch } from "./client";
import type {
  ExitPlanIn,
  ExitPlanOut,
  Fill,
  Holding,
  Order,
  OrderIn,
  OrderPreview,
  OrderStatus,
  PlacedOrder,
  Portfolio,
  PortfolioSnapshots,
  TriggerReason,
  WatchlistItem,
} from "./types";

export const tradingApi = {
  portfolios: () => apiFetch<Portfolio[]>("/portfolios"),
  portfolio: (id: number) => apiFetch<Portfolio>(`/portfolios/${id}`),
  createPortfolio: (name: string) =>
    apiFetch<Portfolio>("/portfolios", { method: "POST", body: { name } }),
  resetPortfolio: (id: number) =>
    apiFetch<Portfolio>(`/portfolios/${id}/reset`, { method: "POST" }),
  holdings: (id: number) => apiFetch<Holding[]>(`/portfolios/${id}/holdings`),
  // `from`/`to` are left to the server's own defaults (today, and a year
  // before it) -- the same convention `candles` uses.
  snapshots: (id: number) => apiFetch<PortfolioSnapshots>(`/portfolios/${id}/snapshots`),
  // Both filters are independent query params -- passing both narrows to
  // their intersection, since the route ANDs them together server-side.
  orders: (id: number, status?: OrderStatus, triggerReason?: TriggerReason) => {
    const params = [
      status ? `status=${status}` : null,
      triggerReason ? `trigger_reason=${triggerReason}` : null,
    ].filter((p): p is string => p !== null);
    return apiFetch<Order[]>(`/portfolios/${id}/orders${params.length ? `?${params.join("&")}` : ""}`);
  },
  fills: (id: number) => apiFetch<Fill[]>(`/portfolios/${id}/fills`),
  placeOrder: (body: OrderIn) => apiFetch<PlacedOrder>("/orders", { method: "POST", body }),
  previewOrder: (body: OrderIn) =>
    apiFetch<OrderPreview>("/orders/preview", { method: "POST", body }),
  cancelOrder: (orderId: number) =>
    apiFetch<Order>(`/orders/${orderId}/cancel`, { method: "POST" }),
  // Keyed by instrument id, not order id: an exit plan belongs to the
  // holding, not to any one order that built or trimmed it.
  exitPlan: (portfolioId: number, instrumentId: number) =>
    apiFetch<ExitPlanOut>(`/portfolios/${portfolioId}/holdings/${instrumentId}/exit-plan`),
  setExitPlan: (portfolioId: number, instrumentId: number, body: ExitPlanIn) =>
    apiFetch<ExitPlanOut>(`/portfolios/${portfolioId}/holdings/${instrumentId}/exit-plan`, {
      method: "PUT",
      body,
    }),
  clearExitPlan: (portfolioId: number, instrumentId: number) =>
    apiFetch<void>(`/portfolios/${portfolioId}/holdings/${instrumentId}/exit-plan`, {
      method: "DELETE",
    }),
  watchlist: () => apiFetch<WatchlistItem[]>("/watchlist"),
  watch: (instrumentId: number) =>
    apiFetch<WatchlistItem>("/watchlist", { method: "POST", body: { instrument_id: instrumentId } }),
  unwatch: (instrumentId: number) =>
    apiFetch<void>(`/watchlist/${instrumentId}`, { method: "DELETE" }),
};
