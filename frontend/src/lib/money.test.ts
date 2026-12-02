import { describe, expect, it } from "vitest";
import { DASH, formatMoney, formatPct, formatPrice, formatQty, formatSignedMoney, formatSignedScore } from "./money";

describe("formatMoney", () => {
  it("renders a decimal string as rupees with two places", () => {
    expect(formatMoney("1234.5")).toBe("₹1,234.50");
    expect(formatMoney("1000000.00")).toBe("₹10,00,000.00");
  });

  it("renders a missing value as a dash, never as zero", () => {
    expect(formatMoney(null)).toBe(DASH);
  });

  it("keeps paise exactly as sent rather than re-rounding", () => {
    expect(formatMoney("148.43")).toBe("₹148.43");
    expect(formatMoney("125838.84")).toBe("₹1,25,838.84");
  });
});

describe("formatQty", () => {
  it("drops the trailing zeros the eight-decimal column carries", () => {
    expect(formatQty("10.00000000")).toBe("10");
    expect(formatQty("0.50000000")).toBe("0.5");
  });

  it("handles integer part ending in zero without leaving a trailing dot", () => {
    // This tests the `\.?` in the regex: without the optional dot, `/0+$/` would leave "100."
    expect(formatQty("100.00000000")).toBe("100");
  });

  it("never drops a significant digit", () => {
    expect(formatQty("10.10000000")).toBe("10.1");
  });

  it("leaves values unchanged if they do not end in zero", () => {
    expect(formatQty("1.00000001")).toBe("1.00000001");
  });

  it("renders zero as zero", () => {
    expect(formatQty("0.00000000")).toBe("0");
  });

  it("renders a missing quantity as a dash", () => {
    expect(formatQty(null)).toBe(DASH);
  });
});

describe("formatPrice", () => {
  it("renders a four-decimal price to paise", () => {
    expect(formatPrice("1250.6500")).toBe("₹1,250.65");
  });

  it("renders a missing price as a dash", () => {
    expect(formatPrice(null)).toBe(DASH);
  });
});

describe("formatSignedMoney", () => {
  it("marks a loss down and uses a real minus sign", () => {
    expect(formatSignedMoney("-3.90")).toEqual({ text: "−₹3.90", direction: "down" });
  });

  it("marks a gain up with an explicit plus", () => {
    expect(formatSignedMoney("4849.80")).toEqual({ text: "+₹4,849.80", direction: "up" });
  });

  it("treats exact zero as flat with no sign", () => {
    expect(formatSignedMoney("0.00")).toEqual({ text: "₹0.00", direction: "flat" });
  });

  it("treats negative zero as flat, not a loss", () => {
    expect(formatSignedMoney("-0.00")).toEqual({ text: "₹0.00", direction: "flat" });
  });

  it("renders a missing value as a flat dash", () => {
    expect(formatSignedMoney(null)).toEqual({ text: DASH, direction: "flat" });
  });
});

describe("formatPct", () => {
  it("signs and suffixes a percentage", () => {
    expect(formatPct("-0.88")).toEqual({ text: "−0.88%", direction: "down" });
    expect(formatPct("7.19")).toEqual({ text: "+7.19%", direction: "up" });
  });

  it("treats zero percentage as flat with no sign", () => {
    expect(formatPct("0.00")).toEqual({ text: "0.00%", direction: "flat" });
  });

  it("renders a missing percentage as a flat dash", () => {
    expect(formatPct(null)).toEqual({ text: DASH, direction: "flat" });
  });

  it("keeps the server's own digits rather than re-rounding them", () => {
    // `OrderPreviewOut.slippage_pct` is published at four decimals and
    // `MoodPointOut.change_pct` at two; re-rounding either here can only move a
    // figure away from what the server said it was.
    expect(formatPct("0.0510")).toEqual({ text: "+0.0510%", direction: "up" });
    expect(formatPct("-0.0049")).toEqual({ text: "−0.0049%", direction: "down" });
  });
});

describe("formatSignedScore", () => {
  it("signs a score point with no suffix, unlike formatPct", () => {
    // `MoodComponentOut.contribution` is a score point ("-8.20"), not a
    // percentage -- no "%" belongs on it, which is the one difference from
    // `formatPct` sharing the same sign logic.
    expect(formatSignedScore("-8.20")).toEqual({ text: "−8.20", direction: "down" });
    expect(formatSignedScore("4.10")).toEqual({ text: "+4.10", direction: "up" });
  });

  it("treats zero as flat with no sign", () => {
    expect(formatSignedScore("0.00")).toEqual({ text: "0.00", direction: "flat" });
  });

  it("renders a missing contribution as a flat dash", () => {
    expect(formatSignedScore(null)).toEqual({ text: DASH, direction: "flat" });
  });
});
