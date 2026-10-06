/**
 * @deprecated Dead module — nothing but its own test imports it. Use
 * `lib/money.ts` for anything user-facing. These formatters are *not*
 * equivalent: `formatInr` renders a negative as `-₹120.25` where `formatMoney`
 * renders `₹-120.25`, and that divergence was a live inconsistency in
 * `LivePrice` until M2c's final fix wave routed it through the money layer.
 * Reintroducing a call here reintroduces the divergence.
 */
const inr = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatInr(value: number): string {
  return inr.format(value);
}

export function formatChange(last: number, prev: number): { text: string; direction: "up" | "down" | "flat" } {
  const diff = Math.round((last - prev) * 100) / 100;
  const pct = prev === 0 ? 0 : (diff / prev) * 100;
  const direction = diff > 0 ? "up" : diff < 0 ? "down" : "flat";
  const sign = direction === "up" ? "+" : direction === "down" ? "-" : "";
  return { text: `${sign}${Math.abs(diff).toFixed(2)} (${sign}${Math.abs(pct).toFixed(2)}%)`, direction };
}
