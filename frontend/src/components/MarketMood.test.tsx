import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { MarketMood } from "./MarketMood";

afterEach(() => vi.unstubAllGlobals());

describe("MarketMood", () => {
  it("renders the latest points with direction", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [
            { key: "index:nifty_50", label: "Nifty 50", value: "23358.900000", change_pct: "0.45", trade_date: "2026-09-11" },
            { key: "india_vix", label: "India VIX", value: "12.290000", change_pct: "-3.10", trade_date: "2026-09-11" },
          ],
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    const nifty = await screen.findByTestId("mood-index:nifty_50");
    expect(nifty).toHaveTextContent("Nifty 50");
    expect(nifty).toHaveTextContent("23,358.90");
    expect(nifty).toHaveTextContent("+0.45%");
    // U+2212 and not a hyphen, the same minus every other fall in the app
    // uses -- this component is rendered directly above the Dashboard tiles.
    expect(screen.getByTestId("mood-india_vix")).toHaveTextContent("−3.10%");
  });

  it("stays quiet when there is no data", async () => {
    mockFetch({ "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }) });
    renderWithProviders(<MarketMood />);
    // Waited for, not asserted after the heading: the heading is in the very
    // first synchronous render, so `findByText("Market mood")` resolves before
    // the mood request has settled and whatever follows it races. That race was
    // invisible while an unresolved query rendered the empty state anyway.
    expect(await screen.findByText(/no market data yet/i)).toBeInTheDocument();
  });

  it("does not claim the daily jobs have not run while the request is still in flight", async () => {
    // A request that never resolves -- mockFetch's handlers are synchronous, so
    // this stubs fetch directly. "The daily jobs have not run" is a statement
    // about the server, and an unanswered request is not evidence for it.
    vi.stubGlobal("fetch", vi.fn((): Promise<Response> => new Promise(() => {})));
    renderWithProviders(<MarketMood />);
    expect(await screen.findByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/daily jobs have not run/i)).not.toBeInTheDocument();
  });

  it("does not claim the daily jobs have not run when the request failed", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Market mood is unavailable" } },
      }),
    });
    renderWithProviders(<MarketMood />);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(/market mood is unavailable/i),
    );
    expect(screen.queryByText(/daily jobs have not run/i)).not.toBeInTheDocument();
  });
});
