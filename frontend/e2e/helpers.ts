import { expect, type Page } from "@playwright/test";

/**
 * Sign up a fresh user and land on the Dashboard. Every spec that needs an
 * authenticated session gets its own unique account (mirrors the pattern in
 * auth.spec.ts / market-data.spec.ts) so specs stay independent of each
 * other and of whatever is already in the seeded demo database.
 */
export async function login(page: Page): Promise<void> {
  const email = `e2e-${Date.now()}-${Math.floor(Math.random() * 1e6)}@example.com`;
  await page.goto("/signup");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill("long enough pw");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();
}
