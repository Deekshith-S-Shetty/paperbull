import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockDelayedFetch, mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";
import { DashboardPage } from "./DashboardPage";

// Mirrors EquityCurve.test.tsx's own mock of lightweight-charts: this page
// test is not re-proving how the chart draws (that lives there), only that
// the Dashboard actually mounts <EquityCurve/> where the placeholder used to
// sit. Distinguished by `title`, not call order, for the same reason as that
// file.
const chart = vi.hoisted(() => {
  const portfolioSeries = { setData: vi.fn() };
  const benchmarkSeries = { setData: vi.fn() };
  const api = {
    addSeries: vi.fn((_kind: string, options?: { title?: string }) =>
      options?.title === "Nifty 50" ? benchmarkSeries : portfolioSeries,
    ),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  };
  return { api, portfolioSeries, benchmarkSeries };
});

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => chart.api),
  LineSeries: "LineSeries",
}));

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "987340.86",
  created_at: "2026-09-30T10:00:00Z",
};

const holding = {
  instrument_id: 7,
  symbol: "RELIANCE",
  qty: "10.00000000",
  avg_cost: "1250.6500",
  realised_pnl: "0.00",
  last_price: "1300.0000",
  market_value: "13000.00",
  unrealised_pnl: "493.50",
  data_quality: "live",
  is_suspended: false,
  opened_at: "2026-09-30T04:05:00Z",
};

// One snapshot, indexed to exactly 100 -- enough for EquityCurve to draw a
// real point rather than show its "no snapshots yet" message, without this
// file re-deriving the indexing behaviour that EquityCurve.test.tsx already
// owns.
const snapshots = { points: [{ date: "2026-10-12", cash: "987340.86", invested: "13000.00", total_value: "1000340.86", realised_pnl: "0.00", unrealised_pnl: "493.50", indexed: "100.0000" }], benchmark: [] };

function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
    "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
    "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [] }),
    "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }),
    "GET /api/v1/portfolios/7/snapshots": () => ({ status: 200, body: snapshots }),
    ...overrides,
  });
}

// The Dashboard renders <HoldingsTable>, which calls useLiveTicks and opens a
// WebSocket once holdings arrive. src/test/setup.ts installs a throwing
// WebSocket by default so a forgotten mock fails loudly rather than leaking a
// real connection. Written with a block body, not `() => mockWebSocket()`:
// an arrow's implicit return would hand Vitest the FakeSocket class itself,
// which it then invokes as a plain function and fails.
beforeEach(() => {
  mockWebSocket();
});

afterEach(() => vi.unstubAllGlobals());

describe("DashboardPage", () => {
  it("shows the portfolio's value and cash", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    // 987,340.86 cash + 13,000.00 market value, in Indian digit grouping.
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
    expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument();
  });

  it("shows the unrealised figure as a signed, formatted string", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    // "Unrealised" labels both the summary tile's <dt> and HoldingsTable's own
    // column header, and that column would show the same +₹493.50 from
    // holding.unrealised_pnl directly even if the tile's own figure were
    // wrong -- so this pins down the tile specifically by walking from its
    // <dt> to the <dd> next to it, rather than asserting the text exists
    // anywhere on the page.
    await waitFor(() => {
      const dt = screen.getAllByText("Unrealised").find((el) => el.tagName === "DT");
      expect(dt?.nextElementSibling).toHaveTextContent("+₹493.50");
    });
  });

  it("shows open positions", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("no longer claims paper trading is unavailable", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument());
    expect(screen.queryByText(/once paper trading is available/i)).not.toBeInTheDocument();
  });

  it("mounts the equity curve where the placeholder used to sit", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    expect(await screen.findByRole("heading", { name: "Equity curve" })).toBeInTheDocument();
    // The chart actually drew the server's indexed figure -- not just a
    // heading sitting over nothing. A page that forgot to mount
    // <EquityCurve/> would never call this, no matter what text is nearby.
    await waitFor(() =>
      expect(chart.portfolioSeries.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 100 }]),
    );
  });

  it("no longer says the equity curve arrives with the next milestone", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(chart.portfolioSeries.setData).toHaveBeenCalled());
    expect(screen.queryByText(/next milestone/i)).not.toBeInTheDocument();
  });

  it("says plainly when a pending order will fill, and no longer that nothing fills one", async () => {
    // The equity curve above has already landed (Task 11, tested separately
    // above and in EquityCurve.test.tsx), so only the pending-order sentence
    // is this test's concern. Asserting the absence of the old claim is what
    // keeps the two apart.
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() =>
      expect(screen.getByText(/fills at the next session's open/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/triggers are evaluated on every tick/i)).toBeInTheDocument();
    expect(screen.queryByText(/nothing fills a pending order/i)).not.toBeInTheDocument();
  });

  it("asks a new user to create a portfolio", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [] }),
      "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }),
    });
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText(/create a portfolio/i)).toBeInTheDocument());
  });

  it("says the portfolio list failed instead of inviting the user to create another one", async () => {
    // The list failing is a different branch from one portfolio's fetch
    // failing, and it is the dangerous one: without its own guard this falls
    // through to "Create a portfolio to start paper trading", handing a user
    // who already has portfolios a button that makes a real duplicate. Same
    // failure the PortfolioSwitcher guard exists to prevent, one screen over.
    mockFetch({
      "GET /api/v1/portfolios": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Portfolios are unavailable" } },
      }),
      "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }),
    });
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/could not load your portfolios/i));
    expect(screen.queryByText(/create a portfolio/i)).not.toBeInTheDocument();
  });

  it("surfaces a failed portfolio fetch rather than rendering a blank figures area", async () => {
    routes({
      "GET /api/v1/portfolios/7": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "The trading service is unavailable" } },
      }),
    });
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/unavailable/i));
    // Not just an alert alongside the figures -- the figures themselves
    // never appear, since there is no portfolio to value them against.
    expect(screen.queryByText("Portfolio value")).not.toBeInTheDocument();
  });

  it("shows exactly five of six holdings and six orders, with links to the full screens", async () => {
    const holdings = Array.from({ length: 6 }, (_, i) => ({
      ...holding,
      instrument_id: 100 + i,
      symbol: `SYM${i}`,
    }));
    const orders = Array.from({ length: 6 }, (_, i) => ({
      id: 200 + i,
      instrument_id: 300 + i,
      symbol: `ORD${i}`,
      side: "buy",
      type: "limit",
      qty: "1.00000000",
      limit_price: "100.0000",
      validity: "DAY",
      status: "pending",
      reserved_amount: "100.25",
      rejection_reason: null,
      cancel_reason: null,
      placed_at: "2026-09-28T05:00:00Z",
      expires_at: "2026-09-28T10:00:00Z",
    }));
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: holdings }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: orders }),
    });
    renderWithPortfolio(<DashboardPage />);

    await waitFor(() => expect(screen.getByRole("link", { name: "SYM0" })).toBeInTheDocument());
    for (let i = 0; i < 5; i++) {
      expect(screen.getByRole("link", { name: `SYM${i}` })).toBeInTheDocument();
      expect(screen.getByRole("link", { name: `ORD${i}` })).toBeInTheDocument();
    }
    expect(screen.queryByRole("link", { name: "SYM5" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "ORD5" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View portfolio" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View all orders" })).toBeInTheDocument();
  });

  it("never shows the cash-only figure in the Portfolio value tile while holdings are still loading", async () => {
    mockDelayedFetch(
      {
        "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
        "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
        "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
        "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [] }),
        "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }),
        "GET /api/v1/portfolios/7/snapshots": () => ({ status: 200, body: snapshots }),
      },
      "GET /api/v1/portfolios/7/holdings",
      50,
    );
    renderWithPortfolio(<DashboardPage />);

    // The portfolio (and its cash figure) resolves well before the holdings
    // request does. Cash's own tile legitimately shows ₹9,87,340.86, so this
    // has to be checked against the Portfolio value tile specifically.
    const dt = await screen.findByText("Portfolio value");
    expect(dt.nextElementSibling).not.toHaveTextContent("₹9,87,340.86");

    // Once holdings land, the real total takes over.
    await waitFor(() => expect(dt.nextElementSibling).toHaveTextContent("₹10,00,340.86"));
  });

  it("carries an alert inside the figures block when holdings fail, with no derived tile reading as zero", async () => {
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Holdings are unavailable" } },
      }),
    });
    renderWithPortfolio(<DashboardPage />);

    const dt = await screen.findByText("Portfolio value");
    const dl = dt.closest("dl");
    if (dl === null) throw new Error("figures dl not found");
    await waitFor(() => expect(dl.nextElementSibling).toHaveAttribute("role", "alert"));
    expect(dl.nextElementSibling).toHaveTextContent(/unavailable/i);
    // A failed fetch is not a zero-holdings portfolio -- none of the four
    // tiles that need holdings should settle on a confident ₹0.00.
    expect(screen.queryByText("₹0.00")).not.toBeInTheDocument();
  });

  it("still shows cash when holdings have failed, since cash doesn't depend on them", async () => {
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Holdings are unavailable" } },
      }),
    });
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument());
  });

  it("surfaces a failed holdings fetch under Open positions", async () => {
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Holdings are unavailable" } },
      }),
    });
    renderWithPortfolio(<DashboardPage />);
    const heading = await screen.findByRole("heading", { name: "Open positions" });
    const section = heading.closest(".space-y-2");
    if (!(section instanceof HTMLElement)) throw new Error("Open positions section not found");
    await waitFor(() => expect(within(section).getByRole("alert")).toHaveTextContent(/unavailable/i));
  });

  it("surfaces a failed orders fetch under Recent orders", async () => {
    routes({
      "GET /api/v1/portfolios/7/orders": () => ({
        status: 503,
        body: { error: { code: "service_unavailable", message: "Orders are unavailable" } },
      }),
    });
    renderWithPortfolio(<DashboardPage />);
    const heading = await screen.findByRole("heading", { name: "Recent orders" });
    const section = heading.closest(".space-y-2");
    if (!(section instanceof HTMLElement)) throw new Error("Recent orders section not found");
    await waitFor(() => expect(within(section).getByRole("alert")).toHaveTextContent(/unavailable/i));
  });

  it("says the open positions section is loading, never that there are none, while it is pending", async () => {
    // The error branch's test above passes whether or not the *pending* branch
    // is right, so reverting this section to `holdings.data ?? []` while
    // keeping the isError arm went uncaught on both this screen and the
    // Portfolio one. In that state HoldingsTable prints "No holdings yet --
    // place an order to get started" from a request still in flight.
    // Only the holdings request hangs: hanging everything would leave
    // `selectedId` null and render the create-a-portfolio branch instead, so
    // there would be no Open positions heading and the test would pass for the
    // wrong reason.
    const json = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL): Promise<Response> => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/holdings")) return new Promise<Response>(() => {});
        if (url === "/api/v1/portfolios") return Promise.resolve(json([portfolio]));
        if (url === "/api/v1/portfolios/7") return Promise.resolve(json(portfolio));
        if (url.endsWith("/orders")) return Promise.resolve(json([]));
        return Promise.resolve(json({ as_of: null, points: [] }));
      }),
    );
    renderWithPortfolio(<DashboardPage />);
    const heading = await screen.findByRole("heading", { name: "Open positions" });
    const section = heading.closest(".space-y-2");
    if (!(section instanceof HTMLElement)) throw new Error("Open positions section not found");
    expect(within(section).getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/no holdings yet/i)).not.toBeInTheDocument();
  });
});
