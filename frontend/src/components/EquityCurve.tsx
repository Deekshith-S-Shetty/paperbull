import { useQuery } from "@tanstack/react-query";
import { LineSeries, createChart, type IChartApi, type ISeriesApi } from "lightweight-charts";
import { useEffect, useMemo, useRef } from "react";
import { tradingApi } from "../api/trading";
import type { BenchmarkPoint, SnapshotPoint } from "../api/types";
import { formatMoney } from "../lib/money";

// The brand accent used for links elsewhere ("View portfolio"), not the
// gain/loss green PriceChart uses -- this line is "us", drawn whether the
// day was up or down, so it must not borrow a color that means "up" there.
const PORTFOLIO_COLOR = "#047857";
// A neutral, muted comparison line -- the benchmark is backdrop, not signal.
const BENCHMARK_COLOR = "#94a3b8";

type ValuePoint = { time: string; value: number };
type GapPoint = { time: string };

// Plots `indexed` (base 100), not `total_value` (raw rupees) -- Task 10b.
// The two series share one price scale *and* one base date, which the
// server picks and names in `base_date` (see `baseLabel` below). Reads
// straight off the server's string with `Number()` for the chart's sake,
// never arithmetic that combines, scales or reshapes it -- the server
// already finished that division (Global Constraints forbid doing it
// here). `indexed` is `null` only when the portfolio's value on the base
// date is zero, making every ratio in the series undefined (see
// `_on_base`); that comes through as a whitespace point, not a fabricated
// zero, matching how a benchmark gap is already drawn below.
export function toPortfolioSeries(points: SnapshotPoint[]): (ValuePoint | GapPoint)[] {
  return points.map((p) =>
    p.indexed === null ? { time: p.date } : { time: p.date, value: Number(p.indexed) },
  );
}

// The server omits a day with no index level rather than send a zero or
// carry the previous day's value forward (Task 7) -- deliberately, so a
// data outage never reads as a crash. A date inside the benchmark's own
// [first, last] range that is missing from it is a true hole and becomes a
// whitespace point, which is how lightweight-charts is told to break the
// line rather than draw a straight segment across the missing day as if it
// were an ordinary move. Dates outside that range are left alone entirely:
// the index's history reaching further back than the portfolio's is real
// and drawn as-is, not a hole inside either series, so no padding is
// invented before the benchmark's first real value.
export function toBenchmarkSeries(
  benchmark: BenchmarkPoint[],
  portfolioDates: string[],
): (ValuePoint | GapPoint)[] {
  if (benchmark.length === 0) return [];
  const values = new Map(benchmark.map((b) => [b.date, Number(b.indexed)]));
  const first = benchmark[0].date;
  const last = benchmark[benchmark.length - 1].date;
  const dates = Array.from(new Set([...portfolioDates, ...values.keys()])).sort();
  return dates
    .filter((d) => d >= first && d <= last)
    .map((d) => (values.has(d) ? { time: d, value: values.get(d)! } : { time: d }));
}

export function EquityCurve({ portfolioId }: { portfolioId: number }) {
  const snapshots = useQuery({
    queryKey: ["snapshots", portfolioId],
    queryFn: () => tradingApi.snapshots(portfolioId),
  });

  const container = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const portfolioRef = useRef<ISeriesApi<"Line"> | null>(null);
  const benchmarkRef = useRef<ISeriesApi<"Line"> | null>(null);

  // Mounted unconditionally (see the always-rendered container div below) so
  // this runs exactly once, on first mount, regardless of which state --
  // loading, empty, error, ready -- the component happens to render into.
  // Gating the container on a loading/empty branch instead would mean the
  // ref is still null the one time this effect ever fires.
  useEffect(() => {
    if (!container.current) return;
    const chart = createChart(container.current, {
      autoSize: true,
      layout: { background: { color: "#ffffff" }, textColor: "#334155" },
      grid: { vertLines: { color: "#f1f5f9" }, horzLines: { color: "#f1f5f9" } },
      rightPriceScale: { borderVisible: false },
      // Task 10b: no second axis. Both series are now base-100 figures on
      // the same scale (see `toPortfolioSeries`/`toBenchmarkSeries`), so a
      // left axis would sit empty -- two independent scales is exactly the
      // dual-axis treatment this task replaces, because it invites a reader
      // to compare two lines whose scales have nothing to do with each
      // other.
      leftPriceScale: { visible: false },
      timeScale: { borderVisible: false },
    });
    portfolioRef.current = chart.addSeries(LineSeries, {
      color: PORTFOLIO_COLOR,
      lineWidth: 2,
      priceScaleId: "right",
      title: "Portfolio",
    });
    benchmarkRef.current = chart.addSeries(LineSeries, {
      color: BENCHMARK_COLOR,
      lineWidth: 2,
      priceScaleId: "right",
      title: "Nifty 50",
    });
    chartRef.current = chart;
    return () => {
      chart.remove();
      chartRef.current = null;
    };
  }, []);

  const points = snapshots.data?.points ?? [];
  const benchmark = snapshots.data?.benchmark ?? [];
  const portfolioSeries = useMemo(() => toPortfolioSeries(points), [points]);
  const benchmarkSeries = useMemo(
    () => toBenchmarkSeries(benchmark, points.map((p) => p.date)),
    [benchmark, points],
  );

  useEffect(() => {
    portfolioRef.current?.setData(portfolioSeries);
    benchmarkRef.current?.setData(benchmarkSeries);
    chartRef.current?.timeScale().fitContent();
  }, [portfolioSeries, benchmarkSeries]);

  const latestPortfolio = points.length > 0 ? points[points.length - 1] : null;
  const latestBenchmark = benchmark.length > 0 ? benchmark[benchmark.length - 1] : null;

  // Both `indexed` series read exactly 100 on this one date, and saying so
  // is the whole reason the server sends it: 100 is not a universal figure,
  // and a reader who assumes it is reads a gap between the two lines as
  // larger than it is. Pure formatting of a date string the server chose --
  // no arithmetic on a money figure, which this side must never do.
  const baseLabel = snapshots.data?.base_date ?? null;

  let message: { text: string; isError: boolean } | null = null;
  if (snapshots.isError) {
    message = { text: snapshots.error.message, isError: true };
  } else if (!snapshots.data) {
    message = { text: "Loading…", isError: false };
  } else if (points.length === 0) {
    // A brand-new portfolio has no snapshots at all -- an empty chart reads
    // as broken, so this says plainly why there is nothing to draw yet,
    // rather than drawing nothing and leaving the reader to guess.
    message = {
      text: "The equity curve begins once the first snapshot is recorded — the nightly job runs at 18:45 IST.",
      isError: false,
    };
  }

  return (
    <section className="space-y-2">
      {message && (
        <p role={message.isError ? "alert" : undefined} className={message.isError ? "text-rose-600" : "text-slate-500"}>
          {message.text}
        </p>
      )}
      {!message && (
        <div className="flex flex-wrap items-baseline gap-4 text-sm">
          <span className="flex items-center gap-1.5">
            <span aria-hidden className="inline-block h-2 w-2 rounded-full" style={{ background: PORTFOLIO_COLOR }} />
            Portfolio <strong>{latestPortfolio ? formatMoney(latestPortfolio.total_value) : null}</strong>
          </span>
          {latestBenchmark && (
            <span className="flex items-center gap-1.5 text-slate-500">
              <span aria-hidden className="inline-block h-2 w-2 rounded-full" style={{ background: BENCHMARK_COLOR }} />
              Nifty 50 (indexed) <strong>{latestBenchmark.indexed}</strong>
            </span>
          )}
          {baseLabel && (
            <span className="text-slate-500" data-testid="equity-curve-base">
              Indexed to {baseLabel} = 100
            </span>
          )}
        </div>
      )}
      {/* Always mounted, even while `message` is shown in its place -- `hidden`
          keeps the ref stable across every state instead of toggling whether
          the container exists, which would leave the mount effect above
          forever looking at a null ref the one time it runs. */}
      <div ref={container} data-testid="equity-curve" hidden={message !== null} className="h-[320px] w-full" />
    </section>
  );
}
