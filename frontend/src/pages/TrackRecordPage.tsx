import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { arenaApi } from "../api/arena";
import type { ArenaMode, ArenaRanking } from "../api/types";
import { ArenaCurves } from "../components/ArenaCurves";
import { ArenaLeaderboard } from "../components/ArenaLeaderboard";

// Spec §8.1: "Default / Max-return ranking toggle". Labels match the API's
// own query values (`ranking=default|max_return`) so the toggle can never
// drift from what `routes.py` actually accepts.
const RANKING_TABS: { label: string; value: ArenaRanking }[] = [
  { label: "Default", value: "default" },
  { label: "Max-return", value: "max_return" },
];

// Spec §8.1: "Live / Backtest toggle".
const MODE_TABS: { label: string; value: ArenaMode }[] = [
  { label: "Backtest", value: "backtest" },
  { label: "Live", value: "live" },
];

function ToggleGroup<T extends string>({
  label,
  tabs,
  value,
  onChange,
}: {
  label: string;
  tabs: { label: string; value: T }[];
  value: T;
  onChange: (value: T) => void;
}) {
  return (
    <div>
      <span className="mr-2 text-xs uppercase tracking-wide text-slate-400">{label}</span>
      <div className="inline-flex flex-wrap gap-1">
        {tabs.map((tab) => (
          <button
            key={tab.value}
            type="button"
            onClick={() => onChange(tab.value)}
            aria-pressed={value === tab.value}
            className={`rounded-md px-3 py-1 text-sm ${
              value === tab.value ? "bg-emerald-50 font-semibold text-emerald-700" : "text-slate-600 hover:bg-slate-100"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>
    </div>
  );
}

export function TrackRecordPage() {
  const [ranking, setRanking] = useState<ArenaRanking>("default");
  const [mode, setMode] = useState<ArenaMode>("backtest");

  // One query for both the table and the chart -- they read the identical
  // response's `rows` and `curves`, so a second request here would only risk
  // the two disagreeing on a race, never add information.
  const arena = useQuery({
    queryKey: ["arena", ranking, mode],
    queryFn: () => arenaApi.get(ranking, mode),
  });

  // M3d's horizon/recommendation tabs are absent, not stubbed (spec §8.1
  // names a "Recommendations" tab too, but that is M3d's). This bar exists
  // so the page reads as a tab bar at all, with exactly one, real tab in it.
  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Track record</h1>
      <div role="tablist" aria-label="Track record tabs" className="flex gap-1 border-b border-slate-200">
        <span role="tab" aria-selected="true" className="border-b-2 border-emerald-600 px-3 py-2 text-sm font-semibold text-emerald-700">
          Arena leaderboard
        </span>
      </div>
      <div className="flex flex-wrap gap-6">
        <ToggleGroup label="Ranking" tabs={RANKING_TABS} value={ranking} onChange={setRanking} />
        <ToggleGroup label="Mode" tabs={MODE_TABS} value={mode} onChange={setMode} />
      </div>
      {arena.isError && (
        <p role="alert" className="text-rose-600">
          {arena.error.message}
        </p>
      )}
      {!arena.data && !arena.isError && <p className="text-slate-500">Loading…</p>}
      {arena.data && mode === "live" && arena.data.rows.length === 0 ? (
        // Spec constraint: live mode with no model portfolios yet is a
        // clear state, not an empty table -- §4.6's launch is the
        // controller's own, owner-gated step (R-G), which has not run.
        <p data-testid="arena-not-launched" className="text-slate-500">
          Model portfolios haven't launched yet. Once they do, their live track record appears here.
        </p>
      ) : (
        arena.data && (
          <>
            <ArenaLeaderboard rows={arena.data.rows} extended={arena.data.extended} />
            <ArenaCurves curves={arena.data.curves} rows={arena.data.rows} />
          </>
        )
      )}
    </section>
  );
}
