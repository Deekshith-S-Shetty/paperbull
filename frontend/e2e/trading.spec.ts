import { expect, type Page, test } from "@playwright/test";
import { login } from "./helpers";

// Both the Dashboard and Portfolio screens show a "Total value"/"Portfolio
// value" stat that equals "Cash" exactly while there are no holdings yet --
// so a bare page.getByText("₹10,00,000.00") matches two <dd>s at once and
// trips Playwright's strict mode. Scoping to the <dd> that follows the
// "Cash" <dt> names the figure this spec actually means.
function cash(page: Page) {
  return page.locator('dt:text-is("Cash") + dd');
}

// Signing up gives a clean account every run, so this spec never depends on
// state left by another test, or by whatever is already in the seeded demo
// database.
test("place an order and see it in the portfolio and the blotter", async ({ page }) => {
  await login(page);

  // A new account has no portfolio yet.
  await page.getByRole("button", { name: "Create a portfolio" }).click();
  await expect(cash(page)).toHaveText("₹10,00,000.00");

  // Find a stock through the global search and open it.
  await page.getByRole("combobox", { name: "Search stocks" }).fill("RELIANCE");
  await page.getByRole("option", { name: /RELIANCE/ }).first().click();
  // Exact: with a portfolio already in hand, the order ticket below also
  // renders an h2 "Trade RELIANCE", which a plain substring match for
  // "RELIANCE" would match too.
  await expect(page.getByRole("heading", { name: "RELIANCE", exact: true })).toBeVisible();

  // The ticket quotes before anything is placed.
  await page.getByLabel(/quantity/i).fill("1");
  await expect(page.getByText(/total required/i)).toBeVisible();

  // The submit button reads "Place order" when the preview says the order
  // will fill now, and "Place pending order" when it will not -- which is
  // the branch that runs outside market hours, i.e. most of the day. It
  // stays disabled for exactly as long as the quote is unsettled, so
  // waiting for it to become enabled is what proves the panel below has
  // actually settled; reading the ticket's sentence any earlier (e.g. via a
  // bare isVisible()) could still catch it showing "Calculating…" and read
  // a fillable order as pending.
  const placeButton = page.getByRole("button", { name: /^Place (pending )?order$/ });
  await expect(placeButton).toBeEnabled();
  const willFill = await page.getByText("This order will fill now.").isVisible();
  // Both branches below pass, so the reporter alone cannot say which one ran.
  // M2b's deferred note records that both of its Playwright runs landed after
  // midnight IST and took the pending branch every time, leaving the
  // fills-now half of this spec unexercised in a browser without anyone being
  // able to tell from the output. Printing the condition makes the branch a
  // measurement rather than an assumption.
  console.log(`[trading.spec] branch=${willFill ? "fills-now" : "market-closed"}`);

  await placeButton.click();
  // The placement confirmation is its own sentence ("Order filled at
  // ₹…." or "Order pending."), asserted by that text rather than by
  // role="status" alone -- the stock page already carries other status
  // badges (the live-price feed badge, the preview's own data-quality
  // badge), so a bare role query would be ambiguous here too.
  await expect(page.getByText(/^Order (filled|pending)\b/i)).toBeVisible();

  await page.getByRole("link", { name: /^Orders$/ }).click();
  const orderRow = page.getByRole("row", { name: /RELIANCE/ });
  await expect(orderRow).toBeVisible();

  if (willFill) {
    await expect(orderRow).toContainText(/filled/i);

    await page.getByRole("link", { name: /^Portfolio$/ }).click();
    const holdingRow = page.getByRole("row", { name: /RELIANCE/ });
    // The Qty column is the row's first <td> (the stock name cell is a
    // <th scope="row">, not a <td>), so this is the holding's quantity, not
    // just any "1" somewhere in the row.
    await expect(holdingRow.getByRole("cell").first()).toHaveText("1");

    // Cash fell by the turnover plus charges. Asserted positively -- less
    // than the starting capital -- rather than as the absence of the
    // starting figure, which would also pass if the page had failed to
    // render at all.
    // Matched as a rupee figure before being parsed: `Number("")` is 0, so a
    // cash element that rendered empty would otherwise satisfy the
    // less-than-starting-capital check and read as a pass.
    //
    // Both assertions auto-retry, which a `const cashText = await
    // cash(page).innerText()` read does not -- and that difference is the
    // whole of it. Nothing invalidates the ["portfolio", id] query this tile
    // reads when an order fills (neither OrderTicket's own onSuccess nor
    // useLiveOrders touches that key), so this screen mounts, paints the
    // cached pre-trade ₹10,00,000.00, and corrects it only when the
    // mount-time background refetch lands. Measured here the first time this
    // branch ever ran in a browser: the one-shot read caught the stale paint
    // and failed on a figure the server had right all along. The staleness
    // itself is carried in M2d's deferred note, where the fix belongs with
    // whichever milestone next touches these two screens.
    await expect(cash(page)).toHaveText(/^₹[\d,]+\.\d{2}$/);
    await expect
      .poll(async () => Number((await cash(page).innerText()).replace(/[₹,]/g, "")))
      .toBeLessThan(1_000_000);
    const cashAmount = Number((await cash(page).innerText()).replace(/[₹,]/g, ""));
    expect(cashAmount).toBeGreaterThan(0);
  } else {
    // Outside market hours the order is correctly accepted and left
    // pending, with cash reserved against it rather than spent.
    await expect(orderRow).toContainText(/pending/i);
    await orderRow.getByRole("button", { name: "Cancel" }).click();
    await expect(page.getByRole("row", { name: /RELIANCE/ })).toContainText(/cancelled/i);

    // Cancelling released the reservation, so cash is back to the full
    // starting capital.
    await page.getByRole("link", { name: /^Portfolio$/ }).click();
    await expect(cash(page)).toHaveText("₹10,00,000.00");
  }
});
