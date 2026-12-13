import { afterEach, describe, expect, it, vi } from "vitest";
import { arenaApi } from "./arena";
import { mockFetch } from "../test/fetchMock";

afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("arenaApi.get", () => {
  it("requests horizon=all with the given ranking and mode", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=default&mode=backtest": () => ({
        status: 200,
        body: { mode: "backtest", ranking: "default", window: { kind: "oos", start: null, end: null }, rows: [], curves: { base_date: null, series: [], benchmark: [] }, extended: null },
      }),
    });

    await arenaApi.get("default", "backtest");

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/arena?horizon=all&ranking=default&mode=backtest",
      expect.anything(),
    );
  });

  it("changes the query string when ranking or mode changes -- never the same request for a different toggle", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/arena?horizon=all&ranking=max_return&mode=live": () => ({
        status: 200,
        body: { mode: "live", ranking: "max_return", window: { kind: "live", start: null, end: null }, rows: [], curves: { base_date: null, series: [], benchmark: [] }, extended: null },
      }),
    });

    await arenaApi.get("max_return", "live");

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/arena?horizon=all&ranking=max_return&mode=live",
      expect.anything(),
    );
  });
});
