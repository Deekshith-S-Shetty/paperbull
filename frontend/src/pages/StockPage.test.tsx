import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderApp } from "../test/renderApp";

vi.mock("lightweight-charts", () => {
  const series = { setData: vi.fn() };
  return {
    createChart: vi.fn(() => ({ addSeries: vi.fn(() => series), timeScale: () => ({ fitContent: vi.fn() }), remove: vi.fn() })),
    CandlestickSeries: "CandlestickSeries",
    HistogramSeries: "HistogramSeries",
  };
});

const me = () => ({ status: 200, body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" } });
const reliance = { id: 7, isin: "INE002A01018", symbol: "RELIANCE", name: "Reliance Industries Limited", series: "EQ", is_sme: false, is_t2t: false, in_equity_master: true, last_traded_on: "2026-09-11" };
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
  });
  afterEach(() => vi.useRealTimers());

  it("shows the header, last close, change and chart; changes range", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
      "GET /api/v1/instruments/7/candles?from=2021-09-15&to=2026-09-15": () => candles("2021-09-15"),
    });
    renderApp("/stocks/7");
    expect(await screen.findByRole("heading", { name: "RELIANCE" })).toBeInTheDocument();
    expect(screen.getByText("Reliance Industries Limited")).toBeInTheDocument();
    expect(await screen.findByText("₹1,257.50")).toBeInTheDocument();
    expect(screen.getByTestId("price-change")).toHaveTextContent("-16.50 (-1.30%)");
    expect(screen.getByTestId("price-chart")).toBeInTheDocument();
    expect(screen.queryByText("T2T")).not.toBeInTheDocument();

    await userEvent.setup().click(screen.getByRole("button", { name: "5Y" }));
    expect(screen.getByTestId("price-chart")).toBeInTheDocument();
    await waitFor(() =>
      expect(fetchFn.mock.calls.map(([url]) => url)).toContain("/api/v1/instruments/7/candles?from=2021-09-15&to=2026-09-15"),
    );
    expect(screen.getByRole("button", { name: "5Y" })).toHaveAttribute("aria-pressed", "true");
  });

  it("shows the API error for an unknown instrument", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/instruments/99": () => ({ status: 404, body: { error: { code: "instrument_not_found", message: "No instrument with id 99", request_id: "r" } } }),
      "GET /api/v1/instruments/99/candles?from=2025-09-15&to=2026-09-15": () => ({ status: 404, body: { error: { code: "instrument_not_found", message: "No instrument with id 99", request_id: "r" } } }),
    });
    renderApp("/stocks/99");
    expect(await screen.findByRole("alert")).toHaveTextContent("No instrument with id 99");
  });
});
