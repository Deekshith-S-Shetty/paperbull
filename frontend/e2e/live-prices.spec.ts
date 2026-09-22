import { expect, test } from "@playwright/test";
import { login } from "./helpers";

test("a seeded stock shows a price and a data-source badge", async ({ page }) => {
  await login(page);
  await page.getByRole("combobox", { name: "Search stocks" }).fill("RELIANCE");
  await page.getByRole("option", { name: /RELIANCE/ }).first().click();

  await expect(page.getByTestId("live-price")).toContainText("₹");

  // The badge and the "As of" timestamp are the two signals that actually
  // depend on seed_live_demo having run: an unseeded page still renders a
  // price (from the M1a daily-candle fallback) and still renders *a* badge
  // (the default "off"/"feed not running" status, which also happens to
  // read "Not streaming"), so asserting on those alone would pass whether or
  // not seeding ever worked. Pin the exact seeded text instead.
  const badge = page.getByRole("status");
  await expect(badge).toContainText("Delayed · replay");
  await expect(badge).toHaveAttribute("title", /.+/);
  await expect(page.getByText(/^As of .+ IST$/)).toBeVisible();
});
