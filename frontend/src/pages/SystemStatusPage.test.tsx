import { onlineManager } from "@tanstack/react-query";
import { cleanup, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { SystemStatusPage } from "./SystemStatusPage";

const status = {
  server_time: "2026-09-15T04:00:00Z",
  jobs: [
    { job_name: "eod_ingest", trading_date: "2026-09-11", status: "succeeded", attempts: 1, started_at: "2026-09-11T13:00:00Z", finished_at: "2026-09-11T13:01:00Z", detail: "written=2650 rejected=0 flagged=3 new_instruments=1 delivery_rows=2980" },
    { job_name: "instruments_sync", trading_date: "2026-09-15", status: "failed", attempts: 2, started_at: "2026-09-15T02:30:00Z", finished_at: "2026-09-15T02:30:05Z", detail: "NseBlocked: NSE refused the request (403)" },
  ],
  data: { latest_candle_date: "2026-09-11", candles_on_latest_date: 2650, instruments: 3120, rejected_last_7d: 0, flagged_last_7d: 3 },
};

describe("SystemStatusPage", () => {
  it("shows data freshness and job runs", async () => {
    mockFetch({ "GET /api/v1/system/status": () => ({ status: 200, body: status }) });
    renderWithProviders(<SystemStatusPage />);
    expect(await screen.findByRole("heading", { name: "System status" })).toBeInTheDocument();
    expect(screen.getAllByText("2026-09-11")).toHaveLength(2); // card + eod_ingest row
    expect(screen.getByText("2,650 stocks")).toBeInTheDocument();
    expect(screen.getByText("3,120")).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Background jobs" });
    const failedRow = within(table).getByRole("row", { name: /instruments_sync/ });
    expect(within(failedRow).getByText("failed")).toBeInTheDocument();
    expect(within(failedRow).getByText(/NseBlocked/)).toBeInTheDocument();
  });

  it("flags a job whose detail reports holdings waiting on a superseded listing", async () => {
    const jobs = [
      { ...status.jobs[0], job_name: "corporate_actions_apply", detail: "claimed=0 pairs migrated=0 waiting=2 on=3783" },
      { ...status.jobs[0], job_name: "eod_ingest", detail: "written=2650 migrated=1 waiting=0" },
    ];
    mockFetch({ "GET /api/v1/system/status": () => ({ status: 200, body: { ...status, jobs } }) });
    renderWithProviders(<SystemStatusPage />);
    const table = await screen.findByRole("table", { name: "Background jobs" });
    const stuck = within(table).getByRole("row", { name: /corporate_actions_apply/ });
    expect(within(stuck).getByText("2 holdings waiting")).toBeInTheDocument();
    const clear = within(table).getByRole("row", { name: /eod_ingest/ });
    expect(within(clear).queryByText(/waiting$/)).not.toBeInTheDocument();
  });

  it("flags a model portfolio the Arena runner stopped for good, as production shows it", async () => {
    const jobs = [
      { ...status.jobs[1], job_name: "arena_models", detail: "ArenaNeedsReplay needs_replay=1" },
      { ...status.jobs[0], job_name: "corporate_actions_apply", detail: "claimed=3 pairs arena_sessions=0 arena_needs_replay=2" },
      { ...status.jobs[1], job_name: "market_mood_sync", detail: "RuntimeError" },
    ];
    mockFetch({ "GET /api/v1/system/status": () => ({ status: 200, body: { ...status, jobs } }) });
    renderWithProviders(<SystemStatusPage />);
    const table = await screen.findByRole("table", { name: "Background jobs" });
    const arena = within(table).getByRole("row", { name: /arena_models/ });
    expect(within(arena).getByText("1 model portfolio needs a person")).toBeInTheDocument();
    const chained = within(table).getByRole("row", { name: /corporate_actions_apply/ });
    expect(within(chained).getByText("2 model portfolios need a person")).toBeInTheDocument();
    const other = within(table).getByRole("row", { name: /market_mood_sync/ });
    expect(within(other).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("flags a late corporate action refused for some holdings, and a model hold-back that failed", async () => {
    const jobs = [
      { ...status.jobs[0], job_name: "corporate_actions_apply", detail: "claimed=4 pairs refused=2 arena_hold_back=all" },
      { ...status.jobs[0], job_name: "eod_ingest", detail: "written=2650 migrated=1 waiting=0 refused=1" },
      { ...status.jobs[0], job_name: "market_mood_sync", detail: "claimed=1 pairs unrefused=3 arena_hold_back=allx" },
    ];
    mockFetch({ "GET /api/v1/system/status": () => ({ status: 200, body: { ...status, jobs } }) });
    renderWithProviders(<SystemStatusPage />);
    const table = await screen.findByRole("table", { name: "Background jobs" });
    const sweep = within(table).getByRole("row", { name: /corporate_actions_apply/ });
    expect(within(sweep).getByText("2 holdings need a late corporate action applied by hand")).toBeInTheDocument();
    expect(within(sweep).getByText("Model portfolios held back from every action: the hold-back read failed")).toBeInTheDocument();
    const one = within(table).getByRole("row", { name: /eod_ingest/ });
    expect(within(one).getByText("1 holding needs a late corporate action applied by hand")).toBeInTheDocument();
    expect(within(one).queryByText(/held back/)).not.toBeInTheDocument();
    const neither = within(table).getByRole("row", { name: /market_mood_sync/ });
    expect(within(neither).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows empty states", async () => {
    mockFetch({
      "GET /api/v1/system/status": () => ({
        status: 200,
        body: { ...status, jobs: [], data: { latest_candle_date: null, candles_on_latest_date: 0, instruments: 0, rejected_last_7d: 0, flagged_last_7d: 0 } },
      }),
    });
    renderWithProviders(<SystemStatusPage />);
    expect(await screen.findByText("No data yet")).toBeInTheDocument();
    expect(screen.getByText("No jobs have run yet.")).toBeInTheDocument();
  });

  it("says it is loading when a first load is paused offline, not just when it is in flight", () => {
    // `isLoading` is pending *and* fetching, so offline -- where nothing is in
    // flight and `data` is still undefined -- it is false, and the page renders
    // its heading over an empty section. Nothing here states a wrong fact (the
    // body is gated on `status.data`), but "not known yet" has one flag in this
    // codebase and this page was using the other one.
    mockFetch({ "GET /api/v1/system/status": () => ({ status: 200, body: status }) });
    onlineManager.setOnline(false);
    try {
      renderWithProviders(<SystemStatusPage />);
      expect(screen.getByText("Loading…")).toBeInTheDocument();
      expect(screen.queryByRole("heading", { name: "System status" })).not.toBeInTheDocument();
    } finally {
      // Unmount before reconnecting so the resumed fetch cannot land on a
      // mounted tree, and restore the flag either way.
      cleanup();
      onlineManager.setOnline(true);
    }
  });
});
