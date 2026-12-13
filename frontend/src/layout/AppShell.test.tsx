import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Handler } from "../test/fetchMock";
import { mockFetch } from "../test/fetchMock";
import { renderApp } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";

// The Dashboard and Portfolio screens both mount <EquityCurve/> now (Task
// 11), which calls the real lightweight-charts under jsdom -- a jsdom with no
// canvas or matchMedia, which the real module needs. Same mock shape as
// StockPage.test.tsx, which hit this first for PriceChart.
vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => ({
    addSeries: vi.fn(() => ({ setData: vi.fn() })),
    timeScale: () => ({ fitContent: vi.fn() }),
    remove: vi.fn(),
  })),
  LineSeries: "LineSeries",
}));

const me = () => ({
  status: 200,
  body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf-123" },
});

// AppShell renders TokenBanner (GET /market/feed) and the Dashboard renders
// MarketMood (GET /market/mood) on every route, so every full-app render
// needs both mocked even when a test isn't exercising either feature.
const noFeed = () => ({
  status: 200,
  body: { state: "off", source: "", mode: null, since: null, detail: "", market_open: null, delayed: true, upstox_token_expires_on: null, upstox_token_days_left: null },
});
const noMood = () => ({ status: 200, body: { as_of: null, points: [], score: null } });

const portfolio = {
  id: 1,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "1000000.00",
  created_at: "2026-09-30T10:00:00Z",
};

// AppShell now also mounts PortfolioProvider, which fetches the portfolio
// list for the switcher in the header; every full-app render needs this
// mocked too, same reason as noFeed/noMood above.
const onePortfolio = () => ({ status: 200, body: [portfolio] });

// And having a portfolio *selected* is what activates the three
// portfolio-scoped queries the Dashboard runs. Leaving those unmocked made
// every one of them throw "Unmocked fetch" and render its own role="alert", so
// a singular `findByRole("alert")` anywhere in this file passed only by
// resolving one scheduler turn before the three extra alerts landed. Mocking
// them means the settled DOM contains exactly the alert a test is about.
const dashboard: Record<string, Handler> = {
  "GET /api/v1/portfolios/1": () => ({ status: 200, body: portfolio }),
  "GET /api/v1/portfolios/1/holdings": () => ({ status: 200, body: [] }),
  "GET /api/v1/portfolios/1/orders": () => ({ status: 200, body: [] }),
  // Both Dashboard and Portfolio now mount <EquityCurve/>, which fetches this
  // too -- same "leaving a portfolio-scoped query unmocked throws and adds an
  // extra alert" reasoning the comment above already gives for the other three.
  "GET /api/v1/portfolios/1/snapshots": () => ({ status: 200, body: { points: [], benchmark: [] } }),
};

function shellRoutes(overrides: Record<string, Handler> = {}) {
  return mockFetch({
    "GET /api/v1/auth/me": me,
    "GET /api/v1/market/feed": noFeed,
    "GET /api/v1/market/mood": noMood,
    "GET /api/v1/portfolios": onePortfolio,
    ...dashboard,
    ...overrides,
  });
}

// An empty holdings list means HoldingsTable never subscribes to ticks
// (useLiveTicks returns before constructing a socket for an empty id list), but
// the Portfolio and Stock routes below do render tables that can, and
// src/test/setup.ts installs a throwing WebSocket between tests so a forgotten
// mock fails loudly rather than opening a real connection.
afterEach(() => vi.unstubAllGlobals());

describe("app shell", () => {
  it("shows sidebar navigation and the signed-in email", async () => {
    shellRoutes();
    renderApp("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    for (const label of [
      "Dashboard",
      "Recommendations",
      "Portfolio",
      "Orders",
      "Watchlist",
      "Track record",
      "System status",
    ]) {
      expect(within(nav).getByRole("link", { name: label })).toBeInTheDocument();
    }
    expect(screen.getByText("a@example.com")).toBeInTheDocument();
  });

  it("navigates to a later-milestone page", async () => {
    // Track record stopped being one of these at M3e Task 9 -- Recommendations
    // (M3d) is the page still sitting on ComingSoonPage.
    shellRoutes();
    renderApp("/");
    await userEvent.setup().click(await screen.findByRole("link", { name: "Recommendations" }));
    expect(await screen.findByRole("heading", { name: "Recommendations" })).toBeInTheDocument();
    expect(screen.getByText(/milestone M3/)).toBeInTheDocument();
  });

  it("logs out with the CSRF token and returns to login", async () => {
    const fetchFn = shellRoutes({ "POST /api/v1/auth/logout": () => ({ status: 204 }) });
    renderApp("/");
    await userEvent.setup().click(await screen.findByRole("button", { name: "Log out" }));
    expect(await screen.findByRole("heading", { name: "Log in to PaperBull" })).toBeInTheDocument();
    const logoutCall = fetchFn.mock.calls.find(([url]) => url === "/api/v1/auth/logout");
    expect((logoutCall?.[1]?.headers as Record<string, string>)["X-CSRF-Token"]).toBe("csrf-123");
  });

  // The screen existing is not the same as the screen being reachable: the
  // watchlist route sat on ComingSoonPage after the page itself was built, so
  // every WatchlistPage test passed while /watchlist still said "coming soon".
  // These assert each route resolves to the real thing, and that the
  // placeholder is gone rather than merely out of view. All three routes, not
  // just the watchlist: reverting App.tsx's `portfolio` and `orders` elements to
  // ComingSoonPage left the whole vitest suite green, and the fast gate is the
  // one the lesson was written for.
  it("serves the real watchlist at /watchlist, not a placeholder", async () => {
    shellRoutes({ "GET /api/v1/watchlist": () => ({ status: 200, body: [] }) });
    renderApp("/watchlist");
    expect(await screen.findByText(/nothing on your watchlist/i)).toBeInTheDocument();
    expect(screen.queryByText(/coming soon|this page is built in milestone/i)).not.toBeInTheDocument();
  });

  it("serves the real portfolio screen at /portfolio, not a placeholder", async () => {
    mockWebSocket();
    shellRoutes({ "GET /api/v1/portfolios/1/fills": () => ({ status: 200, body: [] }) });
    renderApp("/portfolio");
    // The portfolio's own name as the heading, plus the two sections only
    // PortfolioPage renders -- ComingSoonPage would show "Portfolio" from the
    // route's own title prop, so the heading alone is not discriminating.
    expect(await screen.findByRole("heading", { name: "Practice" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Holdings" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Fills" })).toBeInTheDocument();
    expect(screen.queryByText(/this page is built in milestone/i)).not.toBeInTheDocument();
  });

  it("serves the real orders screen at /orders, not a placeholder", async () => {
    // OrdersPage now calls useLiveOrders, which opens a WebSocket once a
    // portfolio is selected -- same reasoning as the /portfolio case above.
    mockWebSocket();
    shellRoutes();
    renderApp("/orders");
    // The status tabs: ComingSoonPage would render the "Orders" heading too,
    // from the route's own title prop, so this waits on something only the real
    // screen has.
    expect(await screen.findByRole("button", { name: "Pending" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Orders" })).toBeInTheDocument();
    expect(screen.queryByText(/this page is built in milestone/i)).not.toBeInTheDocument();
  });

  it("serves the real Arena leaderboard at /track-record, not a placeholder", async () => {
    shellRoutes({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({
        status: 200,
        body: {
          mode: "backtest",
          ranking: "default",
          window: { kind: "oos", start: "2022-01-03", end: "2026-12-01" },
          rows: [],
          curves: { base_date: null, series: [], benchmark: [] },
          extended: { window: { kind: "extended", start: "2018-01-01", end: "2021-12-31" }, rows: [] },
        },
      }),
    });
    renderApp("/track-record");
    // The tab bar and the toggles: ComingSoonPage would show the "Track
    // record" heading too, from the route's own title prop, so this waits on
    // something only the real screen has.
    expect(await screen.findByRole("tab", { name: "Arena leaderboard" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Max-return" })).toBeInTheDocument();
    expect(screen.queryByText(/this page is built in milestone/i)).not.toBeInTheDocument();
  });

  it("warns when the Upstox token is about to expire", async () => {
    shellRoutes({
      "GET /api/v1/market/feed": () => ({
        status: 200,
        body: { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: "2026-10-01", upstox_token_days_left: 12 },
      }),
    });
    renderApp("/");
    // Waits for the Dashboard's own queries to have settled before counting:
    // "exactly one alert" asserted any earlier is true only because nothing
    // else has arrived yet, which is precisely the race this fixture change
    // exists to close.
    expect(await screen.findByText(/no holdings yet/i)).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent("expires in 12 days");
  });
});
