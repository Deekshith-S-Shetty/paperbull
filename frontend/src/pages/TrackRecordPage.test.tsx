import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { TrackRecordPage } from "./TrackRecordPage";

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => ({
    addSeries: vi.fn(() => ({ setData: vi.fn(), applyOptions: vi.fn() })),
    removeSeries: vi.fn(),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  })),
  LineSeries: "LineSeries",
}));

afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

const EMPTY_BODY = {
  mode: "backtest",
  ranking: "default",
  window: { kind: "oos", start: "2022-01-03", end: "2026-12-01" },
  rows: [],
  curves: { base_date: null, series: [], benchmark: [] },
  extended: { window: { kind: "extended", start: "2018-01-01", end: "2021-12-31" }, rows: [] },
};

function bodyFor(mode: string, ranking: string, rows: unknown[] = []) {
  return { ...EMPTY_BODY, mode, ranking, rows };
}

describe("TrackRecordPage", () => {
  it("shows a tab bar with only the Arena leaderboard tab -- M3d's tabs are absent, not stubbed", async () => {
    mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({ status: 200, body: EMPTY_BODY }),
    });
    renderWithProviders(<TrackRecordPage />);

    expect(await screen.findByRole("tab", { name: "Arena leaderboard" })).toBeInTheDocument();
    expect(screen.queryByText(/recommendations/i)).not.toBeInTheDocument();
  });

  it("requests the default ranking and backtest mode on first load", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({ status: 200, body: EMPTY_BODY }),
    });
    renderWithProviders(<TrackRecordPage />);

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/arena?horizon=all&ranking=default&mode=backtest",
        expect.anything(),
      ),
    );
  });

  it("the ranking toggle changes the query key -- a new request, not a client re-sort of the same data", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({ status: 200, body: EMPTY_BODY }),
      "GET /api/v1/arena?horizon=all&ranking=max_return&mode=backtest": () => ({
        status: 200,
        body: bodyFor("backtest", "max_return"),
      }),
    });
    renderWithProviders(<TrackRecordPage />);
    await screen.findByText(/no entrants/i);

    fireEvent.click(screen.getByRole("button", { name: "Max-return" }));

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/arena?horizon=all&ranking=max_return&mode=backtest",
        expect.anything(),
      ),
    );
  });

  it("the mode toggle changes the query key", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({ status: 200, body: EMPTY_BODY }),
      "GET /api/v1/arena?horizon=all&ranking=default&mode=live": () => ({
        status: 200,
        body: bodyFor("live", "default"),
      }),
    });
    renderWithProviders(<TrackRecordPage />);
    await screen.findByText(/no entrants/i);

    fireEvent.click(screen.getByRole("button", { name: "Live" }));

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/arena?horizon=all&ranking=default&mode=live",
        expect.anything(),
      ),
    );
  });

  it('shows a clear "not launched yet" state in live mode with zero rows, never an empty table', async () => {
    mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({ status: 200, body: EMPTY_BODY }),
      "GET /api/v1/arena?horizon=all&ranking=default&mode=live": () => ({
        status: 200,
        body: bodyFor("live", "default"),
      }),
    });
    renderWithProviders(<TrackRecordPage />);
    await screen.findByText(/no entrants/i);

    fireEvent.click(screen.getByRole("button", { name: "Live" }));

    expect(await screen.findByTestId("arena-not-launched")).toHaveTextContent(/haven't launched yet/i);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("renders the leaderboard and the champion marker once real rows arrive", async () => {
    const champion = {
      code: "nifty200_mom30",
      name: "Nifty 200 Momentum 30",
      horizon: "positional",
      is_benchmark: false,
      rank: 1,
      cagr: "0.1121763794",
      return_since_launch: null,
      max_drawdown: "0.1500000000",
      recovery_days: 12,
      recovered: true,
      volatility: "0.2",
      sharpe: "1.0",
      turnover: "3.0",
      cost_drag: "0.0048449564",
      trades: 24,
      constraint_met: true,
      is_champion: true,
      champion_since: "2026-01-01",
      holds_cash: false,
      live_months: 0,
    };
    mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({
        status: 200,
        body: bodyFor("backtest", "default", [champion]),
      }),
    });
    renderWithProviders(<TrackRecordPage />);

    expect(await screen.findByText("Nifty 200 Momentum 30")).toBeInTheDocument();
    expect(screen.getByTestId("arena-champion-nifty200_mom30")).toHaveTextContent("Champion — since 2026-01-01");
  });
});
