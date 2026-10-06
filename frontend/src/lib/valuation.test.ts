import { describe, expect, it } from "vitest";
import type { Holding } from "../api/types";
import { valuation } from "./valuation";

const held: Holding = {
  instrument_id: 7,
  symbol: "RELIANCE",
  qty: "10.00000000",
  avg_cost: "1250.6500",
  realised_pnl: "0.00",
  last_price: "1300.0000",
  market_value: "13000.00",
  unrealised_pnl: "493.50",
  data_quality: "live",
  is_suspended: false,
  opened_at: "2026-09-30T04:05:00Z",
};

describe("valuation", () => {
  it("totals cash plus the market value of what is held", () => {
    expect(valuation("987340.86", [held]).total).toBe("1000340.86");
  });

  it("sums the market value of the holdings and their unrealised P&L", () => {
    const second = { ...held, instrument_id: 8, symbol: "TCS", market_value: "2000.00", unrealised_pnl: "50.00" };
    const money = valuation("0.00", [held, second]);
    expect(money.holdingsValue).toBe("15000.00");
    expect(money.unrealised).toBe("543.50");
  });

  // A suspended instrument with no print at all is the one case a missing
  // price still shows up, now that the backend falls back to the last daily
  // close whenever the market is shut. Treating that as a zero would silently
  // understate the portfolio, so it must contribute nothing and be counted.
  it("excludes a holding with no known price from the total rather than treating it as zero", () => {
    const unpriced: Holding = {
      ...held,
      instrument_id: 9,
      symbol: "SUSPENDED",
      last_price: null,
      market_value: null,
      unrealised_pnl: null,
      data_quality: null,
    };
    const money = valuation("987340.86", [held, unpriced]);
    // Same total as with `held` alone: the unpriced holding adds nothing.
    expect(money.total).toBe("1000340.86");
    expect(money.holdingsValue).toBe("13000.00");
    expect(money.unpriced).toBe(1);
  });

  it("still counts a booked realised P&L for an unpriced holding", () => {
    const unpriced: Holding = {
      ...held,
      instrument_id: 9,
      symbol: "SUSPENDED",
      last_price: null,
      market_value: null,
      unrealised_pnl: null,
      data_quality: null,
      realised_pnl: "15.00",
    };
    expect(valuation("0.00", [unpriced]).realised).toBe("15.00");
  });

  it("reports zero unpriced positions when every holding has a price", () => {
    expect(valuation("0.00", [held]).unpriced).toBe(0);
  });

  // Every case above is a gain. A loss is the ordinary case for a new
  // trader, and this is now a shared contract the Dashboard (Task 12) also
  // depends on -- so pin that a negative figure comes through as a negative
  // figure rather than being absolute-valued somewhere along the way.
  it("carries a loss through as a negative number, not an absolute value", () => {
    const losing = { ...held, market_value: "-500.00", unrealised_pnl: "-800.00" };
    const money = valuation("100.00", [losing]);
    expect(money.unrealised).toBe("-800.00");
    expect(money.holdingsValue).toBe("-500.00");
    // 100.00 cash + (-500.00) of holdings value
    expect(money.total).toBe("-400.00");
  });

  it("handles no holdings at all", () => {
    expect(valuation("1000000.00", [])).toEqual({
      holdingsValue: "0.00",
      total: "1000000.00",
      unrealised: "0.00",
      realised: "0.00",
      unpriced: 0,
    });
  });
});
