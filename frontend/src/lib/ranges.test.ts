import { describe, expect, it } from "vitest";
import { rangeStart, todayIst } from "./ranges";

describe("ranges", () => {
  it("computes range starts", () => {
    expect(rangeStart("3M", "2026-09-15")).toBe("2026-06-15");
    expect(rangeStart("1Y", "2026-09-15")).toBe("2025-09-15");
    expect(rangeStart("5Y", "2026-09-15")).toBe("2021-09-15");
    expect(rangeStart("MAX", "2026-09-15")).toBe("2014-09-16");
  });

  it("clamps to the target month's last day when it overflows", () => {
    expect(rangeStart("3M", "2026-05-31")).toBe("2026-02-28");
    expect(rangeStart("1Y", "2024-02-29")).toBe("2023-02-28");
    expect(rangeStart("3M", "2026-08-31")).toBe("2026-05-31");
  });

  it("uses the IST calendar date", () => {
    expect(todayIst(new Date("2026-09-15T20:00:00Z"))).toBe("2026-09-16");
    expect(todayIst(new Date("2026-09-15T10:00:00Z"))).toBe("2026-09-15");
  });
});
