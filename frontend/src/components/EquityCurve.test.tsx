import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { EquityCurve } from "./EquityCurve";

// Mirrors PriceChart.test.tsx's mock of lightweight-charts, but EquityCurve
// mounts two LineSeries rather than a Candlestick+Histogram pair. The two are
// told apart by the `priceScaleId` each is created with -- "right" for the
// portfolio's own rupee figures, "left" for the benchmark's index levels --
// not by call order, so a mutant that swaps which series gets which data is
// caught regardless of which `addSeries` call it lands on.
const chart = vi.hoisted(() => {
  const portfolio = { setData: vi.fn() };
  const benchmark = { setData: vi.fn() };
  const api = {
    addSeries: vi.fn((_kind: string, options?: { priceScaleId?: string }) =>
      options?.priceScaleId === "left" ? benchmark : portfolio,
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
  it("draws the portfolio and the benchmark as two series", async () => {
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "500000.00", invested: "500000.00", total_value: "1000000.00", realised_pnl: "0.00", unrealised_pnl: "0.00" },
            { date: "2026-10-13", cash: "480000.00", invested: "520000.00", total_value: "1010000.00", realised_pnl: "0.00", unrealised_pnl: "10000.00" },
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
    // satisfy.
    await waitFor(() =>
      expect(chart.portfolio.setData).toHaveBeenCalledWith([
        { time: "2026-10-12", value: 1000000 },
        { time: "2026-10-13", value: 1010000 },
      ]),
    );
    expect(chart.benchmark.setData).toHaveBeenCalledWith([
      { time: "2026-10-12", value: 100 },
      { time: "2026-10-13", value: 100.5 },
    ]);
  });

  it("renders money from the server's strings without arithmetic", async () => {
    // Global Constraints: no money arithmetic in TypeScript. The server
    // sends `indexed` already computed; this asserts the component does
    // not divide, multiply or percentage anything itself.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "150000.00", invested: "900000.00", total_value: "1050000.00", realised_pnl: "0.00", unrealised_pnl: "0.00" },
          ],
          benchmark: [{ date: "2026-10-12", close: "25000.1234", indexed: "104.3210" }],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    // formatMoney's own grouping and ₹ sign -- not toLocaleString, not a new
    // formatter -- applied to the server's string exactly as sent.
    expect(await screen.findByText("₹10,50,000.00")).toBeInTheDocument();
    // The indexed figure is not money: it is shown exactly as the server
    // rounded it (ROUND_HALF_UP, server-side), with no further rounding,
    // scaling or percentage math performed here.
    expect(screen.getByText("104.3210")).toBeInTheDocument();
    // And the number actually handed to the chart is the server's figure
    // parsed, not reshaped -- Number(), not a ratio against anything else.
    expect(chart.portfolio.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 1050000 }]);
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
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0" },
            { date: "2026-10-13", cash: "0", invested: "0", total_value: "1001000.00", realised_pnl: "0", unrealised_pnl: "0" },
            { date: "2026-10-14", cash: "0", invested: "0", total_value: "1002000.00", realised_pnl: "0", unrealised_pnl: "0" },
            { date: "2026-10-15", cash: "0", invested: "0", total_value: "1003000.00", realised_pnl: "0", unrealised_pnl: "0" },
            { date: "2026-10-16", cash: "0", invested: "0", total_value: "1004000.00", realised_pnl: "0", unrealised_pnl: "0" },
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
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0" },
          ],
          benchmark: [],
        },
      }),
    });

    renderWithProviders(<EquityCurve portfolioId={1} />);

    await waitFor(() =>
      expect(chart.portfolio.setData).toHaveBeenCalledWith([{ time: "2026-10-12", value: 1000000 }]),
    );
    expect(chart.benchmark.setData).toHaveBeenCalledWith([]);
    // No "no snapshots yet" message either -- there is a curve, just no
    // benchmark to go beside it.
    expect(screen.queryByText(/first snapshot/i)).not.toBeInTheDocument();
  });

  it("lets the benchmark start on its own first day, later than the portfolio's", async () => {
    // The index is indexed to the first level found in the window, not to
    // the portfolio's first snapshot date -- the two series are not forced
    // into alignment. No whitespace padding before the benchmark's own
    // first value: that gap is "not started yet", not a hole inside it.
    mockFetch({
      [ROUTE]: () => ({
        status: 200,
        body: {
          points: [
            { date: "2026-10-12", cash: "0", invested: "0", total_value: "1000000.00", realised_pnl: "0", unrealised_pnl: "0" },
            { date: "2026-10-13", cash: "0", invested: "0", total_value: "1001000.00", realised_pnl: "0", unrealised_pnl: "0" },
            { date: "2026-10-14", cash: "0", invested: "0", total_value: "1002000.00", realised_pnl: "0", unrealised_pnl: "0" },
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
      { time: "2026-10-12", value: 1000000 },
      { time: "2026-10-13", value: 1001000 },
      { time: "2026-10-14", value: 1002000 },
    ]);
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
