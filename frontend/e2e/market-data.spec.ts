import { expect, test } from "@playwright/test";

test("search a stock, view its chart, and check pipeline health", async ({ page }) => {
  await page.goto("/signup");
  await page.getByLabel("Email").fill(`e2e-md-${Date.now()}-${Math.floor(Math.random() * 1e6)}@example.com`);
  await page.getByLabel("Password").fill("long enough pw");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();

  await page.getByRole("combobox", { name: "Search stocks" }).fill("RELI");
  await page.getByRole("option", { name: /RELIANCE/ }).click();
  await expect(page.getByRole("heading", { name: "RELIANCE" })).toBeVisible();
  await page.getByRole("button", { name: "MAX" }).click();
  await expect(page.getByTestId("price-chart")).toBeVisible();

  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "System status" }).click();
  await expect(page.getByRole("heading", { name: "System status" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "eod_ingest" })).toBeVisible();
});
