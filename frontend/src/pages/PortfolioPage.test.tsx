import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { mockWebSocket } from "../test/socketMock";
import { PortfolioPage } from "./PortfolioPage";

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
  opened_at: "2026-09-30T04:05:00Z",
};

const fill = {
  order_id: 11,
  qty: "10.00000000",
  price: "1250.6500",
  charges: { stt: "12.51", exchange_txn: "0.37", gst: "0.07", stamp_duty: "1.88", dp: "0.00" },
  charges_total: "14.83",
  data_quality: "live",
  filled_at: "2026-09-30T04:05:00Z",
};

function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
    "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
    "GET /api/v1/portfolios/7/fills": () => ({ status: 200, body: [fill] }),
    ...overrides,
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("PortfolioPage", () => {
  it("shows cash as the API reports it", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument());
  });

  it("totals the portfolio as cash plus the market value of what is held", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    // 987,340.86 + 13,000.00
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
  });

  it("lists the holdings", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("shows each fill's charges", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("₹14.83")).toBeInTheDocument());
  });

  // A suspended instrument with no print at all is the one case this still
  // happens, now that the backend falls back to the last daily close whenever
  // the market is shut -- rare enough that nobody would notice a regression
  // that quietly started treating a missing price as zero. Pinned here at the
  // page level (lib/valuation.test.ts pins the arithmetic itself).
  it("excludes an unpriced holding from the total and says how many are unpriced", async () => {
    mockWebSocket();
    const unpriced = {
      ...holding,
      instrument_id: 8,
      symbol: "SUSPENDED",
      last_price: null,
      market_value: null,
      unrealised_pnl: null,
      data_quality: null,
      realised_pnl: "15.00",
    };
    routes({
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding, unpriced] }),
    });
    renderWithPortfolio(<PortfolioPage />);
    // Same total as with the priced holding alone: the unpriced one adds nothing.
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
    expect(screen.getByText(/1 position has no known price/i)).toBeInTheDocument();
    // Its booked realised P&L is still counted even though it has no price --
    // shown both in the summary total and in its own row of the holdings table.
    expect(screen.getAllByText("+₹15.00").length).toBeGreaterThan(0);
  });

  it("asks before resetting and says what reset does", async () => {
    mockWebSocket();
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    expect(screen.getByText(/archived/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^reset portfolio$/i })).toBeInTheDocument();
  });

  it("resets only after the confirmation is accepted", async () => {
    mockWebSocket();
    const fetchMock = routes({
      "POST /api/v1/portfolios/7/reset": () => ({
        status: 201,
        body: { ...portfolio, id: 8, cash: "1000000.00" },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/v1/portfolios/7/reset", expect.anything()),
    );
  });

  it("surfaces a refused reset rather than failing silently", async () => {
    mockWebSocket();
    routes({
      "POST /api/v1/portfolios/7/reset": () => ({
        status: 409,
        body: {
          error: { code: "portfolio_already_archived", message: "This portfolio is already archived" },
        },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/already archived/i));
  });
});
