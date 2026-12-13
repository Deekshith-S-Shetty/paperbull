// Money and quantities arrive from the API as Decimal strings so no precision
// is lost in transit. These helpers format *from the string*: parsing is for
// rendering (digit grouping, sign decisions) and detecting sign, never for
// arithmetic that gets stored or sent back. This is safe for the rupee
// magnitudes involved. Anything that needs arithmetic belongs on the server.

export const DASH = "—";
const MINUS = "−"; // U+2212, not a hyphen: it aligns with digits

const groups = new Intl.NumberFormat("en-IN", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

type Signed = { text: string; direction: "up" | "down" | "flat" };

function sign(value: string): "up" | "down" | "flat" {
  if (value.startsWith("-")) return Number(value) === 0 ? "flat" : "down";
  return Number(value) === 0 ? "flat" : "up";
}

export function formatMoney(value: string | null): string {
  if (value === null) return DASH;
  return `₹${groups.format(Number(value))}`;
}

export function formatPrice(value: string | null): string {
  return formatMoney(value);
}

export function formatQty(value: string | null): string {
  if (value === null) return DASH;
  // The column is NUMERIC(18,8), so whole shares arrive as "10.00000000".
  // Strip only trailing zeros after a decimal point, never significant ones.
  return value.includes(".") ? value.replace(/\.?0+$/, "") : value;
}

export function formatSignedMoney(value: string | null): Signed {
  if (value === null) return { text: DASH, direction: "flat" };
  const direction = sign(value);
  const magnitude = `₹${groups.format(Math.abs(Number(value)))}`;
  if (direction === "flat") return { text: magnitude, direction };
  return { text: `${direction === "down" ? MINUS : "+"}${magnitude}`, direction };
}

// Shared by `formatPct` (a "%" suffix) and the Market Mood card's signed
// contributions (no suffix -- the server sends plain score points, e.g.
// "-8.20", not a percentage). The server already quantized the figure to its
// published scale, so the digits are taken as sent rather than pushed back
// through `toFixed(2)` -- a second rounding of an already-rounded figure can
// only move it away from what the server said. Only the sign glyph is
// replaced: stripping a leading "-" or "+" off a string is not arithmetic.
function formatSigned(value: string | null, suffix: string): Signed {
  if (value === null) return { text: DASH, direction: "flat" };
  const direction = sign(value);
  const magnitude = `${value.replace(/^[-+]/, "")}${suffix}`;
  if (direction === "flat") return { text: magnitude, direction };
  return { text: `${direction === "down" ? MINUS : "+"}${magnitude}`, direction };
}

export function formatPct(value: string | null): Signed {
  return formatSigned(value, "%");
}

// The Market Mood card's per-component contribution ("-8.20" / "+4.10"):
// same sign convention as `formatPct`, but the server's figure is a score
// point, not a percentage, so no "%" is appended.
export function formatSignedScore(value: string | null): Signed {
  return formatSigned(value, "");
}

// The Arena leaderboard's ratio fields (`RowOut.cagr`/`max_drawdown`/
// `cost_drag`/`volatility`/`sharpe`/`return_since_launch`/`turnover`, M3e
// Task 9) are `Decimal` *fractions* at the server's own scale -- "0.1122"
// means 11.22%, not 0.1122%. Turning that into "11.22%" needs a multiply by
// 100, which the Global Constraints forbid doing in TypeScript (no money or
// ratio arithmetic on this side of the wire, whether it is stored, sent, or
// only ever shown on screen -- see the M3e rulings note's T9-R1). So this is
// `formatSignedScore` under a name that reads right at an Arena call site:
// the server's own digits, signed with the app's U+2212/"+" convention, no
// suffix, no rescaling. A reader sees the fraction exactly as the backend
// quantized it, the same way `EquityCurve` shows `indexed` verbatim rather
// than re-deriving it.
export const formatRatio = formatSignedScore;
