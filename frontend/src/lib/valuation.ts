import type { Holding } from "../api/types";

export type Valuation = {
  invested: string;
  total: string;
  unrealised: string;
  realised: string;
  // Count of holdings with no known price -- a suspended instrument with no
  // print at all, now that the backend falls back to the last daily close
  // whenever the market is shut. Surfaced separately so the screen says why
  // the total looks lower than "cash + every position's value" rather than
  // just being wrong silently.
  unpriced: number;
};

// Cash plus what the positions are worth. A holding with no known price
// contributes nothing to the total and is counted separately instead of
// being treated as a zero -- the same rule HoldingsTable follows for its own
// cells (last_price, market_value and unrealised_pnl arrive null together).
// Realised P&L is booked already and independent of the current price, so it
// is always counted, priced or not.
//
// Exported from here, not from PortfolioPage, so the Dashboard (Task 12) can
// compute the same figures from the same function instead of growing a second
// definition of what a portfolio is worth -- exactly the duplicate-money-logic
// problem the backend's preview endpoint exists to prevent on its side.
export function valuation(cash: string, holdings: Holding[]): Valuation {
  let invested = 0;
  let unrealised = 0;
  let realised = 0;
  let unpriced = 0;
  for (const h of holdings) {
    realised += Number(h.realised_pnl);
    if (h.market_value === null) {
      unpriced += 1;
      continue;
    }
    invested += Number(h.market_value);
    unrealised += Number(h.unrealised_pnl ?? "0");
  }
  return {
    invested: invested.toFixed(2),
    total: (Number(cash) + invested).toFixed(2),
    unrealised: unrealised.toFixed(2),
    realised: realised.toFixed(2),
    unpriced,
  };
}
