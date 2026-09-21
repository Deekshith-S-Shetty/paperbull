import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { MarketMood } from "./MarketMood";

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
    expect(screen.getByTestId("mood-india_vix")).toHaveTextContent("-3.10%");
  });

  it("stays quiet when there is no data", async () => {
    mockFetch({ "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }) });
    const { container } = renderWithProviders(<MarketMood />);
    await screen.findByText("Market mood");
    expect(container).toHaveTextContent("No market data yet");
  });
});
