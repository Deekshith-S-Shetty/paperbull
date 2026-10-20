import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { tradingApi } from "../api/trading";
import { PortfolioProvider } from "../portfolio/PortfolioContext";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { OrderTicket } from "./OrderTicket";

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "1000000.00",
  created_at: "2026-09-30T10:00:00Z",
};

// Mirrors the real payload exactly, `total` included: `ChargeBreakdown.to_json()`
// carries that key deliberately (routes.py) so the ticket and the blotter stay
// comparable key for key. A fixture that omitted it would let the breakdown
// renderer's own filtering regress unnoticed.
const preview = {
  reference_price: "1250.0000",
  estimated_price: "1250.6500",
  slippage_pct: "0.0510",
  charges: {
    stt: "125.07",
    exchange_txn: "3.71",
    ipft: "0.13",
    sebi: "0.13",
    stamp_duty: "18.76",
    gst: "0.71",
    dp: "0.00",
    brokerage: "0.00",
    total: "148.51",
  },
  charges_total: "148.51",
  cash_required: "125838.84",
  net_cash_effect: "-125213.51",
  available_cash: "1000000.00",
  holding_qty: "0.00000000",
  data_quality: "live",
  market_open: true,
  fills_now: true,
  warnings: [],
};

// No holding and no exit plan by default -- the common case for a symbol a
// test hasn't deliberately set up a position or a plan for. Both are real
// network calls the ticket now makes unconditionally (holdings while
// selling, the exit plan whenever the section is shown at all), so every
// test that doesn't override them needs a defined answer or `mockFetch`
// throws "Unmocked fetch" the moment either fires.
function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "POST /api/v1/orders/preview": () => ({ status: 200, body: preview }),
    "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [] }),
    "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({
      status: 404,
      body: { error: { code: "not_found", message: "No exit plan for this holding." } },
    }),
    ...overrides,
  });
}

const existingPlan = {
  stop_loss: "1100.00",
  target: "1500.00",
  exit_date: "2026-12-31",
  updated_at: "2026-10-01T00:00:00Z",
};

// A real position in this instrument. The exit-plan section's whole
// behaviour turns on whether one of these exists, so the tests that care
// seed it rather than relying on the empty default.
function held(qty: string) {
  return {
    instrument_id: 7,
    qty,
    avg_cost: "1200.00",
    opened_at: "2026-09-01T00:00:00Z",
    data_quality: "live",
    is_suspended: false,
    last_price: "1250.00",
    market_value: "12500.00",
    realised_pnl: "0.00",
    symbol: "RELIANCE",
    unrealised_pnl: "500.00",
  };
}

function putBodies(fetchMock: ReturnType<typeof mockFetch>) {
  return fetchMock.mock.calls
    .filter(([url, init]) => String(url).endsWith("/exit-plan") && init?.method === "PUT")
    .map(([, init]) => JSON.parse(String(init?.body)));
}

// Active observers for ["holdings", ...] / ["orders", ...], mounted alongside
// the ticket so `invalidateQueries` has something live to refetch -- in
// isolation nothing else in the tree holds those queries open, and
// `invalidateQueries` only refetches queries with a mounted observer.
function Probes() {
  useQuery({ queryKey: ["holdings", 7], queryFn: () => tradingApi.holdings(7) });
  useQuery({ queryKey: ["orders", 7], queryFn: () => tradingApi.orders(7) });
  return null;
}

afterEach(() => vi.unstubAllGlobals());

describe("OrderTicket", () => {
  it("previews the cost once a quantity is entered", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
    expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument();
  });

  it("shows the charge breakdown from the server, component by component, but never the server's own total as a ninth line", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹148.51")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /charges/i }));
    expect(screen.getByText("₹125.07")).toBeInTheDocument(); // STT
    expect(screen.getByText("₹18.76")).toBeInTheDocument(); // stamp duty
    // `total` is a real key in the payload (it duplicates `charges_total`,
    // shown just above), so the expanded breakdown must not list it as a
    // ninth component the eight real ones would then fail to sum to.
    expect(screen.queryByText("Total")).not.toBeInTheDocument();
  });

  it("says the order will fill now while the market is open", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText(/fill now/i)).toBeInTheDocument());
  });

  it("tells the user, in its own words and before they place, that a closed market means the order is left pending with no later fill", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: {
          ...preview,
          market_open: false,
          fills_now: false,
          // Realistic, not just convenient: the streamer stops polling the
          // moment the session ends, so a closed-market quote never comes
          // from a live tick. `market_open: false` paired with `"live"`
          // (the base fixture's value) is a combination the backend cannot
          // emit. Using the honest value below is what adds a second
          // role="status" node (the data-quality chip) alongside the one
          // this test means to find -- see the query scoping below.
          data_quality: "delayed",
          warnings: ["The market is closed -- this order will stay pending until the next session opens."],
        },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    // Scoped by the ticket's own unique wording, not by role: with
    // `data_quality: "delayed"` there are now two role="status" nodes (the
    // data-quality chip and this promoted sentence), so a bare
    // `findByRole("status")` would find both. The warnings list also
    // mentions the market being closed, but only this sentence says when
    // this particular order fills -- which is the thing the user needs
    // before they place it, and which this used to deny outright by telling
    // them to cancel and re-place by hand.
    const status = await screen.findByText(/accepted and left pending/i);
    expect(status).toHaveAttribute("role", "status");
    expect(status).toHaveTextContent(/market is closed/i);
    expect(status).toHaveTextContent(/fills at the next session's open/i);
    expect(screen.queryByText(/nothing.*fills a pending order/i)).not.toBeInTheDocument();
  });

  it("shows the rejection message in place of a total", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 422,
        body: {
          error: {
            code: "order_rejected",
            message: "Not enough cash for this order: ₹1,25,838.84 needed, ₹100.00 available (short by ₹1,25,738.84).",
          },
        },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/not enough cash/i));
    // The rejection is shown instead of a total, not alongside one.
    expect(screen.queryByText(/total required/i)).not.toBeInTheDocument();
    // "Not enough cash..." alone does not distinguish the rejection (rose)
    // branch from the system-error (amber) branch, since the amber branch's
    // "Could not price this order right now: <message>" wording still
    // substring-matches /not enough cash/i. The rose styling is the hook
    // only the rejection branch applies -- asserting it is what makes this
    // test actually exercise `rejected`, not just `preview.isError`.
    expect(screen.getByRole("alert")).toHaveClass("text-rose-600");
    expect(screen.getByRole("alert")).not.toHaveTextContent(/could not price this order/i);
  });

  it("places exactly what was previewed", async () => {
    const fetchMock = routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 11, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => url === "/api/v1/orders");
      if (call === undefined) throw new Error("expected a POST /api/v1/orders call");
      expect(JSON.parse(String((call[1] as RequestInit).body))).toEqual({
        portfolio_id: 7,
        instrument_id: 7,
        side: "buy",
        type: "market",
        qty: "100",
        limit_price: null,
        validity: "DAY",
      });
    });
  });

  it("confirms a fill with the exact price it got", async () => {
    routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 11, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));
    expect(screen.getByRole("status")).toHaveTextContent("₹1,250.65");
  });

  it("requires a limit price for a limit order", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.selectOptions(screen.getByLabelText(/order type/i), "limit");
    expect(screen.getByLabelText(/limit price/i)).toBeRequired();
  });

  it("places a limit order with the exact limit price it was given", async () => {
    const fetchMock = routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 13, status: "pending" }, fill: null, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.selectOptions(screen.getByLabelText(/order type/i), "limit");
    await userEvent.type(screen.getByLabelText(/quantity/i), "10");
    await userEvent.type(screen.getByLabelText(/limit price/i), "1200.00");
    await waitFor(() => expect(screen.getByRole("button", { name: /place order/i })).not.toBeDisabled());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => url === "/api/v1/orders");
      if (call === undefined) throw new Error("expected a POST /api/v1/orders call");
      const body = JSON.parse(String((call[1] as RequestInit).body)) as { type: string; limit_price: string };
      expect(body.type).toBe("limit");
      expect(body.limit_price).toBe("1200.00");
    });
  });

  it("sets a tenth of available cash with the helper", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "1");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /10\s*%/i }));
    // floor(0.10 × 1,000,000 / 1250.65) = 79
    expect(screen.getByLabelText(/quantity/i)).toHaveValue("79");
  });

  it("tells the user to create a portfolio when they have none", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [] }) });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await waitFor(() => expect(screen.getByText(/create a portfolio/i)).toBeInTheDocument());
  });

  it("reports an error, not an invitation to create a portfolio, when the portfolio list fails to load", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Portfolios are temporarily unavailable" } },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(screen.queryByText(/create a portfolio/i)).not.toBeInTheDocument();
  });

  it("blanks the quote and disables placing while a newer edit is still debouncing, not the previous quote", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    const qtyInput = screen.getByLabelText(/quantity/i);
    await userEvent.type(qtyInput, "100");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());

    await userEvent.clear(qtyInput);
    await userEvent.type(qtyInput, "50");
    // Checked immediately, before the 300ms debounce has had a chance to
    // fire a new request: the old quote must already be gone, not just
    // eventually replaced.
    expect(screen.getByText(/calculating/i)).toBeInTheDocument();
    expect(screen.queryByText("₹1,250.65")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /place order/i })).toBeDisabled();
  });

  it("disables the 10%-of-cash helper while the quote it reads is being recalculated", async () => {
    // The helper sizes a quantity from `available_cash` and `estimated_price` --
    // the very figures the panel is refusing to show, because they no longer
    // describe the order as entered. Leaving it live would let a click put the
    // stale quote's arithmetic straight into the quantity field.
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    const qtyInput = screen.getByLabelText(/quantity/i);
    await userEvent.type(qtyInput, "100");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: /10\s*%/i })).not.toBeDisabled();

    await userEvent.clear(qtyInput);
    await userEvent.type(qtyInput, "50");
    // Checked immediately, inside the debounce window, where `preview.data` is
    // still the previous quote -- so a guard on `!preview.data` alone misses it.
    expect(screen.getByText(/calculating/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /10\s*%/i })).toBeDisabled();
  });

  it("disables placing while a slow preview request is still in flight", async () => {
    // A plain mutable object, not a reassigned `let`: TypeScript's control-flow
    // narrowing does not see across the Promise executor's closure, and would
    // otherwise narrow a reassigned `let` to `null` (then `never`) at the call
    // site below even though the executor runs synchronously.
    const resolver: { resolve: ((response: Response) => void) | null } = { resolve: null };
    const pending = new Promise<Response>((resolve) => {
      resolver.resolve = resolve;
    });
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const key = `${init?.method ?? "GET"} ${url}`;
      if (key === "POST /api/v1/orders/preview") return pending;
      if (key === "GET /api/v1/portfolios") {
        return new Response(JSON.stringify([portfolio]), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      // Side stays "buy" throughout this test, so the exit-plan section is
      // always shown and always fetches -- a bare 404 (no plan) keeps this
      // test about the preview race, not about the plan.
      if (key === "GET /api/v1/portfolios/7/holdings/7/exit-plan") {
        return new Response(JSON.stringify({ error: { code: "not_found", message: "No exit plan." } }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unmocked fetch: ${key}`);
    });
    vi.stubGlobal("fetch", fetchFn);

    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() =>
      expect(fetchFn.mock.calls.some(([u]) => u === "/api/v1/orders/preview")).toBe(true),
    );
    expect(screen.getByRole("button", { name: /place order/i })).toBeDisabled();

    resolver.resolve?.(new Response(JSON.stringify(preview), { status: 200, headers: { "Content-Type": "application/json" } }));
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
  });

  it("blanks a cached quote while a refetch of the same key is in flight, not just while debouncing", async () => {
    // A dedicated, directly-held QueryClient, used only so the test can
    // force the refetch deterministically -- the guarded state itself is
    // easily reachable without any test trick. Typing 100 -> 50 -> 100
    // returns to a quantity whose key is already cached, and this app's
    // default `staleTime` of 0 refetches it in the background the moment
    // that key is observed again; `refetchOnWindowFocus` reaches the same
    // state on an ordinary tab switch, since this app's QueryClient
    // (main.tsx) takes no overrides. Either way `data` stays the stale
    // cached value for the duration of that fetch, which is what makes
    // `|| preview.isFetching` load-bearing rather than defensive.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    let previewCalls = 0;
    const resolvers: ((response: Response) => void)[] = [];
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const key = `${init?.method ?? "GET"} ${url}`;
      if (key === "GET /api/v1/portfolios") {
        return new Response(JSON.stringify([portfolio]), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (key === "POST /api/v1/orders/preview") {
        previewCalls += 1;
        if (previewCalls === 1) {
          return new Response(JSON.stringify(preview), { status: 200, headers: { "Content-Type": "application/json" } });
        }
        // The forced refetch below -- held pending so the stale-vs-calculating
        // window can be observed before it resolves.
        return new Promise<Response>((resolve) => resolvers.push(resolve));
      }
      // Side stays "buy" throughout, so the exit-plan section always
      // fetches -- irrelevant to what this test is about, so a bare 404.
      if (key === "GET /api/v1/portfolios/7/holdings/7/exit-plan") {
        return new Response(JSON.stringify({ error: { code: "not_found", message: "No exit plan." } }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unmocked fetch: ${key}`);
    });
    vi.stubGlobal("fetch", fetchFn);

    render(
      <QueryClientProvider client={queryClient}>
        <PortfolioProvider>
          <OrderTicket instrumentId={7} symbol="RELIANCE" />
        </PortfolioProvider>
      </QueryClientProvider>,
    );

    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());

    // Force a refetch of the exact key the component is currently observing.
    // `body`/`debounced` have not changed, so this reaches "body ===
    // debounced while a request for that same key is in flight" directly
    // and deterministically -- the same state a user reaches by retyping an
    // already-quoted quantity, or by switching windows and back, just
    // without waiting on either.
    void queryClient.refetchQueries({ queryKey: ["order-preview"] });

    await waitFor(() => {
      expect(screen.getByText(/calculating/i)).toBeInTheDocument();
      expect(screen.queryByText("₹1,250.65")).not.toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /place order/i })).toBeDisabled();

    const resolve = resolvers[0];
    if (resolve === undefined) throw new Error("expected the forced refetch to have started");
    resolve(new Response(JSON.stringify(preview), { status: 200, headers: { "Content-Type": "application/json" } }));
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
  });

  it("refetches portfolios, holdings and orders after a successful placement", async () => {
    const fetchMock = routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [] }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 14, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(
      <>
        <Probes />
        <OrderTicket instrumentId={7} symbol="RELIANCE" />
      </>,
    );
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());

    const countOf = (url: string) => fetchMock.mock.calls.filter(([u]) => u === url).length;
    const before = {
      portfolios: countOf("/api/v1/portfolios"),
      holdings: countOf("/api/v1/portfolios/7/holdings"),
      orders: countOf("/api/v1/portfolios/7/orders"),
    };

    await userEvent.click(screen.getByRole("button", { name: /place order/i }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));

    await waitFor(() => {
      expect(countOf("/api/v1/portfolios")).toBeGreaterThan(before.portfolios);
      expect(countOf("/api/v1/portfolios/7/holdings")).toBeGreaterThan(before.holdings);
      expect(countOf("/api/v1/portfolios/7/orders")).toBeGreaterThan(before.orders);
    });
  });

  it("clears the placement confirmation once the form no longer describes what was placed", async () => {
    routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 20, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));

    await userEvent.type(screen.getByLabelText(/quantity/i), "5");
    await waitFor(() => expect(screen.queryByText(/order filled/i)).not.toBeInTheDocument());
  });

  it("clears a failed placement's error once the form no longer describes the order that failed", async () => {
    routes({
      "POST /api/v1/orders": () => ({
        status: 409,
        body: { error: { code: "order_not_cancellable", message: "This order can no longer be placed" } },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    const qtyInput = screen.getByLabelText(/quantity/i);
    await userEvent.type(qtyInput, "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/no longer be placed/i));

    // A failed placement, unlike a successful one, leaves qty exactly as
    // submitted -- so typing more digits is itself the edit that should
    // clear the error, not a value the snapshot would already match.
    await userEvent.type(qtyInput, "5");
    await waitFor(() => expect(screen.queryByText(/no longer be placed/i)).not.toBeInTheDocument());
  });

  it("disables the quantity input while a placement is in flight, so no edit can land between submit and settle", async () => {
    // A plain mutable object, not a reassigned `let` -- see the earlier
    // in-flight-preview test for why.
    const resolver: { resolve: ((response: Response) => void) | null } = { resolve: null };
    const pending = new Promise<Response>((resolve) => {
      resolver.resolve = resolve;
    });
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const key = `${init?.method ?? "GET"} ${url}`;
      if (key === "GET /api/v1/portfolios") {
        return new Response(JSON.stringify([portfolio]), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (key === "POST /api/v1/orders/preview") {
        return new Response(JSON.stringify(preview), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (key === "POST /api/v1/orders") return pending;
      // Side stays "buy" throughout, so the exit-plan section always
      // fetches -- irrelevant to what this test is about, so a bare 404.
      if (key === "GET /api/v1/portfolios/7/holdings/7/exit-plan") {
        return new Response(JSON.stringify({ error: { code: "not_found", message: "No exit plan." } }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error(`Unmocked fetch: ${key}`);
    });
    vi.stubGlobal("fetch", fetchFn);

    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    const qtyInput = screen.getByLabelText(/quantity/i);
    await userEvent.type(qtyInput, "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));

    await waitFor(() => expect(qtyInput).toBeDisabled());

    resolver.resolve?.(
      new Response(
        JSON.stringify({ order: { id: 21, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] }),
        { status: 201, headers: { "Content-Type": "application/json" } },
      ),
    );
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));
    // Re-enabled once the request settles -- the race this closes is about
    // the window while a response is outstanding, not a permanent lock.
    expect(qtyInput).not.toBeDisabled();
  });

  it("toggles aria-pressed on the side buttons between Buy and Sell", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    expect(screen.getByRole("button", { name: "Buy" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Sell" })).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    expect(screen.getByRole("button", { name: "Sell" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Buy" })).toHaveAttribute("aria-pressed", "false");
  });

  it("sells and shows the sell-side money rows instead of a cash requirement it does not need", async () => {
    const sellPreview = { ...preview, net_cash_effect: "124161.49" };
    const fetchMock = routes({
      "POST /api/v1/orders/preview": () => ({ status: 200, body: sellPreview }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 15, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    // The cash-sizing helper is meaningless on a sell -- it would size a
    // quantity the backend then rejects for exceeding the holding.
    expect(screen.queryByRole("button", { name: /10\s*%/i })).not.toBeInTheDocument();

    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText(/estimated credit/i)).toBeInTheDocument());
    // The label already says "credit", so the figure must carry no sign at
    // all -- not even the "+" `formatSignedMoney` would add to a positive
    // value, which a bare `/[-−]/` check would miss entirely while still
    // letting the raw signed string leak back in.
    const creditRow = screen.getByText(/estimated credit/i).closest("div");
    if (creditRow === null) throw new Error("expected the sell-side money row");
    expect(creditRow).toHaveTextContent("₹1,24,161.49");
    expect(creditRow.textContent).not.toMatch(/[+\-−]/);
    expect(screen.queryByText(/total required/i)).not.toBeInTheDocument();
    // The submit button follows the side, the same way the side toggle does,
    // once the order will fill now.
    expect(screen.getByRole("button", { name: /place order/i })).toHaveClass("bg-rose-600");

    await userEvent.click(screen.getByRole("button", { name: /place order/i }));
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => url === "/api/v1/orders");
      if (call === undefined) throw new Error("expected a POST /api/v1/orders call");
      const body = JSON.parse(String((call[1] as RequestInit).body)) as { side: string };
      expect(body.side).toBe("sell");
    });
  });

  it("labels a sale's net cash effect a debit, not a negative credit, when charges exceed proceeds", async () => {
    const lossyPreview = { ...preview, net_cash_effect: "-14.39" };
    routes({ "POST /api/v1/orders/preview": () => ({ status: 200, body: lossyPreview }) });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    await userEvent.type(screen.getByLabelText(/quantity/i), "1");
    await waitFor(() => expect(screen.getByText(/estimated debit/i)).toBeInTheDocument());
    // The case the debit branch exists for: a debit of minus ₹14.39 would be
    // a credit, so the row must show the plain magnitude, never a sign.
    const debitRow = screen.getByText(/estimated debit/i).closest("div");
    if (debitRow === null) throw new Error("expected the sell-side money row");
    expect(debitRow).toHaveTextContent("₹14.39");
    expect(debitRow.textContent).not.toMatch(/[+\-−]/);
    expect(screen.queryByText(/estimated credit/i)).not.toBeInTheDocument();
  });

  it("shows the reference price separately from the estimated price for a non-crossing limit", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: { ...preview, estimated_price: "1200.0000", market_open: true, fills_now: false, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.selectOptions(screen.getByLabelText(/order type/i), "limit");
    await userEvent.type(screen.getByLabelText(/limit price/i), "1200.00");
    await userEvent.type(screen.getByLabelText(/quantity/i), "10");
    await waitFor(() => expect(screen.getByText("₹1,200.00")).toBeInTheDocument());
    // `reference_price` is unchanged from the market in this fixture ("1250.0000"):
    // a limit order that is not crossing must show both, not just the one.
    expect(screen.getByText("₹1,250.00")).toBeInTheDocument();
  });

  it("labels the submit button as placing a pending order, in a non-confirmation colour, when the preview will not fill now", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: { ...preview, market_open: true, fills_now: false, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    const button = await screen.findByRole("button", { name: /place pending order/i });
    expect(button).not.toHaveClass("bg-emerald-600");
  });

  it("does not let the previous order's pending state survive into the calculating window for a newer edit", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: { ...preview, market_open: true, fills_now: false, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    const qtyInput = screen.getByLabelText(/quantity/i);
    await userEvent.type(qtyInput, "100");
    await screen.findByRole("button", { name: /place pending order/i });

    await userEvent.clear(qtyInput);
    await userEvent.type(qtyInput, "50");
    // Checked immediately, before the 300ms debounce fires a new request:
    // `preview.data` still holds the *previous* order's pending verdict, but
    // it is no longer the order on screen, so neither the button nor the
    // promoted block may go on describing it -- even though the button
    // stays disabled throughout regardless.
    expect(screen.queryByRole("button", { name: /place pending order/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Place order" })).toBeDisabled();
    expect(screen.queryByText(/accepted and left pending/i)).not.toBeInTheDocument();
  });

  it("keeps the plain 'Place order' label when the preview will fill now", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByRole("button", { name: "Place order" })).toBeInTheDocument());
  });

  it("distinguishes a system error from an order rejection instead of rendering both the same way", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Price feed unavailable" } },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/price feed unavailable/i);
    expect(alert).not.toHaveClass("text-rose-600");
  });

  it("flags a non-live quoted price the same way the holdings table flags one", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({ status: 200, body: { ...preview, data_quality: "delayed" } }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("Delayed")).toBeInTheDocument());
  });

  it("offers no exit plan fields for a stock the user neither holds nor is buying", async () => {
    // Selling out of a position: an exit plan on what you are closing is
    // noise. `routes()`'s defaults give this instrument no holding and no
    // existing plan, and a quantity is typed first so the preview answers
    // `fills_now` -- on a buy that fills now the fields do show, which is
    // what proves the subsequent disappearance is a real transition rather
    // than a section that was never there.
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    expect(await screen.findByLabelText(/stop-loss/i)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();
  });

  it("offers nothing until the preview says whether the order fills, rather than fields it cannot honour", async () => {
    // The fourth state of the question this section turns on: with no
    // quantity typed the preview has not run, so `fills_now` is not
    // "false", it is unknown -- and for a user holding nothing that is the
    // difference between a plan that can be saved and a `PUT` that 404s.
    // Saying so beats either guess.
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);

    expect(await screen.findByText(/enter a quantity/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();
  });

  it("sends the stop and target with the placement", async () => {
    const fetchMock = routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 30, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
      "PUT /api/v1/portfolios/7/holdings/7/exit-plan": () => ({
        status: 200,
        // The server aligns to tick size -- shown back as something other
        // than the "1200"/"1400" typed, so a later test reading the screen
        // rather than the request body would catch a component that
        // rendered the typed value back instead of the server's.
        body: { stop_loss: "1200.00", target: "1400.00", exit_date: null, updated_at: "2026-10-09T00:00:00Z" },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.type(await screen.findByLabelText(/stop-loss/i), "1200");
    await userEvent.type(screen.getByLabelText(/target/i), "1400");
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));

    await waitFor(() => {
      const put = fetchMock.mock.calls.find(
        ([url, init]) => String(url).endsWith("/exit-plan") && init?.method === "PUT",
      );
      if (put === undefined) throw new Error("expected a PUT .../exit-plan call");
      expect(JSON.parse(String(put[1]?.body))).toMatchObject({ stop_loss: "1200", target: "1400" });
    });
  });

  it("asks before replacing an existing plan when buying more", async () => {
    // Section 4.3: buying more of a held stock prompts keep/replace.
    // Silently overwriting a stop the user set last week is the failure
    // mode. The ask is keyed off the plan's own existence (this GET), not
    // off a separate holdings check -- the component only consults
    // holdings at all while selling, to decide whether this section shows.
    routes({
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    expect(await screen.findByText(/already has an exit plan/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /keep/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /replace/i })).toBeInTheDocument();
    // Asking, not editing: the stop-loss input is not offered until the
    // user actually answers the prompt.
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();
  });

  it("keeps the existing plan when the user chooses keep", async () => {
    // And sends no PUT at all -- "keep" means do not touch it.
    const fetchMock = routes({
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 31, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(await screen.findByRole("button", { name: /keep/i }));
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toBeInTheDocument());

    expect(
      fetchMock.mock.calls.filter(
        ([url, init]) => String(url).endsWith("/exit-plan") && init?.method === "PUT",
      ),
    ).toHaveLength(0);
  });

  it("distinguishes a failed exit-plan fetch from having no plan", async () => {
    // 503, not 404. "No plan" and "we could not find out" are different
    // facts, and must not render the same way -- a failed fetch rendered
    // as "no plan" would invite the user to set a stop they already have.
    routes({
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Exit plan service unavailable" } },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/unavailable/i);
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();
  });

  it("disables the exit plan inputs while a placement is in flight", async () => {
    const resolver: { resolve: ((response: Response) => void) | null } = { resolve: null };
    const pending = new Promise<Response>((resolve) => {
      resolver.resolve = resolve;
    });
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const key = `${init?.method ?? "GET"} ${url}`;
      if (key === "GET /api/v1/portfolios") {
        return new Response(JSON.stringify([portfolio]), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (key === "POST /api/v1/orders/preview") {
        return new Response(JSON.stringify(preview), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (key === "GET /api/v1/portfolios/7/holdings/7/exit-plan") {
        return new Response(JSON.stringify({ error: { code: "not_found", message: "No exit plan." } }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (key === "POST /api/v1/orders") return pending;
      throw new Error(`Unmocked fetch: ${key}`);
    });
    vi.stubGlobal("fetch", fetchFn);

    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.type(await screen.findByLabelText(/stop-loss/i), "1200");
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));

    await waitFor(() => expect(screen.getByLabelText(/stop-loss/i)).toBeDisabled());

    resolver.resolve?.(
      new Response(
        JSON.stringify({ order: { id: 32, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] }),
        { status: 201, headers: { "Content-Type": "application/json" } },
      ),
    );
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));
  });

  it("surfaces a rejected Replace instead of silently reverting to the old plan", async () => {
    // C1: a 422 on the replace path must not look like the Replace click
    // never landed. Reverting `planDecision` to null would bring the
    // keep/replace prompt back as though the user had never answered it,
    // while the previous plan stays live and unmentioned underneath --
    // exactly the failure this covers.
    routes({
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "PUT /api/v1/portfolios/7/holdings/7/exit-plan": () => ({
        status: 422,
        body: { error: { code: "validation_error", message: "Stop-loss must be below target." } },
      }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 50, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(await screen.findByRole("button", { name: /replace/i }));
    // Deliberately above the prefilled target (1500.00), so the server's
    // rejection is the realistic "stop must be below target" case.
    await userEvent.clear(screen.getByLabelText(/stop-loss/i));
    await userEvent.type(screen.getByLabelText(/stop-loss/i), "1600");
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));

    expect(await screen.findByRole("alert")).toHaveTextContent(/stop-loss must be below target/i);
    // Not reverted: the prompt does not reappear, and the rejected value
    // is still on screen for the user to see and fix.
    expect(screen.queryByText(/already has an exit plan/i)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/stop-loss/i)).toHaveValue("1600");
  });

  it("keeps the typed stop and target after the server rejects a new plan, instead of blanking them first", async () => {
    // I1: the alert is correctly shown, but clearing the inputs before it
    // renders would leave the user retyping values they can no longer
    // see -- including the exact ones the server just objected to.
    routes({
      "PUT /api/v1/portfolios/7/holdings/7/exit-plan": () => ({
        status: 422,
        body: { error: { code: "validation_error", message: "Stop-loss must be below target." } },
      }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 51, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.type(await screen.findByLabelText(/stop-loss/i), "1600");
    await userEvent.type(screen.getByLabelText(/target/i), "1400");
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));

    expect(await screen.findByRole("alert")).toHaveTextContent(/stop-loss must be below target/i);
    expect(screen.getByLabelText(/stop-loss/i)).toHaveValue("1600");
    expect(screen.getByLabelText(/target/i)).toHaveValue("1400");
  });

  it("shows exit plan fields when selling a position the user actually holds", async () => {
    // I2: the brief contradicted itself on this exact branch -- "shown
    // only when the user holds the stock or is buying it" versus "on a
    // sell ... is noise". The milestone's own ruling settled it: a plan
    // survives a partial sell, so a holder trimming a position still
    // wants to see and edit it. Already correct; pinned here so a future
    // "simplify" doesn't quietly narrow this back to buy-only.
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 200,
        body: [
          {
            instrument_id: 7,
            qty: "10.00000000",
            avg_cost: "1200.00",
            opened_at: "2026-09-01T00:00:00Z",
            data_quality: "live",
            is_suspended: false,
            last_price: "1250.00",
            market_value: "12500.00",
            realised_pnl: "0.00",
            symbol: "RELIANCE",
            unrealised_pnl: "500.00",
          },
        ],
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    expect(await screen.findByLabelText(/stop-loss/i)).toBeInTheDocument();
  });

  it("pre-fills Replace from the server's aligned values, not the ones the user typed", async () => {
    // I3: the server aligns a stop down and a target up to tick size, so
    // what comes back can differ from what was typed. This is the one
    // place a user could be shown a price that is not the one their
    // trigger will actually use, so the pre-fill must come from the
    // refetched plan, not from whatever local state still held.
    let exitPlanCalls = 0;
    const alignedPlan = {
      stop_loss: "1200.05", // typed "1200.07" -- a stop rounds down
      target: "1400.10", // typed "1400.03" -- a target rounds up
      exit_date: null,
      updated_at: "2026-10-10T00:00:00Z",
    };
    routes({
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => {
        exitPlanCalls += 1;
        // 404 (no plan) the first time; the aligned plan on the refetch
        // that `setPlan`'s own onSuccess triggers after the PUT below.
        return exitPlanCalls === 1
          ? { status: 404, body: { error: { code: "not_found", message: "No exit plan." } } }
          : { status: 200, body: alignedPlan };
      },
      "PUT /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: alignedPlan }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 52, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.type(await screen.findByLabelText(/stop-loss/i), "1200.07");
    await userEvent.type(screen.getByLabelText(/target/i), "1400.03");
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));

    // The plan the PUT above just created is now the "existing" plan --
    // still buying, so the prompt comes back on its own once the refetch
    // lands.
    await userEvent.click(await screen.findByRole("button", { name: /replace/i }));

    expect(screen.getByLabelText(/stop-loss/i)).toHaveValue("1200.05");
    expect(screen.getByLabelText(/target/i)).toHaveValue("1400.10");
  });
  // --- "Will a holding exist after this order, and does it already have a
  //     plan?" -- the four combinations, each with an existing plan seeded
  //     so the thing at risk is real ------------------------------------

  it("shows the existing plan on a partial sell and keeps the stop the user did not touch", async () => {
    // The everyday gesture that lost a stop-loss: a holder with a live stop
    // of 1,100 and a target of 1,500 trims 4 of 10 shares and types a new
    // target. The prompt was buy-only and nothing pre-filled on the sell
    // path, so all three fields read blank -- which reads as "no plan set"
    // -- and the full-replace PUT then sent `stop_loss: null`. §4.3 keeps
    // the plan for the remaining quantity and `fills.py` honours that, so
    // the UI destroyed it in the same gesture.
    const fetchMock = routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [held("10.00000000")] }),
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "PUT /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 60, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    await userEvent.type(screen.getByLabelText(/quantity/i), "4");

    // The figures at risk are on screen, not merely alluded to.
    expect(await screen.findByText(/already has an exit plan/i)).toBeInTheDocument();
    expect(screen.getByText(/Stop-loss ₹1,100.00/)).toBeInTheDocument();
    expect(screen.getByText(/Target ₹1,500.00/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /replace/i }));
    expect(screen.getByLabelText(/stop-loss/i)).toHaveValue("1100.00");
    await userEvent.clear(screen.getByLabelText(/target/i));
    await userEvent.type(screen.getByLabelText(/target/i), "1600");
    // The button stays disabled until the preview for this order has
    // landed; clicking a disabled button is a no-op, so waiting is what
    // makes the placement below actually happen.
    await waitFor(() => expect(screen.getByRole("button", { name: /^Place/ })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));

    await waitFor(() => expect(putBodies(fetchMock)).toHaveLength(1));
    // The stop the user never touched survives, because the field it lives
    // in was pre-filled rather than blank.
    expect(putBodies(fetchMock)[0]).toMatchObject({ stop_loss: "1100.00", target: "1600" });
  });

  it("writes no plan at all when the sell closes the whole position, even with values already in the fields", async () => {
    // The harm the engine spends a commit preventing, reached from the
    // client: the sell drives the holding to zero and `execute_fill`
    // deletes the plan, then this PUT would land on the surviving
    // zero-quantity row -- where a stop fires the instant a later re-buy
    // makes that row positive again, liquidating a position nobody set it
    // for. Values are deliberately already in the inputs (pre-filled by
    // Replace on the buy side) before the order becomes a closing sell, so
    // this tests the gate that fires the PUT and not merely which fields
    // happen to be rendered.
    const fetchMock = routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [held("10.00000000")] }),
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 61, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(await screen.findByRole("button", { name: /replace/i }));
    expect(screen.getByLabelText(/stop-loss/i)).toHaveValue("1100.00");

    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    await userEvent.type(screen.getByLabelText(/quantity/i), "10");

    expect(await screen.findByText(/no holding left to attach an exit plan to/i)).toBeInTheDocument();
    expect(screen.getByText(/cleared when the sell fills/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));
    expect(putBodies(fetchMock)).toHaveLength(0);
  });

  it("says a plan attaches once the shares are held, rather than showing the server's 404, for a pending buy by a non-holder", async () => {
    // The ordinary path, not an edge case: the market is closed for most of
    // a day, so a buy with a stop by someone holding nothing is the normal
    // way to meet this. A plan is keyed on a holding and only a fill
    // creates one, so the PUT 404s -- and what the user used to see was the
    // server's raw "No holding on instrument 7 in this portfolio" in the
    // panel where they had just typed their stop.
    const fetchMock = routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: { ...preview, market_open: false, fills_now: false, data_quality: "delayed" },
      }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 62, status: "pending" }, fill: null, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");

    expect(await screen.findByText(/attaches to shares you actually hold/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/pending/i));
    expect(putBodies(fetchMock)).toHaveLength(0);
    expect(screen.queryByText(/no holding on instrument/i)).not.toBeInTheDocument();
  });

  it("still offers the plan on a buy that will not fill when the user already holds the stock", async () => {
    // The combination a fix gated on `fills_now` alone would break, which
    // is why it is pinned: the holding is already there, so the plan has
    // something to attach to no matter what this order does. §4.3's
    // keep/replace prompt belongs here too -- it is "buying more of a held
    // stock" verbatim.
    const fetchMock = routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [held("10.00000000")] }),
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: { ...preview, market_open: false, fills_now: false, data_quality: "delayed" },
      }),
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "PUT /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 63, status: "pending" }, fill: null, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await userEvent.click(await screen.findByRole("button", { name: /replace/i }));

    await userEvent.clear(screen.getByLabelText(/stop-loss/i));
    await userEvent.type(screen.getByLabelText(/stop-loss/i), "1150");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /place pending order/i })).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: /place pending order/i }));

    await waitFor(() => expect(putBodies(fetchMock)).toHaveLength(1));
    expect(putBodies(fetchMock)[0]).toMatchObject({ stop_loss: "1150", target: "1500.00" });
  });

  // --- Task 14: three findings carried from M2b's fix-wave re-review
  //     (docs/superpowers/notes/2026-10-07-m2b-deferred.md). All three were
  //     measured by mutation there; these four tests pin them. ------------

  it("F1: sends no exit-plan PUT with a stale typed value once an existing plan is discovered while the keep/replace prompt is unanswered", async () => {
    // `showPlanInputs` is the PUT gate in `place.onSuccess`; the render's
    // own if/else chain checks `askKeepOrReplace` as an earlier branch, so
    // mutating `showPlanInputs` to drop `!askKeepOrReplace` changes nothing
    // about what is *shown* -- the prompt still displays, the inputs still
    // hide -- but it widens what `place.onSuccess` is willing to *send*.
    // This reconstructs the one path that leaves a non-blank value sitting
    // in `stopLoss` while `askKeepOrReplace` flips true: no existing plan at
    // mount (plain inputs shown, side buy so `showExitPlan` holds without a
    // holding), the user types a stop-loss, and only then does a refetch of
    // the exit-plan discover a plan that now exists (e.g. created from
    // another tab in the same session). The typed value is not cleared by
    // that discovery -- only `setPlan`'s and `place`'s own onSuccess clear
    // it, and neither has run -- so if the gate no longer excludes
    // `askKeepOrReplace`, clicking Place here would silently overwrite the
    // plan the user was never asked about.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let exitPlanCalls = 0;
    const fetchMock = routes({
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => {
        exitPlanCalls += 1;
        return exitPlanCalls === 1
          ? { status: 404, body: { error: { code: "not_found", message: "No exit plan." } } }
          : { status: 200, body: existingPlan };
      },
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 70, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    render(
      <QueryClientProvider client={queryClient}>
        <PortfolioProvider>
          <OrderTicket instrumentId={7} symbol="RELIANCE" />
        </PortfolioProvider>
      </QueryClientProvider>,
    );

    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.type(await screen.findByLabelText(/stop-loss/i), "1200");

    // The discovery: a plan now exists, and `planDecision` is still null,
    // so the prompt takes over the display -- but `stopLoss` keeps its
    // typed value, since nothing here clears it.
    void queryClient.refetchQueries({ queryKey: ["exit-plan", 7, 7] });
    expect(await screen.findByText(/already has an exit plan/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));

    expect(putBodies(fetchMock)).toHaveLength(0);
  });

  it("F2: treats a buy of at least the held quantity as attachable, not as closing the position, once the preview says it fills now", async () => {
    // `sellClosesPosition`'s `side === "sell"` clause is otherwise
    // unmeasured: dropping it would make this exact order -- a buy of 20
    // against a real holding of 10 that fills now -- read as a sell that
    // closes the whole position, hiding the inputs behind "This order
    // sells your whole position" when nothing is being sold at all.
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [held("10.00000000")] }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "20");
    // Waited for explicitly: `positionExists` (via the holding) makes the
    // section attachable even before the preview answers, so asserting
    // immediately after typing would pass on an earlier render where
    // `fills_now` has not resolved to `true` yet -- before the one
    // `sellClosesPosition` clause this test exists to pin has even had a
    // chance to fire.
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    expect(screen.getByLabelText(/stop-loss/i)).toBeInTheDocument();
    expect(screen.queryByText(/sells your whole position/i)).not.toBeInTheDocument();
  });

  it("F3: the keep/replace prompt does not assert the partial-sell retention rule before any quantity has been typed", async () => {
    // The gate is right to show the prompt here -- a holder with a live
    // plan who is about to sell can overwrite it with a full-replace PUT no
    // matter what they type -- but no quantity has been typed yet, so
    // whether this will turn out to be a partial sell is not known, and the
    // §4.3 retention sentence must not claim it anyway.
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [held("10.00000000")] }),
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    expect(await screen.findByText(/already has an exit plan/i)).toBeInTheDocument();
    expect(screen.queryByText(/keeps it for the shares you do not sell/i)).not.toBeInTheDocument();
    expect(screen.getByText(/^keep it, or replace it with what you set below\?$/i)).toBeInTheDocument();
  });

  it("F3: the keep/replace prompt does not assert the partial-sell retention rule on a whole-position sell that will not fill now", async () => {
    // The market-closed path, which is most of a day: the typed quantity
    // matches the whole holding, but `fills_now` is false, so
    // `sellClosesPosition` (which requires `fillsNow === true`) does not
    // fire -- this stays "attachable", not "closing", and the prompt must
    // not claim a retention rule for shares "you do not sell" when the
    // order, once it does fill, may leave none.
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [held("10.00000000")] }),
      "GET /api/v1/portfolios/7/holdings/7/exit-plan": () => ({ status: 200, body: existingPlan }),
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: { ...preview, market_open: false, fills_now: false, data_quality: "delayed" },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    await userEvent.type(screen.getByLabelText(/quantity/i), "10");
    expect(await screen.findByText(/already has an exit plan/i)).toBeInTheDocument();
    expect(screen.queryByText(/keeps it for the shares you do not sell/i)).not.toBeInTheDocument();
    expect(screen.getByText(/^keep it, or replace it with what you set below\?$/i)).toBeInTheDocument();
  });
});
