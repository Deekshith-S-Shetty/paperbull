import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { EquityCurve } from "./EquityCurve";

// Mirrors PriceChart.test.tsx's mock of lightweight-charts, but EquityCurve
// mounts two LineSeries rather than a Candlestick+Histogram pair. Task 10b
// puts both series on the *same* price scale -- that is the whole point, so
// a chart reader can compare them directly -- so the two can no longer be
// told apart by `priceScaleId` (identical for both now). Distinguished by
// `title` instead ("Portfolio" vs "Nifty 50"), not by call order, so a
// mutant that swaps which series gets which data is still caught regardless
// of which `addSeries` call it lands on.
const chart = vi.hoisted(() => {
  const portfolio = { setData: vi.fn() };
  const benchmark = { setData: vi.fn() };
  const api = {
    addSeries: vi.fn((_kind: string, options?: { title?: string }) =>
      options?.title === "Nifty 50" ? benchmark : portfolio,
    ),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  };
  return { api, portfolio, benchmark };
});

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => chart.api),
  LineSeries: "LineSeries",
}));

afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

const ROUTE = "GET /api/v1/portfolios/1/snapshots";

describe("EquityCurve", () => {
  it("draws the portfolio and the benchmark as two series on one base-100 axis", async () => {
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "500000.00", invested: "500000.00", total_value: "1000000.00", realised_pnl: "0.00", unrealised_pnl: "0.00", indexed: "100.0000" },
            { date: "2026-10-13", cash: "480000.00", invested: "520000.00", total_value: "1010000.00", realised_pnl: "0.00", unrealised_pnl: "10000.00", indexed: "101.0000" },
          ],
          benchmark: [
            { date: "2026-10-12", close: "25000.00", indexed: "100.0000" },
            { date: "2026-10-13", close: "25125.00", indexed: "100.5000" },
          ],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    // The effect that feeds the chart also fires once on mount, before the
    // request settles, with nothing yet to show -- waited past rather than
    // merely "has been called", which that first empty call would already
    // satisfy. Values are the server's `indexed` figures, not `total_value`
    // -- the whole point of Task 10b.
    await waitFor(() =>
      expect(chart.portfolio.setData).toHaveBeenCalledWith([
        { time: "2026-10-12", value: 100 },
        { time: "2026-10-13", value: 101 },
      ]),
    );
    expect(chart.benchmark.setData).toHaveBeenCalledWith([
      { time: "2026-10-12", value: 100 },
      { time: "2026-10-13", value: 100.5 },
    ]);
    // One shared axis, not two independent ones: a reader comparing the
    // lines must be comparing like with like, not two arbitrary scales.
    const priceScaleIds = chart.api.addSeries.mock.calls.map(
      ([, options]) => (options as { priceScaleId?: string } | undefined)?.priceScaleId,
    );
    expect(priceScaleIds).toHaveLength(2);
    expect(priceScaleIds[0]).toBe(priceScaleIds[1]);
  });

  it("renders money from the server's strings without arithmetic", async () => {
    // Global Constraints: no money arithmetic in TypeScript. The server
    // sends `indexed` already computed for both series; this asserts the
    // component does not divide, multiply or percentage anything itself.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "150000.00", invested: "900000.00", total_value: "1050000.00", realised_pnl: "0.00", unrealised_pnl: "0.00", indexed: "105.5555" },
          ],
          benchmark: [{ date: "2026-10-12", close: "25000.1234", indexed: "104.3210" }],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    // formatMoney's own grouping and ₹ sign -- not toLocaleString, not a new
    // formatter -- applied to the server's `total_value` string exactly as
    // sent (the readout stays rupees even though the chart line does not).
    expect(await screen.findByText("₹10,50,000.00")).toBeInTheDocument();
    // The indexed figure is not money: it is shown exactly as the server
    // rounded it (ROUND_HALF_UP, server-side), with no further rounding,
    // scaling or percentage math performed here.
    expect(screen.getByText("104.3210")).toBeInTheDocument();
    // And the number actually handed to the chart is the server's own
    // `indexed` figure parsed, not reshaped -- Number(), not a ratio
    // derived from `total_value` here. Deliberately a value distinct from
    // both `total_value` and the benchmark's own indexed figure, so neither
    // a "forgot to switch off total_value" nor a "copied the benchmark's
    // value" mistake could pass this by coincidence.
    expect(chart.portfolio.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 105.5555 }]);
    expect(chart.benchmark.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 104.321 }]);
  });

  it("shows a benchmark gap as a gap", async () => {
    // Five trading days the portfolio was snapshotted on; the index has no
    // level for the middle one. That day must come through as a whitespace
    // point -- not omitted (which would silently connect day 2 straight to
    // day 4 as if nothing happened) and not a zero (which reads as a crash).
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.0000" },
            { date: "2026-10-13", cash: "0", invested: "0", total_value: "1001000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.1000" },
            { date: "2026-10-14", cash: "0", invested: "0", total_value: "1002000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.2000" },
            { date: "2026-10-15", cash: "0", invested: "0", total_value: "1003000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.3000" },
            { date: "2026-10-16", cash: "0", invested: "0", total_value: "1004000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.4000" },
          ],
          benchmark: [
            { date: "2026-10-12", close: "25000.00", indexed: "100.0000" },
            { date: "2026-10-13", close: "25050.00", indexed: "100.2000" },
            // 2026-10-14 missing -- the index had no level that day.
            { date: "2026-10-15", close: "25100.00", indexed: "100.4000" },
            { date: "2026-10-16", close: "25150.00", indexed: "100.6000" },
          ],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await waitFor(() =>
      expect(chart.benchmark.setData).toHaveBeenCalledWith([
        { time: "2026-10-12", value: 100 },
        { time: "2026-10-13", value: 100.2 },
        { time: "2026-10-14" }, // whitespace: a gap, not a zero, not carried forward
        { time: "2026-10-15", value: 100.4 },
        { time: "2026-10-16", value: 100.6 },
      ]),
    );
  });

  it("draws the portfolio alone when the index has no levels in the window", async () => {
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.0000" },
          ],
          benchmark: [],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await waitFor(() =>
      expect(chart.portfolio.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 100 }]),
    );
    expect(chart.benchmark.setData).toHaveBeenCalledWith([]);
    // No "no snapshots yet" message either -- there is a curve, just no
    // benchmark to go beside it.
    expect(screen.queryByText(/first snapshot/i)).not.toBeInTheDocument();
  });

  it("lets the benchmark start later than the portfolio, with no invented padding", async () => {
    // The index was ingested only from 2026-10-14, so that is the base the
    // server picked (`base_date`) and the only day it has a level for. No
    // whitespace padding before the benchmark's own first value: that gap
    // is "not started yet", not a hole inside it.
    //
    // The portfolio's figures are rebased to that same day, which is what
    // makes the two lines comparable -- the portfolio sat 0.2% *below* the
    // base on 2026-10-12, so its line reads 99.8004 there and 100 on the
    // base, where the benchmark also reads 100.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          base_date: "2026-10-14",
          points: [
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "99.8004" },
            { date: "2026-10-13", cash: "0", invested: "0", total_value: "1001000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "99.9002" },
            { date: "2026-10-14", cash: "0", invested: "0", total_value: "1002000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.0000" },
          ],
          benchmark: [{ date: "2026-10-14", close: "25000.00", indexed: "100.0000" }],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await waitFor(() =>
      expect(chart.benchmark.setData).toHaveBeenCalledWith([{ time: "2026-10-14", value: 100 }]),
    );
    expect(chart.portfolio.setData).toHaveBeenCalledWith([
      { time: "2026-10-12", value: 99.8004 },
      { time: "2026-10-13", value: 99.9002 },
      { time: "2026-10-14", value: 100 },
    ]);
  });

  it("names the base date, so 100 is never read as a universal figure", async () => {
    // The M2d fix wave's F1: both `indexed` series read exactly 100 on one
    // date the server chooses, and the chart has to say which, or a reader
    // assumes 100 means "the start of each line" and reads the gap between
    // them as larger than it is. Formatting only -- this side does no
    // arithmetic on a served figure.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          base_date: "2026-10-13",
          points: [
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "99.0099" },
            { date: "2026-10-13", cash: "0", invested: "0", total_value: "1010000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.0000" },
          ],
          benchmark: [
            { date: "2026-10-12", close: "24875.00", indexed: "99.5000" },
            { date: "2026-10-13", close: "25000.00", indexed: "100.0000" },
          ],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    expect(await screen.findByTestId("equity-curve-base")).toHaveTextContent(
      "Indexed to 2026-10-13 = 100",
    );
  });

  it("says nothing about a base date when the server names none", async () => {
    // No snapshots in the window: nothing is indexed, so there is no base
    // to label and the label must not appear with an empty or invented
    // date beside it.
    mockFetch({
      [ROUTE]: () => ({ status: 200, body: { base_date: null, points: [], benchmark: [] } }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await screen.findByText(/first snapshot/i);
    expect(screen.queryByTestId("equity-curve-base")).not.toBeInTheDocument();
  });

  it("indexes a single point to exactly 100, not an error state", async () => {
    // §3: one snapshot is a real point at 100, distinguishable from the
    // no-snapshots-yet empty state (which has no points at all) only
    // because this one actually renders a curve.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "1000000.00", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0", indexed: "100.0000" },
          ],
          benchmark: [],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await waitFor(() =>
      expect(chart.portfolio.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 100 }]),
    );
    expect(screen.queryByText(/first snapshot/i)).not.toBeInTheDocument();
    expect(screen.getByTestId("equity-curve")).toBeVisible();
  });

  it("treats a null indexed figure as a gap, never a fabricated zero", async () => {
    // The server sends `indexed: null` only when a window's first
    // total_value is zero -- unreachable today, but guarded rather than
    // left to crash or to lie with a 0.0000 that would read as a real
    // collapse. A whitespace point, exactly like a benchmark gap.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "0.0000", realised_pnl: "0", unrealised_pnl: "0", indexed: null },
          ],
          benchmark: [],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await waitFor(() =>
      expect(chart.portfolio.setData).toHaveBeenCalledWith([{ time: "2026-10-12" }]),
    );
  });

  it("says so plainly when there are no snapshots yet", async () => {
    // A new portfolio has no history. An empty chart reads as broken -- the
    // same reasoning the placeholder this replaces was written with.
    mockFetch({
      [ROUTE]: () => ({ status: 200, body: { points: [], benchmark: [] } }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    expect(await screen.findByText(/first snapshot/i)).toBeInTheDocument();
    expect(screen.getByText(/18:45 IST/i)).toBeInTheDocument();
    // No empty chart sitting underneath the message.
    expect(screen.getByTestId("equity-curve")).not.toBeVisible();
    expect(chart.portfolio.setData).not.toHaveBeenCalledWith(
      expect.arrayContaining([expect.objectContaining({ value: expect.anything() })]),
    );
  });

  it("does not claim there are no snapshots while the request is still in flight", async () => {
    vi.stubGlobal("fetch", vi.fn((): Promise<Response> => new Promise(() => {})));
    renderWithProviders(<EquityCurve portfolioId={1} />);
    expect(await screen.findByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/first snapshot/i)).not.toBeInTheDocument();
  });

  it("reports the server's error rather than staying quiet", async () => {
    mockFetch({
      [ROUTE]: () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Snapshots are unavailable" } },
      }),
    });
    renderWithProviders(<EquityCurve portfolioId={1} />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/snapshots are unavailable/i));
    expect(screen.queryByText(/first snapshot/i)).not.toBeInTheDocument();
  });

  it("cleans up the chart on unmount", async () => {
    mockFetch({
      [ROUTE]: () => ({ status: 200, body: { points: [], benchmark: [] } }),
    });
    const { unmount } = renderWithProviders(<EquityCurve portfolioId={1} />);
    await screen.findByText(/first snapshot/i);
    unmount();
    expect(chart.api.remove).toHaveBeenCalled();
  });
});
