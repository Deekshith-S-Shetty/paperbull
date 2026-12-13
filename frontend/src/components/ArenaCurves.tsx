import { LineSeries, createChart, type IChartApi, type ISeriesApi } from "lightweight-charts";
import { useEffect, useMemo, useRef, useState } from "react";
import type { ArenaCurvePoint, ArenaCurvesOut, ArenaRow } from "../api/types";

// Nifty 50 keeps `EquityCurve.tsx`'s own muted benchmark color, so a reader
// who has already learned "grey means the index" on the Dashboard/Portfolio
// screens reads it the same way here.
const BENCHMARK_COLOR = "#94a3b8";
const BENCHMARK_CODE = "__nifty50_bh__";

// A small, hand-picked, fixed-order palette for up to seven entrants (§5.7
// names seven) -- assigned by each series' position in the server's own
// `curves.series` array, never re-ordered or re-picked per request, so one
// entrant does not change color from one toggle to the next just because
// the set of rows around it changed. Red and the emerald/rose pair are
// avoided deliberately: this app already uses rose/emerald for "lost
// money"/"made money" (`lib/money.ts`'s `formatSignedMoney`), and reusing
// either here would make an entrant's *line color* look like a verdict on
// its performance rather than just a name.
const PALETTE = ["#2563eb", "#d97706", "#7c3aed", "#db2777", "#0891b2", "#4f46e5", "#0d9488"];

type PlottedPoint = { time: string; value: number };

// Every `value` is the server's own base-100 indexed figure (`CurvePointOut.
// value`, already divided by the shared base date server-side -- T8-R9).
// `Number()` is for the chart library's sake only, never arithmetic that
// reshapes, scales or combines the figure -- the same precedent
// `EquityCurve.tsx`'s `toPortfolioSeries` sets for `SnapshotPointOut.indexed`.
function toPoints(points: ArenaCurvePoint[]): PlottedPoint[] {
  return points.map((p) => ({ time: p.date, value: Number(p.value) }));
}

type Entry = {
  code: string;
  label: string;
  color: string;
  points: PlottedPoint[];
};

function buildEntries(curves: ArenaCurvesOut, nameByCode: Map<string, string>): Entry[] {
  const entries: Entry[] = curves.series.map((series, i) => ({
    code: series.code,
    label: nameByCode.get(series.code) ?? series.code,
    color: PALETTE[i % PALETTE.length],
    points: toPoints(series.points),
  }));
  if (curves.benchmark.length > 0) {
    entries.push({
      code: BENCHMARK_CODE,
      label: "Nifty 50",
      color: BENCHMARK_COLOR,
      points: toPoints(curves.benchmark),
    });
  }
  return entries;
}

export function ArenaCurves({ curves, rows }: { curves: ArenaCurvesOut; rows: ArenaRow[] }) {
  const container = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<Map<string, ISeriesApi<"Line">>>(new Map());
  const [hidden, setHidden] = useState<Set<string>>(new Set());

  // Mounted unconditionally (see the always-rendered container div below),
  // same reasoning as `EquityCurve.tsx`: this must run once regardless of
  // which state this component happens to render into first.
  useEffect(() => {
    if (!container.current) return;
    const chart = createChart(container.current, {
      autoSize: true,
      layout: { background: { color: "#ffffff" }, textColor: "#334155" },
      grid: { vertLines: { color: "#f1f5f9" }, horzLines: { color: "#f1f5f9" } },
      rightPriceScale: { borderVisible: false },
      leftPriceScale: { visible: false },
      timeScale: { borderVisible: false },
    });
    chartRef.current = chart;
    return () => {
      chart.remove();
      chartRef.current = null;
      seriesRef.current = new Map();
    };
  }, []);

  const nameByCode = useMemo(() => new Map(rows.map((r) => [r.code, r.name])), [rows]);
  const entries = useMemo(() => buildEntries(curves, nameByCode), [curves, nameByCode]);

  // The *set* of entrants changes with the horizon/ranking/mode toggles (a
  // different ranking can have a different champion, and live mode may have
  // fewer launched portfolios than there are entrants) -- unlike
  // `EquityCurve.tsx`'s fixed pair of series, so series are added or removed
  // here rather than created once.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const next = new Set(entries.map((e) => e.code));
    for (const [code, series] of seriesRef.current) {
      if (!next.has(code)) {
        chart.removeSeries(series);
        seriesRef.current.delete(code);
      }
    }
    for (const entry of entries) {
      let series = seriesRef.current.get(entry.code);
      if (!series) {
        series = chart.addSeries(LineSeries, {
          color: entry.color,
          lineWidth: 2,
          priceScaleId: "right",
          title: entry.label,
        });
        seriesRef.current.set(entry.code, series);
      }
      series.applyOptions({ visible: !hidden.has(entry.code) });
      series.setData(entry.points);
    }
    chart.timeScale().fitContent();
  }, [entries, hidden]);

  function toggle(code: string): void {
    setHidden((prev) => {
      const next = new Set(prev);
      if (next.has(code)) next.delete(code);
      else next.add(code);
      return next;
    });
  }

  const baseLabel = curves.base_date;

  if (entries.length === 0) {
    return <p className="text-slate-500">No curves to show yet.</p>;
  }

  return (
    <section className="space-y-2">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        {entries.map((entry) => {
          const isHidden = hidden.has(entry.code);
          return (
            <button
              key={entry.code}
              type="button"
              onClick={() => toggle(entry.code)}
              aria-pressed={!isHidden}
              className={`flex items-center gap-1.5 rounded px-1.5 py-0.5 ${isHidden ? "opacity-40" : ""}`}
            >
              <span aria-hidden className="inline-block h-2 w-2 rounded-full" style={{ background: entry.color }} />
              {entry.label}
            </button>
          );
        })}
        {baseLabel && (
          <span className="text-slate-500" data-testid="arena-curves-base">
            Indexed to {baseLabel} = 100
          </span>
        )}
      </div>
      <div ref={container} data-testid="arena-curves" className="h-[360px] w-full" />
    </section>
  );
}
