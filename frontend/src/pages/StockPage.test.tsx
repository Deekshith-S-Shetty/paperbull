import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { AuthProvider } from "../auth/AuthContext";
import { PortfolioProvider } from "../portfolio/PortfolioContext";
import { mockFetch } from "../test/fetchMock";
import { renderApp } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";
import { StockPage } from "./StockPage";

vi.mock("lightweight-charts", () => {
  const series = { setData: vi.fn() };
  return {
    createChart: vi.fn(() => ({ addSeries: vi.fn(() => series), timeScale: () => ({ fitContent: vi.fn() }), remove: vi.fn() })),
    CandlestickSeries: "CandlestickSeries",
    HistogramSeries: "HistogramSeries",
  };
});

const me = () => ({ status: 200, body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" } });
// AppShell wraps every route in TokenBanner (GET /market/feed); mock a feed
// well clear of the expiry warning so it doesn't interfere with these tests.
const noFeed = () => ({
  status: 200,
  body: { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: null, upstox_token_days_left: null },
});
const quotesFor = (instrumentId: number, price: string, changePct: string | null) => () => ({
  status: 200,
  body: {
    quotes: [{ instrument_id: instrumentId, price, close: price, change_pct: changePct, volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }],
    feed: { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: null, upstox_token_days_left: null },
  },
});
const reliance = { id: 7, isin: "INE002A01018", symbol: "RELIANCE", name: "Reliance Industries Limited", series: "EQ", is_sme: false, is_t2t: false, in_equity_master: true, last_traded_on: "2026-09-11" };
// The stock page now mounts the order ticket beside the chart, which reads
// the portfolio list through the same AppShell-level PortfolioProvider as
// the rest of the app.
const portfolio = { id: 1, name: "Practice", kind: "user", status: "active", starting_capital: "1000000.00", cash: "1000000.00", created_at: "2026-09-01T00:00:00Z" };
const portfolios = () => ({ status: 200, body: [portfolio] });
const candles = (start: string) => ({
  status: 200,
  body: {
    instrument_id: 7, adjusted: true, start, end: "2026-09-15",
    candles: [
      { trade_date: "2026-09-10", open: "1278.5000", high: "1285.3000", low: "1266.3000", close: "1274.0000", volume: 9296079, delivery_pct: null },
      { trade_date: "2026-09-11", open: "1267.0000", high: "1267.4000", low: "1253.0000", close: "1257.5000", volume: 8777736, delivery_pct: "54.50" },
    ],
  },
});

describe("StockPage", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-09-15T06:00:00Z"));
    mockWebSocket();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("shows the header, last close, change and chart; changes range", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/portfolios": portfolios,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "GET /api/v1/quotes?instrument_ids=7": quotesFor(7, "1257.50", "-1.30"),
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
      "GET /api/v1/instruments/7/candles?from=2021-09-15&to=2026-09-15": () => candles("2021-09-15"),
    });
    renderApp("/stocks/7");
    expect(await screen.findByRole("heading", { name: "RELIANCE" })).toBeInTheDocument();
    expect(screen.getByText("Reliance Industries Limited")).toBeInTheDocument();
    expect(await screen.findByText("₹1,257.50")).toBeInTheDocument();
    expect(screen.getByTestId("live-change")).toHaveTextContent("−1.30%");
    expect(screen.getByTestId("price-chart")).toBeInTheDocument();
    expect(screen.queryByText("T2T")).not.toBeInTheDocument();
    // Wiring only -- WatchToggle's own behaviour is covered by WatchToggle.test.tsx.
    expect(await screen.findByRole("button", { name: "Watch" })).toBeInTheDocument();

    await userEvent.setup().click(screen.getByRole("button", { name: "5Y" }));
    expect(screen.getByTestId("price-chart")).toBeInTheDocument();
    await waitFor(() =>
      expect(fetchFn.mock.calls.map(([url]) => url)).toContain("/api/v1/instruments/7/candles?from=2021-09-15&to=2026-09-15"),
    );
    expect(screen.getByRole("button", { name: "5Y" })).toHaveAttribute("aria-pressed", "true");
  });

  it("never shows a cached instrument's stale candles under a different instrument's header", async () => {
    const infy = {
      id: 9,
      isin: "INE009A01021",
      symbol: "INFY",
      name: "Infosys Limited",
      series: "EQ",
      is_sme: false,
      is_t2t: false,
      in_equity_master: true,
      last_traded_on: "2026-09-11",
    };
    const infyCandles = (start: string) => ({
      status: 200,
      body: {
        instrument_id: 9,
        adjusted: true,
        start,
        end: "2026-09-15",
        candles: [
          { trade_date: "2026-09-10", open: "1490.0000", high: "1510.0000", low: "1485.0000", close: "1500.0000", volume: 5000000, delivery_pct: null },
          { trade_date: "2026-09-11", open: "1500.0000", high: "1520.0000", low: "1495.0000", close: "1512.0000", volume: 4800000, delivery_pct: "60.00" },
        ],
      },
    });

    // Simulate id 9's instrument already being cached (e.g. a previous visit,
    // or A -> B -> A navigation) so it renders synchronously the instant the
    // route changes — before its own candles request has any chance to
    // resolve. This is exactly the "deterministic" window the review
    // described: instrument resolves before candles. A naive
    // `placeholderData: (previous) => previous` (or a StockPage that isn't
    // remounted per instrument) would show RELIANCE's rows under the INFY
    // header in that window.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["instrument", 9], infy);

    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/portfolios": portfolios,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "GET /api/v1/quotes?instrument_ids=7": quotesFor(7, "1257.50", null),
      "GET /api/v1/quotes?instrument_ids=9": quotesFor(9, "1512.00", null),
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
      "GET /api/v1/instruments?search=INFY&limit=10": () => ({ status: 200, body: [infy] }),
      "GET /api/v1/instruments/9": () => ({ status: 200, body: infy }),
      "GET /api/v1/instruments/9/candles?from=2025-09-15&to=2026-09-15": () => infyCandles("2025-09-15"),
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/stocks/7"]}>
          <AuthProvider>
            <App />
          </AuthProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("heading", { name: "RELIANCE" })).toBeInTheDocument();
    expect(await screen.findByText("₹1,257.50")).toBeInTheDocument();

    fireEvent.change(screen.getByRole("combobox", { name: "Search stocks" }), { target: { value: "INFY" } });
    const option = await screen.findByRole("option", { name: /^INFY Infosys Limited$/ });
    // Fire the same synchronous event StockSearch listens on (onMouseDown)
    // rather than userEvent's async click, so we can inspect the DOM in the
    // exact tick after navigation but before the candles fetch resolves.
    fireEvent.mouseDown(option);

    expect(screen.getByRole("heading", { name: "INFY" })).toBeInTheDocument();
    expect(screen.queryByText("₹1,257.50")).not.toBeInTheDocument();

    expect(await screen.findByText("₹1,512.00")).toBeInTheDocument();
    expect(screen.queryByText("₹1,257.50")).not.toBeInTheDocument();
  });

  it("says a suspended stock is suspended, beside the badges it already shows", async () => {
    // The ticket below the header will refuse any order for this instrument
    // (`validation.py`), so the reason has to be visible before the user tries.
    // `:51-53` already rendered SME and T2T and skipped this one.
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/portfolios": portfolios,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "GET /api/v1/quotes?instrument_ids=7": quotesFor(7, "1257.50", "-1.30"),
      "GET /api/v1/instruments/7": () => ({
        status: 200,
        body: { ...reliance, is_suspended: true },
      }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
    });
    renderApp("/stocks/7");
    await screen.findByRole("heading", { name: "RELIANCE" });
    expect(await screen.findByText("Suspended")).toBeInTheDocument();
  });

  it("says nothing about suspension for an ordinary tradeable stock", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/portfolios": portfolios,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "GET /api/v1/quotes?instrument_ids=7": quotesFor(7, "1257.50", "-1.30"),
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
    });
    renderApp("/stocks/7");
    await screen.findByRole("heading", { name: "RELIANCE" });
    expect(screen.queryByText(/suspended/i)).not.toBeInTheDocument();
  });

  it("shows the API error for an unknown instrument", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/instruments/99": () => ({ status: 404, body: { error: { code: "instrument_not_found", message: "No instrument with id 99", request_id: "r" } } }),
      "GET /api/v1/instruments/99/candles?from=2025-09-15&to=2026-09-15": () => ({ status: 404, body: { error: { code: "instrument_not_found", message: "No instrument with id 99", request_id: "r" } } }),
    });
    renderApp("/stocks/99");
    expect(await screen.findByRole("alert")).toHaveTextContent("No instrument with id 99");
  });

  it("does not claim there is no price history when a first load is paused offline", () => {
    // A paused load is the only state that separates `isPending` from
    // `isLoading`: offline, nothing is in flight, so `isFetching` and therefore
    // `isLoading` are both false while `data` is still undefined -- and a guard
    // on `isLoading` falls straight through to "No price history for this range
    // yet", which is a claim about the instrument made from a request that never
    // ran. Same pattern and same reason as WatchlistPage.test.tsx's
    // paused-first-load case.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // The instrument is primed, so the page gets past its own `!instrument.data`
    // gate and the chart branch is actually reached. Offline, every query pauses
    // -- including that one -- so without this the page never renders the chart
    // area at all and the test could not fail for the right reason.
    queryClient.setQueryData(["instrument", 7], reliance);
    mockFetch({
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
      "GET /api/v1/quotes?instrument_ids=7": quotesFor(7, "1257.50", "-1.30"),
      "GET /api/v1/portfolios": portfolios,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
    });
    onlineManager.setOnline(false);
    try {
      render(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter initialEntries={["/stocks/7"]}>
            <PortfolioProvider>
              <Routes>
                <Route path="/stocks/:instrumentId" element={<StockPage />} />
              </Routes>
            </PortfolioProvider>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(screen.getByRole("heading", { name: "RELIANCE" })).toBeInTheDocument();
      expect(screen.queryByText(/no price history/i)).not.toBeInTheDocument();
      expect(screen.getByText("Loading chart…")).toBeInTheDocument();
    } finally {
      // Unmount before reconnecting so the resumed fetch cannot land on a
      // mounted tree, and restore the flag either way so later tests are not
      // left offline.
      cleanup();
      onlineManager.setOnline(true);
    }
  });

  it("surfaces a candles fetch failure", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/portfolios": portfolios,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
      "GET /api/v1/quotes?instrument_ids=7": quotesFor(7, "1257.50", "-1.30"),
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Price history is unavailable", request_id: "r" } },
      }),
    });
    renderApp("/stocks/7");
    expect(await screen.findByRole("alert")).toHaveTextContent("Price history is unavailable");
    expect(screen.getByRole("heading", { name: "RELIANCE" })).toBeInTheDocument();
  });
});
