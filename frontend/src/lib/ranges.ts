export type RangeKey = "3M" | "1Y" | "5Y" | "MAX";
export const RANGES: RangeKey[] = ["3M", "1Y", "5Y", "MAX"];

const MONTHS_BACK: Record<RangeKey, number> = { "3M": 3, "1Y": 12, "5Y": 60, MAX: 144 };

export function rangeStart(range: RangeKey, today: string): string {
  const d = new Date(`${today}T00:00:00Z`);
  d.setUTCMonth(d.getUTCMonth() - MONTHS_BACK[range]);
  if (range === "MAX") d.setUTCDate(d.getUTCDate() + 1); // stay within the API's 12-year limit
  return d.toISOString().slice(0, 10);
}

export function todayIst(now: Date = new Date()): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
}
