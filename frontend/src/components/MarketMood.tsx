import { useQuery } from "@tanstack/react-query";
import { marketDataApi } from "../api/marketData";
import type { MoodComponent, MoodPoint, MoodScore } from "../api/types";
import { formatPct, formatSignedScore } from "../lib/money";

function formatValue(point: MoodPoint): string {
  const value = Number(point.value);
  const fractionDigits = Math.abs(value) >= 1000 ? 2 : Math.abs(value) >= 10 ? 2 : 4;
  return value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: fractionDigits });
}

// The badge's *colour* only -- its text is `regime_label`, spelled once on
// the server (`sentiment/routes.py`'s `_REGIME_LABELS`) and sent as-is, so
// this table never invents a second spelling of "Risk-off"/"Neutral"/
// "Risk-on". Keyed off the server's `regime` field, never a client-side
// comparison against the score's 35/65 thresholds -- the project rule is no
// score arithmetic in TypeScript, and that includes re-deriving the band.
const REGIME_BADGE_CLASS: Record<string, string> = {
  risk_off: "bg-rose-100 text-rose-700",
  neutral: "bg-slate-100 text-slate-700",
  risk_on: "bg-emerald-100 text-emerald-700",
};
const DEFAULT_BADGE_CLASS = "bg-slate-100 text-slate-700";

// Task 9's four `null_reason` codes (`sentiment/mood/score.py` WARMING_UP /
// NO_WEIGHTS, `sentiment/mood/fit.py` ALL_UNWEIGHTED / INSUFFICIENT_COVERAGE),
// mapped to plain words. A NULL score must say why, in words, never render
// as a blank or a "0" -- this table is display text, not arithmetic.
const NULL_REASON_TEXT: Record<string, string> = {
  warming_up: "Still gathering history — a component needs three years of data before it can be scored.",
  no_weights: "No fitted weights exist yet for this date.",
  all_unweighted: "No component was significant enough to weight today, so no score was composed.",
  insufficient_coverage: "Too few components reported today to compose a reliable score.",
};

function nullReasonText(reason: string | null): string {
  if (reason === null) return "Market mood score is unavailable.";
  return NULL_REASON_TEXT[reason] ?? `Market mood score is unavailable (${reason}).`;
}

function ContributorRow({ component }: { component: MoodComponent }) {
  // Through money.ts's shared sign logic, so a negative contribution reads
  // with the same U+2212 and the same rose-600 as every other fall in the
  // app -- never this component's own hyphen.
  const signed = formatSignedScore(component.contribution);
  const color =
    signed.direction === "up"
      ? "text-emerald-700"
      : signed.direction === "down"
        ? "text-rose-600"
        : "text-slate-600";
  return (
    <div data-testid={`mood-top-${component.key}`} className="flex items-center justify-between text-sm">
      <span className="text-slate-600">{component.label}</span>
      <span className={color}>{signed.text}</span>
    </div>
  );
}

function ScoreBlock({ score }: { score: MoodScore | null | undefined }) {
  if (!score) {
    // Distinct from the tile's own "the daily jobs have not run": a
    // `score: null` response means no `market_mood_daily` row exists at or
    // before the requested date yet, a narrower and truer claim than one
    // about whether today's jobs ran at all.
    return <p data-testid="mood-score-missing" className="text-sm text-slate-500">Market mood score: not computed yet.</p>;
  }
  if (score.score === null) {
    return (
      <p data-testid="mood-score-null" className="text-sm text-slate-500">
        {nullReasonText(score.null_reason)}
      </p>
    );
  }
  const badgeClass = (score.regime && REGIME_BADGE_CLASS[score.regime]) || DEFAULT_BADGE_CLASS;
  return (
    <div data-testid="mood-score" className="space-y-2 rounded-lg border border-slate-200 bg-white p-3">
      <div className="flex flex-wrap items-baseline gap-2">
        {/* The server's string, rendered as sent -- no Number()/toFixed
            round trip, which is exactly what would silently drop a
            trailing significant digit the server chose to send. */}
        <span data-testid="mood-score-value" className="text-2xl font-semibold">
          {score.score}
        </span>
        <span data-testid="mood-score-badge" className={`rounded-full px-2 py-0.5 text-xs font-medium ${badgeClass}`}>
          {score.regime_label}
        </span>
        {/* Always shown, not only when it differs from the tile's own as-of
            date above -- that is what keeps yesterday's score from ever
            reading as today's. */}
        <span data-testid="mood-score-date" className="text-xs text-slate-500">
          as of {score.trade_date}
        </span>
      </div>
      {score.top.length > 0 && (
        <div className="space-y-1" data-testid="mood-contributors">
          {/* Server order, not re-sorted -- `_top_contributors` already
              ranked these by |contribution| on the way out. The rows below
              carry the `mood-top-<key>` testids a resort would reorder. */}
          {score.top.map((component) => (
            <ContributorRow key={component.key} component={component} />
          ))}
        </div>
      )}
    </div>
  );
}

export function MarketMood() {
  const mood = useQuery({ queryKey: ["mood"], queryFn: () => marketDataApi.mood() });

  return (
    <section className="space-y-2">
      <div className="flex items-baseline gap-2">
        <h2 className="text-lg font-semibold">Market mood</h2>
        {mood.data?.as_of && <span className="text-xs text-slate-500">as of {mood.data.as_of}</span>}
      </div>
      {/* "The daily jobs have not run" is a claim about the server, and
          `mood.data?.points ?? []` made it from a request that had not
          answered yet or had failed outright -- the same conflation this wave
          fixed on the Dashboard's own figures, in a component the Dashboard
          renders above them. */}
      {mood.isError ? (
        <p role="alert" className="text-sm text-rose-600">
          {mood.error.message}
        </p>
      ) : !mood.data ? (
        <p className="text-sm text-slate-500">Loading…</p>
      ) : (
        <>
          <ScoreBlock score={mood.data.score} />
          {mood.data.points.length === 0 ? (
            <p className="text-sm text-slate-500">No market data yet — the daily jobs have not run.</p>
          ) : (
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
              {mood.data.points.map((point) => {
                // Through `money.ts`, so a fall reads with the same minus sign and
                // the same red as every other fall in the app -- this component
                // had its own hyphen and its own `red-700`, both on the Dashboard,
                // directly above tiles using U+2212 and `rose-600`.
                const change = formatPct(point.change_pct);
                const color =
                  change.direction === "up"
                    ? "text-emerald-700"
                    : change.direction === "down"
                      ? "text-rose-600"
                      : "text-slate-600";
                return (
                  <div key={point.key} data-testid={`mood-${point.key}`} className="rounded-lg border border-slate-200 bg-white p-3">
                    <div className="text-xs text-slate-500">{point.label}</div>
                    <div className="text-lg font-semibold">{formatValue(point)}</div>
                    <div className={`text-xs ${color}`}>{change.text}</div>
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}
    </section>
  );
}
