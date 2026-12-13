import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ArenaCurvesOut, ArenaRow } from "../api/types";
import { ArenaCurves } from "./ArenaCurves";

// Each `addSeries` call gets its own mock series object, keyed by the
// `title` it was given -- unlike `EquityCurve.test.tsx`'s fixed pair, this
// component can mount a variable number of series, one per entrant plus
// Nifty 50, so the mock has to support an arbitrary count rather than two
// named slots.
const chart = vi.hoisted(() => {
  const byTitle = new Map<string, { setData: (...args: unknown[]) => void; applyOptions: (...args: unknown[]) => void }>();
  const api = {
    addSeries: vi.fn((_kind: string, options?: { title?: string }) => {
      const series = { setData: vi.fn(), applyOptions: vi.fn() };
      byTitle.set(options?.title ?? "", series);
      return series;
    }),
    removeSeries: vi.fn(),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  };
  return { api, byTitle };
});

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => chart.api),
  LineSeries: "LineSeries",
}));

afterEach(() => {
  vi.clearAllMocks();
  chart.byTitle.clear();
});

function curves(overrides: Partial<ArenaCurvesOut> = {}): ArenaCurvesOut {
  return {
    base_date: "2022-01-03",
    series: [
      { code: "alpha", points: [{ date: "2022-01-03", value: "100.0000" }, { date: "2022-01-04", value: "101.5000" }] },
      { code: "beta", points: [{ date: "2022-01-03", value: "100.0000" }, { date: "2022-01-04", value: "98.2000" }] },
    ],
    benchmark: [{ date: "2022-01-03", value: "100.0000" }, { date: "2022-01-04", value: "100.8000" }],
    ...overrides,
  };
}

const rows: ArenaRow[] = [
  { code: "alpha", name: "Alpha Strategy", horizon: "positional", is_benchmark: false, rank: 1, cagr: "0.1", return_since_launch: null, max_drawdown: "0.1", recovery_days: null, recovered: true, volatility: "0.1", sharpe: "0.1", turnover: "0.1", cost_drag: "0.01", trades: 1, constraint_met: true, is_champion: false, champion_since: null, holds_cash: false, live_months: 0 },
  { code: "beta", name: "Beta Strategy", horizon: "positional", is_benchmark: false, rank: 2, cagr: "0.05", return_since_launch: null, max_drawdown: "0.1", recovery_days: null, recovered: true, volatility: "0.1", sharpe: "0.1", turnover: "0.1", cost_drag: "0.01", trades: 1, constraint_met: true, is_champion: false, champion_since: null, holds_cash: false, live_months: 0 },
];

describe("ArenaCurves", () => {
  it("draws one line per entrant plus Nifty 50, from the server's already-indexed figures", () => {
    render(<ArenaCurves curves={curves()} rows={rows} />);

    const alpha = chart.byTitle.get("Alpha Strategy");
    const beta = chart.byTitle.get("Beta Strategy");
    const benchmark = chart.byTitle.get("Nifty 50");
    expect(alpha?.setData).toHaveBeenCalledWith([
      { time: "2022-01-03", value: 100 },
      { time: "2022-01-04", value: 101.5 },
    ]);
    expect(beta?.setData).toHaveBeenCalledWith([
      { time: "2022-01-03", value: 100 },
      { time: "2022-01-04", value: 98.2 },
    ]);
    expect(benchmark?.setData).toHaveBeenCalledWith([
      { time: "2022-01-03", value: 100 },
      { time: "2022-01-04", value: 100.8 },
    ]);
  });

  it("names the base date the server shared across every curve", () => {
    render(<ArenaCurves curves={curves()} rows={rows} />);
    expect(screen.getByTestId("arena-curves-base")).toHaveTextContent("Indexed to 2022-01-03 = 100");
  });

  it("hides a series via the legend toggle without touching any other series", () => {
    render(<ArenaCurves curves={curves()} rows={rows} />);
    const alpha = chart.byTitle.get("Alpha Strategy")!;
    const beta = chart.byTitle.get("Beta Strategy")!;

    fireEvent.click(screen.getByRole("button", { name: "Alpha Strategy" }));

    expect(alpha.applyOptions).toHaveBeenLastCalledWith({ visible: false });
    expect(beta.applyOptions).toHaveBeenLastCalledWith({ visible: true });
  });

  it("says so plainly when there are no curves to show", () => {
    render(<ArenaCurves curves={{ base_date: null, series: [], benchmark: [] }} rows={[]} />);
    expect(screen.getByText(/no curves/i)).toBeInTheDocument();
  });

  it("cleans up the chart on unmount", () => {
    const { unmount } = render(<ArenaCurves curves={curves()} rows={rows} />);
    unmount();
    expect(chart.api.remove).toHaveBeenCalled();
  });
});
