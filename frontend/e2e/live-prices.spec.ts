import { expect, test } from "@playwright/test";
import { login } from "./helpers";

test("a seeded stock shows a price and a data-source badge", async ({ page }) => {
  await login(page);
  await page.getByRole("combobox", { name: "Search stocks" }).fill("RELIANCE");
  await page.getByRole("option", { name: /RELIANCE/ }).first().click();

  await expect(page.getByTestId("live-price")).toContainText("₹");
  const badge = page.getByRole("status");
  await expect(badge).toContainText(/Delayed · replay|Market closed|Not streaming/);
  await expect(badge).toHaveAttribute("title", /.+/);
});
