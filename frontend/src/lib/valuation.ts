import type { Holding } from "../api/types";

type Valuation = {
  // The market value of the positions held, *not* what they cost: nothing on
  // the client sums buy prices, and the spec asks for no invested-cost
  // figure. Named for what it is so the code and the "Holdings value" label
  // on screen say the same thing -- calling it `invested` let both screens
  // print a cost figure that was really a market value, so "Invested +
  // Unrealised" visibly contradicted "Total value" two cells away.
  holdingsValue: string;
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

// Cash plus what the positions are worth right now. A holding with no known price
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
  let holdingsValue = 0;
  let unrealised = 0;
  let realised = 0;
  let unpriced = 0;
  for (const h of holdings) {
    realised += Number(h.realised_pnl);
    if (h.market_value === null) {
      unpriced += 1;
      continue;
    }
    holdingsValue += Number(h.market_value);
    unrealised += Number(h.unrealised_pnl ?? "0");
  }
  return {
    holdingsValue: holdingsValue.toFixed(2),
    total: (Number(cash) + holdingsValue).toFixed(2),
    unrealised: unrealised.toFixed(2),
    realised: realised.toFixed(2),
    unpriced,
  };
}
