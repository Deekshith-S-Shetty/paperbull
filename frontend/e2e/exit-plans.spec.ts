import { expect, type Page, test } from "@playwright/test";
import { login } from "./helpers";

// Round figures either side of the demo bhavcopy's RELIANCE close (~₹1,257),
// chosen so neither leg can be rejected for the one pair rule the server
// enforces (stop below target) and so both align to any tick size. They are
// deliberately nowhere near the price: a stop this far below cannot fire
// during the run and turn the holding the plan is attached to into a closed
// position mid-spec.
const STOP = "1000.00";
const TARGET = "1500.00";

// What those two come back as. Prices are `NUMERIC(14, 4)` and the API
// echoes a stored plan at that scale, so the typed "1000.00" returns as
// "1000.0000". Matched as a pattern on the figure rather than as that exact
// string so the assertion survives a change to the column's scale while
// still failing on any change to the value -- and matched as a *string*
// rather than parsed, because nothing about money is computed in the
// browser, test code included.
const STOP_ECHO = /^1000(\.0+)?$/;
const TARGET_ECHO = /^1500(\.0+)?$/;

// Three inputs carry one-word labels that could plausibly recur elsewhere on
// the stock page, so each is matched exactly rather than as a substring.
function stopInput(page: Page) {
  return page.getByLabel("Stop-loss", { exact: true });
}
function targetInput(page: Page) {
  return page.getByLabel("Target", { exact: true });
}

// Signing up gives a clean account every run, so this spec never depends on
// state left by another test, or by whatever is already in the seeded demo
// database. A fresh account in particular holds nothing, which is what makes
// the "no plan yet" starting state below deterministic.
test("set a stop and a target with a buy, then reload and see what persisted", async ({
  page,
}) => {
  await login(page);

  await page.getByRole("button", { name: "Create a portfolio" }).click();

  await page.getByRole("combobox", { name: "Search stocks" }).fill("RELIANCE");
  await page.getByRole("option", { name: /RELIANCE/ }).first().click();
  // Exact: with a portfolio already in hand the order ticket also renders an
  // h2 "Trade RELIANCE", which a plain substring match would match too.
  await expect(page.getByRole("heading", { name: "RELIANCE", exact: true })).toBeVisible();

  // A fresh account holds nothing, so whether an exit plan can be attached
  // at all depends on whether this order will fill -- and that is not known
  // until a quantity has been typed and the preview has answered. Until
  // then the ticket says so instead of offering three fields it may have no
  // holding to save them against. This is also the wait for the plan fetch
  // to settle, and it asserts the starting state: nothing set yet.
  await expect(page.getByText("Enter a quantity")).toBeVisible();
  await expect(stopInput(page)).toBeHidden();

  await page.getByLabel(/quantity/i).fill("1");

  // The submit button stays disabled for exactly as long as the quote is
  // unsettled, so waiting for it to become enabled is what proves the panel
  // has settled; reading the fills-now sentence any earlier could catch the
  // ticket mid-"Calculating…" and read a fillable order as pending.
  const placeButton = page.getByRole("button", { name: /^Place (pending )?order$/ });
  await expect(placeButton).toBeEnabled();
  const willFill = await page.getByText("This order will fill now.").isVisible();

  // The one branch this spec cannot control: whether the market is open. It
  // is not a tolerance on a flaky assertion -- the two sides assert
  // *different, fully determined* outcomes, because an exit plan is keyed on
  // a holding (spec §4.3, "one exit plan per holding") and only a fill
  // creates one. A filled buy has a holding for the plan to attach to; a
  // pending buy, for an account holding nothing, has none and cannot have
  // one until it fills.
  if (!willFill) {
    // Outside market hours the order is accepted and left pending, so there
    // is no holding to attach anything to. The ticket now says that up
    // front and offers no fields, rather than taking three figures and
    // answering with the server's raw "No holding on instrument <id>" in
    // the panel where they were typed.
    await expect(page.getByText(/attaches to shares you actually hold/)).toBeVisible();
    await expect(stopInput(page)).toBeHidden();

    await placeButton.click();
    await expect(page.getByText(/^Order pending\b/i)).toBeVisible();
    // Nothing was sent, so there is nothing for the server to refuse.
    await expect(page.getByText(/No holding on instrument \d+/)).toBeHidden();

    await page.reload();

    // A cold load with nothing held and no quantity typed is back to the
    // starting state -- and in particular not the keep/replace prompt,
    // which would mean a plan exists.
    await expect(page.getByText("Enter a quantity")).toBeVisible();
    await expect(page.getByText("This holding already has an exit plan")).toBeHidden();
    return;
  }

  // This order fills, so a holding will exist the moment it does and the
  // three fields are offered.
  await expect(stopInput(page)).toBeVisible();
  await expect(stopInput(page)).toHaveValue("");
  await stopInput(page).fill(STOP);
  await targetInput(page).fill(TARGET);

  await placeButton.click();
  await expect(page.getByText(/^Order filled\b/i)).toBeVisible();

  // The ticket writes the plan only after the order it belongs to has gone
  // through, so the PUT is in flight at this point. Its landing is
  // observable without a reload: the plan query is invalidated, the
  // now-existing plan meets a position that exists, and §4.3's keep/replace
  // prompt replaces the inputs. Waiting for that is what makes the reload
  // below a test of what the server stored rather than a race with the
  // write.
  await expect(page.getByText("This holding already has an exit plan")).toBeVisible();

  await page.reload();

  // Back from a cold load, so this prompt is driven by what the server
  // returned for a page that has no memory of having typed anything -- and
  // it appears with no quantity entered, because the holding itself is now
  // what makes a plan attachable.
  await expect(page.getByText("This holding already has an exit plan")).toBeVisible();

  // The stored figures are on screen in the prompt itself, before anything
  // is clicked: an existing plan has to be visible wherever it can be
  // overwritten, which is the whole reason a full-replace PUT is safe to
  // offer here.
  await expect(page.getByText(/Stop-loss ₹1,000/)).toBeVisible();
  await expect(page.getByText(/Target ₹1,500/)).toBeVisible();

  // Replace pre-fills from the stored plan, which is the strongest form of
  // the round trip available through the UI: these are the figures the
  // server handed back on a fresh page load, not the ones this spec typed
  // into fields that were never cleared.
  await page.getByRole("button", { name: "Replace" }).click();
  await expect(stopInput(page)).toHaveValue(STOP_ECHO);
  await expect(targetInput(page)).toHaveValue(TARGET_ECHO);
});
