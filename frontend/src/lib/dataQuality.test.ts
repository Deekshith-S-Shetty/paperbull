import { describe, expect, it } from "vitest";
import { priceQualityLabel } from "./dataQuality";

describe("priceQualityLabel", () => {
  it("says which kind of stale a daily close is, rather than implying minutes", () => {
    // `MAX_CANDLE_AGE` is a year, so a "Delayed" chip over an eod_close price
    // can be implying minutes for a price that is months old.
    expect(priceQualityLabel("delayed", "eod_close")).toBe("At last close");
  });

  it("names a replayed price as a replay", () => {
    expect(priceQualityLabel("delayed", "replay")).toBe("Replay");
  });

  it("calls a genuinely delayed feed delayed, without naming the library behind it", () => {
    expect(priceQualityLabel("delayed", "yfinance")).toBe("Delayed");
    expect(priceQualityLabel("delayed", "upstox_rest")).toBe("Delayed");
  });

  it("calls a live price live, without naming the socket behind it", () => {
    expect(priceQualityLabel("live", "upstox_ws")).toBe("Live");
  });

  it("works from the mode alone, for the surfaces that never receive a source", () => {
    // HoldingOut.data_quality and OrderPreviewOut.data_quality carry no
    // source, so these two have to read correctly with nothing beside them.
    expect(priceQualityLabel("delayed")).toBe("Delayed");
    expect(priceQualityLabel("live")).toBe("Live");
    expect(priceQualityLabel("reconciled")).toBe("Reconciled");
  });

  it("spells out a token it does not know rather than leaking it raw or hiding it", () => {
    // A mode or source the backend adds later must not reach a user as
    // `some_new_feed`, and must not vanish either.
    expect(priceQualityLabel("some_new_mode")).toBe("Some New Mode");
    expect(priceQualityLabel("delayed", "")).toBe("Delayed");
  });
});
