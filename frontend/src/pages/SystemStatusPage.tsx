import { useQuery } from "@tanstack/react-query";
import { marketDataApi } from "../api/marketData";
import type { JobRun } from "../api/types";

const number = new Intl.NumberFormat("en-IN");
const STATUS_STYLE: Record<string, string> = {
  succeeded: "bg-emerald-50 text-emerald-700",
  skipped: "bg-slate-100 text-slate-600",
  running: "bg-sky-50 text-sky-700",
  failed: "bg-red-50 text-red-700",
};

function formatTime(value: string | null | undefined): string {
  if (!value) return "—";
  return new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short" });
}

function Card({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="rounded-lg border border-slate-200 bg-white p-4">
      <p className="text-xs uppercase tracking-wide text-slate-500">{label}</p>
      <p className="mt-1 text-xl font-semibold">{value}</p>
      {sub && <p className="text-sm text-slate-500">{sub}</p>}
    </div>
  );
}

// A job reports holdings stuck on a superseded listing as `waiting=N` in its
// detail (the corporate-actions and EOD jobs, ISIN successions). The run can
// succeed while some holders cannot move, so the status colour alone would
// read green; any N above zero is flagged here. Reading a count out of a
// detail string is display only -- no money is computed.
export function waitingCount(detail: string): number {
  const match = /\bwaiting=(\d+)/.exec(detail);
  return match ? Number(match[1]) : 0;
}

// A model portfolio the Arena runner stopped for good (M3e T6-R17) reports
// `needs_replay=N` -- kept through production redaction. It needs a person:
// the README's "Arena runbook" says what to do. Display only.
export function needsReplayCount(detail: string): number {
  const match = /needs_replay=(\d+)/.exec(detail);
  return match ? Number(match[1]) : 0;
}

// A late corporate action the engine would not apply to some holding,
// because its fills since the ex-date cannot say what it held (M3e follow-up
// T12-R4), reports `refused=N` on the 08:45 job. The run succeeds, so the
// status colour alone would read green; each refused holding waits for a
// person to apply the action by hand. Display only.
export function refusedCount(detail: string): number {
  const match = /\brefused=(\d+)/.exec(detail);
  return match ? Number(match[1]) : 0;
}

// The 08:45 job could not read which model portfolios are behind, so it held
// every one back from every action (T11-R3). While that read keeps failing,
// model actions stay unapplied day after day (T12-R3): it needs a person.
export function heldBackFromEverything(detail: string): boolean {
  return /\barena_hold_back=all\b/.test(detail);
}

function JobRow({ job }: { job: JobRun }) {
  const waiting = waitingCount(job.detail);
  const needsReplay = needsReplayCount(job.detail);
  const refused = refusedCount(job.detail);
  const heldBack = heldBackFromEverything(job.detail);
  return (
    <tr className="border-t border-slate-100 align-top">
      <td className="px-3 py-2 font-mono text-xs">{job.job_name}</td>
      <td className="px-3 py-2">{job.trading_date}</td>
      <td className="px-3 py-2">
        <span className={`rounded px-2 py-0.5 text-xs ${STATUS_STYLE[job.status] ?? "bg-slate-100"}`}>{job.status}</span>
        {waiting > 0 && (
          <span role="status" className="ml-2 rounded bg-amber-50 px-2 py-0.5 text-xs text-amber-800">
            {waiting} {waiting === 1 ? "holding" : "holdings"} waiting
          </span>
        )}
        {needsReplay > 0 && (
          <span role="alert" className="ml-2 rounded bg-red-50 px-2 py-0.5 text-xs text-red-800">
            {needsReplay} model {needsReplay === 1 ? "portfolio needs" : "portfolios need"} a person
          </span>
        )}
        {refused > 0 && (
          <span role="alert" className="ml-2 rounded bg-red-50 px-2 py-0.5 text-xs text-red-800">
            {refused} {refused === 1 ? "holding needs" : "holdings need"} a late corporate action applied by hand
          </span>
        )}
        {heldBack && (
          <span role="alert" className="ml-2 rounded bg-red-50 px-2 py-0.5 text-xs text-red-800">
            Model portfolios held back from every action: the hold-back read failed
          </span>
        )}
      </td>
      <td className="px-3 py-2">{job.attempts}</td>
      <td className="px-3 py-2 whitespace-nowrap">{formatTime(job.finished_at)}</td>
      <td className="px-3 py-2 text-xs text-slate-600">{job.detail}</td>
    </tr>
  );
}

export function SystemStatusPage() {
  const status = useQuery({ queryKey: ["system-status"], queryFn: marketDataApi.systemStatus, refetchInterval: 30_000 });

  // Render nothing (not even the heading) until the first fetch settles: the
  // heading is otherwise present from the very first synchronous render,
  // which lets `findByRole("heading", ...)` resolve immediately — before the
  // async system-status fetch completes — and races any assertion that
  // follows it. Gating the whole page on the first fetch makes the heading's
  // appearance a real DOM mutation tied to data being ready, so `findBy*`
  // queries correctly wait for it via the mutation observer.
  //
  // `isPending`, not `isLoading`: offline, a first load is paused, so nothing
  // is fetching and `isLoading` is false while `data` is still undefined --
  // which would render the heading over an empty section rather than saying it
  // is still waiting. Nothing here claims a wrong fact either way (the body is
  // gated on `status.data`), but this is the flag the rest of the app settled
  // on for "not known yet", and one meaning per flag is the point.
  if (status.isPending) {
    return <p className="text-slate-500">Loading…</p>;
  }

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">System status</h1>
      {status.isError && <p role="alert">{(status.error as Error).message}</p>}
      {status.data && (
        <>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Card
              label="Latest candles"
              value={status.data.data.latest_candle_date ?? "No data yet"}
              sub={`${number.format(status.data.data.candles_on_latest_date)} stocks`}
            />
            <Card label="Instruments" value={number.format(status.data.data.instruments)} />
            <Card label="Rejected rows (7 days)" value={number.format(status.data.data.rejected_last_7d)} />
            <Card label="Flagged rows (7 days)" value={number.format(status.data.data.flagged_last_7d)} />
          </div>
          <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
            <table className="w-full text-left text-sm">
              <caption className="px-3 py-2 text-left font-medium">Background jobs</caption>
              <thead className="bg-slate-50 text-xs uppercase text-slate-500">
                <tr>
                  <th className="px-3 py-2">Job</th>
                  <th className="px-3 py-2">Trading date</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2">Attempts</th>
                  <th className="px-3 py-2">Finished</th>
                  <th className="px-3 py-2">Detail</th>
                </tr>
              </thead>
              <tbody>
                {status.data.jobs.map((job) => (
                  <JobRow key={job.job_name} job={job} />
                ))}
              </tbody>
            </table>
            {status.data.jobs.length === 0 && <p className="px-3 py-4 text-sm text-slate-500">No jobs have run yet.</p>}
          </div>
        </>
      )}
    </section>
  );
}
