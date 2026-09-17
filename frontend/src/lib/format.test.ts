import { describe, expect, it } from "vitest";
import { formatChange, formatInr } from "./format";

describe("format", () => {
  it("formats rupees with Indian grouping", () => {
    expect(formatInr(1257.5)).toBe("₹1,257.50");
    expect(formatInr(123456.789)).toBe("₹1,23,456.79");
  });

  it("formats change with sign and percent", () => {
    expect(formatChange(1257.5, 1274)).toEqual({ text: "-16.50 (-1.30%)", direction: "down" });
    expect(formatChange(1036.5, 1035)).toEqual({ text: "+1.50 (+0.14%)", direction: "up" });
    expect(formatChange(63, 63)).toEqual({ text: "0.00 (0.00%)", direction: "flat" });
  });
});
