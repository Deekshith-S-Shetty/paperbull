import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { useLiveOrders } from "./useLiveOrders";

afterEach(() => vi.unstubAllGlobals());

function wrapperFor(queryClient: QueryClient) {
  return ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
}

function renderLiveOrders(portfolioId: number | null) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  const { result } = renderHook(() => useLiveOrders(portfolioId), {
    wrapper: wrapperFor(queryClient),
  });
  return { result, invalidate };
}

const orderUpdate = (portfolioId: number) => ({
  type: "order_update",
  user_id: "11111111-1111-1111-1111-111111111111",
  order: { id: 1, portfolio_id: portfolioId, instrument_id: 7, status: "cancelled" },
});

const fill = (portfolioId: number) => ({
  type: "fill",
  user_id: "11111111-1111-1111-1111-111111111111",
  order: { id: 1, portfolio_id: portfolioId, instrument_id: 7, status: "filled" },
  fill: { order_id: 1, qty: "1.00000000", price: "100.0000" },
});

const triggerFired = (portfolioId: number) => ({
  type: "trigger_fired",
  user_id: "11111111-1111-1111-1111-111111111111",
  order: { id: 2, portfolio_id: portfolioId, instrument_id: 9, status: "filled" },
  fill: { order_id: 2, qty: "5.00000000", price: "200.0000" },
});

describe("useLiveOrders", () => {
  it("invalidates the orders query on an order_update for the viewed portfolio", () => {
    mockWebSocket();
    const { invalidate } = renderLiveOrders(7);
    const socket = FakeSocket.instances[0];
    socket.open();
    socket.emit(orderUpdate(7));

    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["orders", 7] });
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["fills", 7] });
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["holdings", 7] });
  });

  it("invalidates orders, fills and holdings on a fill for the viewed portfolio", () => {
    mockWebSocket();
    const { invalidate } = renderLiveOrders(7);
    const socket = FakeSocket.instances[0];
    socket.open();
    socket.emit(fill(7));

    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["orders", 7] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["fills", 7] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["holdings", 7] });
  });

  it("also invalidates the exit plan on a plain fill, because a full manual exit spends it too", () => {
    // fills.py deletes the plan whenever a holding reaches zero,
    // *whatever* caused the sell -- so a manual full exit arrives as a
    // plain `fill` and still spends the plan. Keying the plan
    // invalidation on `trigger_fired` alone left `OrderTicket`'s cached
    // plan outliving the plan itself, so the ticket would offer to keep
    // or replace something the server had already deleted. Found by the
    // review of this task, by following its own reasoning one step
    // further than it did.
    mockWebSocket();
    const { invalidate } = renderLiveOrders(7);
    const socket = FakeSocket.instances[0];
    socket.open();
    const frame = fill(7);
    socket.emit(frame);

    // Read from the frame rather than written as a literal: the `fill`
    // fixture's instrument is 7 and so is the portfolio, so a hardcoded
    // `["exit-plan", 7, 7]` reads as a typo and invites someone to
    // "correct" one of them.
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["exit-plan", 7, frame.order.instrument_id],
    });
  });

  it("also invalidates the fired holding's exit plan on trigger_fired, since fire_trigger always sells to zero and spends the plan", () => {
    mockWebSocket();
    const { invalidate } = renderLiveOrders(7);
    const socket = FakeSocket.instances[0];
    socket.open();
    socket.emit(triggerFired(7));

    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["orders", 7] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["fills", 7] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["holdings", 7] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["exit-plan", 7, 9] });
  });

  it("invalidates nothing for an event belonging to a portfolio the user is not currently viewing", () => {
    mockWebSocket();
    const { invalidate } = renderLiveOrders(7);
    const socket = FakeSocket.instances[0];
    socket.open();
    // Same user, a different one of their own portfolios (server-side
    // filtering already narrows the channel to this user -- this is the one
    // check the server does not make).
    socket.emit(fill(99));

    expect(invalidate).not.toHaveBeenCalled();
  });

  it("does not open a socket without a selected portfolio", () => {
    mockWebSocket();
    renderLiveOrders(null);
    expect(FakeSocket.instances).toHaveLength(0);
  });

  it("ignores a malformed frame instead of throwing", () => {
    mockWebSocket();
    const { invalidate } = renderLiveOrders(7);
    const socket = FakeSocket.instances[0];
    socket.open();
    expect(() => socket.onmessage?.({ data: "not json" })).not.toThrow();
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("closes the socket on unmount", () => {
    mockWebSocket();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { unmount } = renderHook(() => useLiveOrders(7), { wrapper: wrapperFor(queryClient) });
    const socket = FakeSocket.instances[0];
    socket.open();
    unmount();
    expect(socket.readyState).toBe(3);
  });
});
