import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PriceChart, toChartData } from "./PriceChart";

const chart = vi.hoisted(() => {
  const price = { setData: vi.fn() };
  const volume = { setData: vi.fn() };
  const api = {
    addSeries: vi.fn((kind: string) => (kind === "CandlestickSeries" ? price : volume)),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  };
  return { api, price, volume };
});

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => chart.api),
  CandlestickSeries: "CandlestickSeries",
  HistogramSeries: "HistogramSeries",
}));

const candles = [
  { trade_date: "2026-09-09", open: "1283.5000", high: "1294.7000", low: "1277.2000", close: "1279.0000", volume: 12152819, delivery_pct: null },
  { trade_date: "2026-09-10", open: "1278.5000", high: "1285.3000", low: "1266.3000", close: "1274.0000", volume: 9296079, delivery_pct: null },
];

describe("PriceChart", () => {
  it("converts API candles to numbers", () => {
    expect(toChartData(candles)[0]).toEqual({ time: "2026-09-09", open: 1283.5, high: 1294.7, low: 1277.2, close: 1279, volume: 12152819 });
  });

  it("feeds price and volume series and cleans up", () => {
    const { unmount, getByTestId } = render(<PriceChart candles={toChartData(candles)} />);
    expect(getByTestId("price-chart")).toBeInTheDocument();
    expect(chart.price.setData).toHaveBeenCalledWith([
      { time: "2026-09-09", open: 1283.5, high: 1294.7, low: 1277.2, close: 1279 },
      { time: "2026-09-10", open: 1278.5, high: 1285.3, low: 1266.3, close: 1274 },
    ]);
    expect(chart.volume.setData.mock.calls[0][0][0]).toEqual({ time: "2026-09-09", value: 12152819, color: "#fca5a5" });
    unmount();
    expect(chart.api.remove).toHaveBeenCalled();
  });
});
