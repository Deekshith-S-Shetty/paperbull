export type RangeKey = "3M" | "1Y" | "5Y" | "MAX";
export const RANGES: RangeKey[] = ["3M", "1Y", "5Y", "MAX"];

const MONTHS_BACK: Record<RangeKey, number> = { "3M": 3, "1Y": 12, "5Y": 60, MAX: 144 };

function daysInMonth(year: number, month: number): number {
  // month is 0-based; day 0 of the next month is the last day of `month`.
  return new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
}

export function rangeStart(range: RangeKey, today: string): string {
  const [year, month, day] = today.split("-").map(Number);
  const monthsBack = MONTHS_BACK[range];
  const totalMonths = year * 12 + (month - 1) - monthsBack;
  const targetYear = Math.floor(totalMonths / 12);
  const targetMonth = totalMonths - targetYear * 12; // 0-based
  const clampedDay = Math.min(day, daysInMonth(targetYear, targetMonth));
  const d = new Date(Date.UTC(targetYear, targetMonth, clampedDay));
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
