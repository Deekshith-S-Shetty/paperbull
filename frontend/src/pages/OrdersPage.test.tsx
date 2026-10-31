import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Order } from "../api/types";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";
import { OrdersPage } from "./OrdersPage";

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "987340.86",
  created_at: "2026-09-30T10:00:00Z",
};

const order = {
  id: 11,
  instrument_id: 7,
  symbol: "RELIANCE",
  side: "buy",
  type: "limit",
  qty: "10.00000000",
  limit_price: "1200.0000",
  validity: "DAY",
  status: "pending",
  reserved_amount: "12074.25",
  rejection_reason: null,
  cancel_reason: null,
  placed_at: "2026-09-28T05:00:00Z",
  expires_at: "2026-09-28T10:00:00Z",
};

// OrdersPage now calls useLiveOrders, which opens a WebSocket once a
// portfolio is selected -- see DashboardPage.test.tsx's own comment on why
// src/test/setup.ts's default throwing WebSocket makes this mandatory here,
// not merely tidy.
beforeEach(() => {
  mockWebSocket();
});

afterEach(() => vi.unstubAllGlobals());

describe("OrdersPage", () => {
  it("lists the selected portfolio's orders", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("says plainly when a pending order will fill, and no longer that nothing fills one", async () => {
    // This page used to say "nothing fills a pending order", which was true
    // when it was written and false the moment the fills existed. The
    // assertion is on what is now true -- and on the absence of the old
    // claim, because a screen that contradicts the engine in the engine's
    // own voice is worse than one that says nothing.
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() =>
      expect(screen.getByText(/fills at the next session's open/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/as soon as a tick reaches its price/i)).toBeInTheDocument();
    expect(screen.queryByText(/nothing fills a pending order/i)).not.toBeInTheDocument();
  });

  it("filters by status when a tab is chosen", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
      "GET /api/v1/portfolios/7/orders?status=filled": () => ({ status: 200, body: [] }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /filled/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/portfolios/7/orders?status=filled",
        expect.anything(),
      ),
    );
  });

  it("filters by trigger reason when a tab is chosen", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
      "GET /api/v1/portfolios/7/orders?trigger_reason=stop_loss": () => ({
        status: 200,
        body: [],
      }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /stop-loss/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/portfolios/7/orders?trigger_reason=stop_loss",
        expect.anything(),
      ),
    );
  });

  it("composes the status and trigger reason filters rather than replacing one with the other", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
      "GET /api/v1/portfolios/7/orders?status=filled": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/7/orders?status=filled&trigger_reason=stop_loss": () => ({
        status: 200,
        body: [],
      }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /filled/i }));
    await userEvent.click(screen.getByRole("button", { name: /stop-loss/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/portfolios/7/orders?status=filled&trigger_reason=stop_loss",
        expect.anything(),
      ),
    );
  });

  it("cancels a pending order and refetches", async () => {
    // Annotated explicitly: inferred from the literal alone, `reserved_amount`
    // would widen to non-nullable `string`, and the reassignment below (which
    // sets it to null on cancel, matching the real API) would fail to typecheck.
    let orders: Order[] = [order];
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: orders }),
      "POST /api/v1/orders/11/cancel": () => {
        orders = [{ ...order, status: "cancelled", reserved_amount: null }];
        return { status: 200, body: orders[0] };
      },
    });
    renderWithPortfolio(<OrdersPage />);
    const portfolioFetches = () =>
      fetchMock.mock.calls.filter(([url]) => url === "/api/v1/portfolios").length;
    await screen.findByRole("link", { name: "RELIANCE" });
    const fetchesBeforeCancel = portfolioFetches();
    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.getByRole("row", { name: /RELIANCE/ })).toHaveTextContent(/cancelled/i));
    // A cancel releases the order's reserved cash, so the portfolio's own
    // balance changed too -- this should have been refetched, not just the
    // orders list, or the screen shows a stale balance next to a fresh list.
    await waitFor(() => expect(portfolioFetches()).toBeGreaterThan(fetchesBeforeCancel));
  });

  it("surfaces a failed cancel instead of silently doing nothing", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
      "POST /api/v1/orders/11/cancel": () => ({
        status: 409,
        body: { error: { code: "order_not_cancellable", message: "This order is filled" } },
      }),
    });
    renderWithPortfolio(<OrdersPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/filled/i));
  });

  it("asks the user to make a portfolio when they have none", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [] }) });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByText(/create a portfolio/i)).toBeInTheDocument());
  });

  it("says the portfolio list failed instead of inviting the user to create another one", async () => {
    // A failed list is not an empty one: without this guard the screen falls
    // through to "Create a portfolio…" and offers a user who already has
    // portfolios a button that makes a real duplicate.
    mockFetch({
      "GET /api/v1/portfolios": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Portfolios are unavailable" } },
      }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/could not load your portfolios/i),
    );
    expect(screen.queryByText(/create a portfolio/i)).not.toBeInTheDocument();
  });

  it("says it is loading rather than rendering nothing while the orders are in flight", async () => {
    // The portfolio list resolves; only the orders request hangs. mockFetch's
    // handlers are synchronous, so "never settles" has to be stubbed directly.
    // Blank space under the tabs reads as "no orders", which is a different
    // claim from "has not answered yet".
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL): Promise<Response> => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === "/api/v1/portfolios") {
          return Promise.resolve(
            new Response(JSON.stringify([portfolio]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        return new Promise<Response>(() => {});
      }),
    );
    renderWithPortfolio(<OrdersPage />);
    // The heading only renders past the portfolio-list gates, so reaching it
    // proves the "Loading…" below belongs to the orders query, not to the list.
    await waitFor(() => expect(screen.getByRole("heading", { name: "Orders" })).toBeInTheDocument());
    expect(screen.getByText("Loading…")).toBeInTheDocument();
  });
});
