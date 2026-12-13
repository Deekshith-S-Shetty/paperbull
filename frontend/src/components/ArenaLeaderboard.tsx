import type { ArenaExtended, ArenaRow } from "../api/types";
import { DASH, formatRatioPct } from "../lib/money";

// §5.7's three real slots, in the order the API itself sorts them
// (`routes.py`'s `_HORIZON_ORDER`) -- restated here only for this label
// lookup, never to re-sort or re-rank anything the server already decided.
const HORIZON_LABELS: Record<string, string> = {
  swing: "Swing",
  positional: "Positional",
  long_term: "Long-term",
};

function horizonLabel(horizon: string): string {
  return HORIZON_LABELS[horizon] ?? horizon;
}

// T9: "A slot with no champion (Swing) says so in words." Computed purely
// from `rows` -- every slot that has at least one non-benchmark entrant but
// no row with `is_champion`, in the order the rows themselves introduce the
// slot (never alphabetised, never re-sorted).
function slotsWithNoChampion(rows: ArenaRow[]): string[] {
  const seen: string[] = [];
  for (const row of rows) {
    if (!row.is_benchmark && !seen.includes(row.horizon)) seen.push(row.horizon);
  }
  return seen.filter((horizon) => !rows.some((row) => row.horizon === horizon && row.is_champion));
}

// R-F: a champion's own row, as read from `strategy_champions`
// (`is_champion`/`holds_cash`/`champion_since`), never recomputed here from
// this response's own CAGR figures.
function championMarker(row: ArenaRow): string | null {
  if (!row.is_champion) return null;
  if (row.holds_cash) return "Champion — holds cash";
  return row.champion_since ? `Champion — since ${row.champion_since}` : "Champion";
}

function recoveryText(row: ArenaRow): string {
  if (row.recovery_days === null) return DASH;
  return row.recovered ? `${row.recovery_days}d` : `${row.recovery_days}d (ongoing)`;
}

function ConstraintBadge({ met }: { met: boolean }) {
  // Driven by `constraint_met` alone -- never a client-side comparison of
  // `max_drawdown` against 25%, which `routes.py`'s own `DRAWDOWN_LIMIT`
  // literal could diverge from (T8-R10).
  return (
    <span
      className={`rounded px-1.5 py-0.5 text-xs font-medium ${
        met ? "bg-emerald-100 text-emerald-700" : "bg-rose-100 text-rose-700"
      }`}
    >
      {met ? "Meets limit" : "Over limit"}
    </span>
  );
}

function ArenaRowCells({ row }: { row: ArenaRow }) {
  const marker = championMarker(row);
  return (
    <tr
      data-testid={`arena-row-${row.code}`}
      className={`border-t border-slate-100 ${row.is_benchmark ? "bg-slate-50" : ""}`}
    >
      <td className="py-2 text-right">{row.rank ?? DASH}</td>
      <th scope="row" className="py-2 text-left font-normal">
        {row.name}
        {row.is_benchmark && (
          <span className="ml-2 rounded bg-slate-200 px-1.5 py-0.5 text-xs text-slate-600">Benchmark</span>
        )}
      </th>
      <td className="py-2 text-left">{row.is_benchmark ? DASH : horizonLabel(row.horizon)}</td>
      <td className="py-2 text-right" data-testid={`arena-cagr-${row.code}`}>
        {row.cagr !== null ? (
          formatRatioPct(row.cagr).text
        ) : (
          <span>
            {DASH}
            {row.return_since_launch !== null && (
              <span className="block text-xs text-slate-500">
                Return since launch: {formatRatioPct(row.return_since_launch).text}
              </span>
            )}
          </span>
        )}
      </td>
      <td className="py-2 text-right">{row.max_drawdown !== null ? formatRatioPct(row.max_drawdown).text : DASH}</td>
      <td className="py-2 text-right">{recoveryText(row)}</td>
      <td className="py-2 text-right">{formatRatioPct(row.cost_drag).text}</td>
      <td className="py-2 text-center">
        <ConstraintBadge met={row.constraint_met} />
      </td>
      <td className="py-2 text-left text-sm" data-testid={`arena-champion-${row.code}`}>
        {marker}
      </td>
    </tr>
  );
}

function ExtendedDisclosure({ extended }: { extended: ArenaExtended }) {
  return (
    <details className="rounded-md border border-slate-200 p-2">
      <summary className="cursor-pointer text-sm text-slate-600">
        Extended window ({extended.window.start ?? DASH} – {extended.window.end ?? DASH}) — not used for
        ranking
      </summary>
      {extended.rows.length === 0 ? (
        <p className="mt-2 text-sm text-slate-500">No extended-window backtest stored yet.</p>
      ) : (
        <div className="mt-2 overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-slate-500">
              <tr>
                <th scope="col" className="py-1">Strategy</th>
                <th scope="col" className="py-1 text-right">CAGR</th>
                <th scope="col" className="py-1 text-right">Max drawdown</th>
              </tr>
            </thead>
            <tbody>
              {extended.rows.map((row) => (
                <tr key={row.code} data-testid={`arena-extended-row-${row.code}`} className="border-t border-slate-100">
                  <th scope="row" className="py-1 text-left font-normal">{row.name}</th>
                  <td className="py-1 text-right">{row.cagr !== null ? formatRatioPct(row.cagr).text : DASH}</td>
                  <td className="py-1 text-right">
                    {row.max_drawdown !== null ? formatRatioPct(row.max_drawdown).text : DASH}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </details>
  );
}

export function ArenaLeaderboard({ rows, extended }: { rows: ArenaRow[]; extended: ArenaExtended | null }) {
  if (rows.length === 0) {
    return <p className="text-slate-500">No entrants to show yet.</p>;
  }

  const missingChampions = slotsWithNoChampion(rows);

  return (
    <section className="space-y-3">
      <div className="overflow-x-auto">
        {/* Rows render in exactly the order the server sent them (T8-R5/R6's
            own sort: benchmark, then slot order, then rank) -- nothing here
            calls `.sort()`. */}
        <table className="w-full text-sm">
          <thead className="text-left text-slate-500">
            <tr>
              <th scope="col" className="py-2 text-right">Rank</th>
              <th scope="col" className="py-2">Strategy</th>
              <th scope="col" className="py-2">Horizon</th>
              <th scope="col" className="py-2 text-right">CAGR after costs</th>
              <th scope="col" className="py-2 text-right">Max drawdown</th>
              <th scope="col" className="py-2 text-right">Recovery</th>
              <th scope="col" className="py-2 text-right">Cost drag</th>
              <th scope="col" className="py-2 text-center">Constraint</th>
              <th scope="col" className="py-2 text-left">Champion</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <ArenaRowCells key={row.code} row={row} />
            ))}
          </tbody>
        </table>
      </div>
      {missingChampions.map((horizon) => (
        <p key={horizon} data-testid={`arena-no-champion-${horizon}`} className="text-sm text-slate-500">
          No champion yet for {horizonLabel(horizon)}.
        </p>
      ))}
      {extended && <ExtendedDisclosure extended={extended} />}
    </section>
  );
}
