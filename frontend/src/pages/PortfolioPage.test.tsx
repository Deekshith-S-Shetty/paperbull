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

// A second, unrelated active portfolio. Without one, the context's own
// fallback ("the first active portfolio, else whatever exists") would land
// on the freshly created portfolio by coincidence whenever it is the only
// active one left -- masking a PortfolioPage that forgot to select it. With
// two active portfolios in play, landing on the right *one* is only possible
// if PortfolioPage's reset handler actually calls select(fresh.id).
const other = {
  id: 20,
  name: "Side",
  kind: "user",
  status: "active",
  starting_capital: "500000.00",
  cash: "500000.00",
  created_at: "2026-09-29T10:00:00Z",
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

  it("resets only after the confirmation is accepted, landing on the freshly created portfolio", async () => {
    mockWebSocket();
    const fresh = { ...portfolio, id: 8, cash: "1000000.00" };
    // Starts with two active portfolios (7 and 20). A real reset leaves 20
    // untouched, archives 7 in place, and adds 8 -- exactly what
    // list_portfolios would report afterwards.
    let list: unknown[] = [portfolio, other];
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: list }),
      "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
      "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
      "GET /api/v1/portfolios/7/fills": () => ({ status: 200, body: [fill] }),
      "GET /api/v1/portfolios/8": () => ({ status: 200, body: fresh }),
      "GET /api/v1/portfolios/8/holdings": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/8/fills": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/20": () => ({ status: 200, body: other }),
      "GET /api/v1/portfolios/20/holdings": () => ({ status: 200, body: [] }),
      "GET /api/v1/portfolios/20/fills": () => ({ status: 200, body: [] }),
      "POST /api/v1/portfolios/7/reset": () => {
        // "Side" (20) is deliberately listed before the fresh portfolio (8):
        // a page that merely fell back to "the first active portfolio"
        // instead of selecting the new one by id would land on 20, not 8.
        list = [{ ...portfolio, status: "archived" }, other, fresh];
        return { status: 201, body: fresh };
      },
    });
    renderWithPortfolio(<PortfolioPage />);
    await screen.findByRole("link", { name: "RELIANCE" }); // starts on portfolio 7
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/v1/portfolios/7/reset", expect.anything()),
    );
    // Specifically the new portfolio's own detail endpoint: not staying on
    // the now-archived 7, and not sliding onto the other pre-existing active
    // portfolio (20) either.
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/v1/portfolios/8", expect.anything()),
    );
    // Fresh portfolio has no holdings, so Total value and Cash both read
    // ₹10,00,000.00 -- hence AllBy, not a single unique match.
    await waitFor(() => expect(screen.getAllByText("₹10,00,000.00").length).toBeGreaterThan(0));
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
