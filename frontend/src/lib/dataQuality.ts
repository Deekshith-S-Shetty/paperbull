// The API's price-provenance vocabulary, in words a trader reads. One place
// for it so that no screen prints a raw token (`delayed`, `eod_close`,
// `upstox_ws`, `replay`) and no two screens word the same state differently:
// HoldingsTable, WatchlistPage, OrderTicket and DataStatusBadge all route
// through here.
//
// `source` decides the wording whenever it is known, because the mode alone
// cannot say *what kind* of stale a price is. `last_known.MAX_CANDLE_AGE` is
// 365 days, deliberately widened so a suspended holding keeps its last print
// rather than blanking out -- so a position can be valued at a year-old close
// while a chip reading "Delayed" implies minutes. `eod_close` is the source
// that tells those two apart, and "At last close" is a sentence nobody reads
// as "fifteen minutes".
const BY_SOURCE: Record<string, string> = {
  eod_close: "At last close",
  replay: "Replay",
};

const BY_MODE: Record<string, string> = {
  live: "Live",
  delayed: "Delayed",
  reconciled: "Reconciled",
};

// An unrecognised token is spelled out rather than hidden, the same choice
// `OrderTicket.chargeLabel` makes for a charge key: a value the backend adds
// later shows up under a plainer name instead of silently vanishing.
function spellOut(token: string): string {
  return token.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

// Takes a non-null mode, because every caller has already decided it has a
// quality worth showing -- "is there anything to say here" is each surface's
// own question (an unpriced holding says nothing at all), and folding it in
// here would mean every caller handling a null this function invented.
export function priceQualityLabel(mode: string, source?: string | null): string {
  if (source) {
    const bySource = BY_SOURCE[source];
    if (bySource !== undefined) return bySource;
  }
  return BY_MODE[mode] ?? spellOut(mode);
}
