import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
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

const preview = {
  reference_price: "1250.0000",
  estimated_price: "1250.6500",
  slippage_pct: "0.0510",
  charges: { stt: "125.07", exchange_txn: "3.71", ipft: "0.13", sebi: "0.13", stamp_duty: "18.76", gst: "0.71", dp: "0.00", brokerage: "0.00" },
  charges_total: "148.51",
  cash_required: "125838.84",
  available_cash: "1000000.00",
  holding_qty: "0.00000000",
  data_quality: "live",
  market_open: true,
  fills_now: true,
  warnings: [],
};

function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "POST /api/v1/orders/preview": () => ({ status: 200, body: preview }),
    ...overrides,
  });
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

  it("shows the charge breakdown from the server, component by component", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹148.51")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /charges/i }));
    expect(screen.getByText("₹125.07")).toBeInTheDocument(); // STT
    expect(screen.getByText("₹18.76")).toBeInTheDocument(); // stamp duty
  });

  it("says the order will fill now while the market is open", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText(/fill now/i)).toBeInTheDocument());
  });

  it("warns that the order will sit pending when the market is closed", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: {
          ...preview,
          market_open: false,
          fills_now: false,
          warnings: ["The market is closed -- this order will stay pending until the next session opens."],
        },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText(/stay pending/i)).toBeInTheDocument());
  });

  it("shows a rejection in place of a total and refuses to place", async () => {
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
    expect(screen.getByRole("button", { name: /place order/i })).toBeDisabled();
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
      expect(call).toBeTruthy();
      expect(JSON.parse(String((call![1] as RequestInit).body))).toEqual({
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

  it("confirms a fill with the price it got", async () => {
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
  });

  it("requires a limit price for a limit order", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.selectOptions(screen.getByLabelText(/order type/i), "limit");
    expect(screen.getByLabelText(/limit price/i)).toBeRequired();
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
});
