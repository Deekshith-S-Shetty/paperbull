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

// For a ratio that is *not* a percentage -- `RowOut.sharpe` (a Sharpe
// ratio) and `turnover` (a multiple) are the two on the Arena leaderboard,
// M3e Task 9. `formatSignedScore` under a name that reads right at a ratio
// call site: the server's own digits, signed with the app's U+2212/"+"
// convention, no suffix, no rescaling.
//
// T9-R1 originally extended this same no-rescaling treatment to `cagr`/
// `max_drawdown`/`cost_drag`/`return_since_launch` too, reasoning that any
// multiply-by-100 was "ratio arithmetic" the Global Constraints forbid.
// **Superseded by the owner's review (T9-R1's supersession, below,
// `docs/superpowers/notes/2026-12-09-m3e-rulings.md`'s Task 9 section):**
// `constraints.md`'s own rule bars only money arithmetic "that is stored or
// sent" -- these four are ratios, not money, and the only thing done with
// the result is painting it on screen. They are percentages by the spec's
// own words ("CAGR after costs", "max drawdown") and now go through
// `formatPctFromFraction` below, never this function.
export const formatRatio = formatSignedScore;

// `cagr`, `max_drawdown`, `cost_drag` and `return_since_launch` -- the
// Arena leaderboard's *percentage* ratios (T9-R1, superseded). Every one
// of them is a `Ratio` (`recommendations/arena/routes.py`), quantized to
// `RATIO_SCALE = Decimal("0.0000000001")` before
// `PlainSerializer(lambda v: format(v, "f"), ...)` puts it on the wire
// (`repository.py`), so a non-null value is always syntactically
// `[-]?\d+\.\d{10}` -- exactly ten fractional digits, never fewer. That
// fixed, known scale is what makes "read the fraction as a percentage"
// mechanical and exact: shifting the decimal point two places right is
// string slicing on a digit string, never `Number()`/`parseFloat`, never
// float arithmetic -- display formatting, not the arithmetic the Global
// Constraints bar (money/ratio arithmetic that is stored or sent; this is
// neither). `"0.1121763794"` -> `"+11.22%"`; `"-0.0512000000"` ->
// `"−5.12%"`; `"0.1299995000"` -> `"+13.00%"` (the 9th digit carries the
// rounded hundredths past "99").
export function formatPctFromFraction(value: string | null): Signed {
  if (value === null) return { text: DASH, direction: "flat" };
  const direction = sign(value);
  const digits = value.replace(/^[-+]/, "");
  const [intPart, fracPart = ""] = digits.split(".");
  // Defensive: the server always sends exactly 10 fractional digits, but
  // this never assumes it blindly.
  const frac = fracPart.padEnd(10, "0").slice(0, 10);
  // The shift: the first two fractional digits join the integer part.
  // Leading zeros picked up by the join (or already present, e.g. "0" on
  // its own) are stripped back down to a bare "0" if nothing real is left
  // -- plain string surgery, not a numeric reinterpretation.
  let newInt = (intPart + frac.slice(0, 2)).replace(/^0+(?=\d)/, "");
  const rest = frac.slice(2); // 8 digits remain after the shift
  let twoDp = rest.slice(0, 2);
  // Round half up on the 2dp cut by inspecting the single next digit --
  // reading one ASCII character to decide rounding, never a float read of
  // the value being formatted.
  if (Number(rest[2]) >= 5) {
    const bumped = Number(twoDp) + 1;
    if (bumped > 99) {
      newInt = (BigInt(newInt) + 1n).toString();
      twoDp = "00";
    } else {
      twoDp = bumped.toString().padStart(2, "0");
    }
  }
  const magnitude = `${newInt}.${twoDp}%`;
  if (direction === "flat") return { text: magnitude, direction };
  return { text: `${direction === "down" ? MINUS : "+"}${magnitude}`, direction };
}

// Arena's own name for `formatPctFromFraction` at its call sites.
export const formatRatioPct = formatPctFromFraction;
