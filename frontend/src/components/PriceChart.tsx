import { CandlestickSeries, HistogramSeries, createChart, type IChartApi, type ISeriesApi } from "lightweight-charts";
import { useEffect, useRef } from "react";
import type { CandleOut } from "../api/types";

export interface ChartCandle {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

const UP = "#059669";
const DOWN = "#dc2626";

export function toChartData(candles: CandleOut[]): ChartCandle[] {
  return candles.map((c) => ({
    time: c.trade_date,
    open: Number(c.open),
    high: Number(c.high),
    low: Number(c.low),
    close: Number(c.close),
    volume: c.volume,
  }));
}

export function PriceChart({ candles }: { candles: ChartCandle[] }) {
  const container = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const priceRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeRef = useRef<ISeriesApi<"Histogram"> | null>(null);

  useEffect(() => {
    if (!container.current) return;
    const chart = createChart(container.current, {
      autoSize: true,
      layout: { background: { color: "#ffffff" }, textColor: "#334155" },
      grid: { vertLines: { color: "#f1f5f9" }, horzLines: { color: "#f1f5f9" } },
      rightPriceScale: { borderVisible: false },
      timeScale: { borderVisible: false },
    });
    priceRef.current = chart.addSeries(CandlestickSeries, {
      upColor: UP,
      downColor: DOWN,
      borderVisible: false,
      wickUpColor: UP,
      wickDownColor: DOWN,
    });
    volumeRef.current = chart.addSeries(HistogramSeries, { priceFormat: { type: "volume" } }, 1);
    chartRef.current = chart;
    return () => {
      chart.remove();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    priceRef.current?.setData(candles.map(({ time, open, high, low, close }) => ({ time, open, high, low, close })));
    volumeRef.current?.setData(
      candles.map((c) => ({ time: c.time, value: c.volume, color: c.close >= c.open ? "#6ee7b7" : "#fca5a5" })),
    );
    chartRef.current?.timeScale().fitContent();
  }, [candles]);

  return <div ref={container} data-testid="price-chart" className="h-[420px] w-full" />;
}
