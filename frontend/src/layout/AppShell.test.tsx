import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderApp } from "../test/renderApp";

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
const noMood = () => ({ status: 200, body: { as_of: null, points: [] } });

// AppShell now also mounts PortfolioProvider, which fetches the portfolio
// list for the switcher in the header; every full-app render needs this
// mocked too, same reason as noFeed/noMood above.
const onePortfolio = () => ({
  status: 200,
  body: [
    {
      id: 1,
      name: "Practice",
      kind: "user",
      status: "active",
      starting_capital: "1000000.00",
      cash: "1000000.00",
      created_at: "2026-09-30T10:00:00Z",
    },
  ],
});

describe("app shell", () => {
  it("shows sidebar navigation and the signed-in email", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/market/mood": noMood,
      "GET /api/v1/portfolios": onePortfolio,
    });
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
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/market/mood": noMood,
      "GET /api/v1/portfolios": onePortfolio,
    });
    renderApp("/");
    await userEvent.setup().click(await screen.findByRole("link", { name: "Track record" }));
    expect(await screen.findByRole("heading", { name: "Track record" })).toBeInTheDocument();
    expect(screen.getByText(/milestone M3/)).toBeInTheDocument();
  });

  it("logs out with the CSRF token and returns to login", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/market/mood": noMood,
      "GET /api/v1/portfolios": onePortfolio,
      "POST /api/v1/auth/logout": () => ({ status: 204 }),
    });
    renderApp("/");
    await userEvent.setup().click(await screen.findByRole("button", { name: "Log out" }));
    expect(await screen.findByRole("heading", { name: "Log in to PaperBull" })).toBeInTheDocument();
    const logoutCall = fetchFn.mock.calls.find(([url]) => url === "/api/v1/auth/logout");
    expect((logoutCall?.[1]?.headers as Record<string, string>)["X-CSRF-Token"]).toBe("csrf-123");
  });

  // The screen existing is not the same as the screen being reachable: the
  // watchlist route sat on ComingSoonPage after the page itself was built, so
  // every WatchlistPage test passed while /watchlist still said "coming soon".
  // This asserts the route resolves to the real thing, and that the
  // placeholder is gone rather than merely out of view.
  it("serves the real watchlist at /watchlist, not a placeholder", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": noFeed,
      "GET /api/v1/market/mood": noMood,
      "GET /api/v1/portfolios": onePortfolio,
      "GET /api/v1/watchlist": () => ({ status: 200, body: [] }),
    });
    renderApp("/watchlist");
    expect(await screen.findByText(/nothing on your watchlist/i)).toBeInTheDocument();
    expect(screen.queryByText(/coming soon|milestone M2/i)).not.toBeInTheDocument();
  });

  it("warns when the Upstox token is about to expire", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/market/feed": () => ({
        status: 200,
        body: { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: "2026-10-01", upstox_token_days_left: 12 },
      }),
      "GET /api/v1/market/mood": noMood,
      "GET /api/v1/portfolios": onePortfolio,
    });
    renderApp("/");
    expect(await screen.findByRole("alert")).toHaveTextContent("expires in 12 days");
  });
});
