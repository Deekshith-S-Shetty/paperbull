import { describe, expect, it } from "vitest";
import { cancelReasonLabel } from "./orderCopy";

describe("cancelReasonLabel", () => {
  it("explains a corporate-action cancellation without overclaiming its scope", () => {
    // Task 8's own finding: the applier cancels only this order -- a pending
    // limit order placed at or before the application's recorded time on the
    // affected instrument -- never every pending order and never every order
    // on the instrument. "every"/"all your" would overclaim that scope.
    expect(cancelReasonLabel("corporate_action")).toBe(
      "This order was cancelled because of a corporate action.",
    );
    expect(cancelReasonLabel("corporate_action")).not.toMatch(/every|all your/i);
  });

  it("spells out a reason it does not recognise rather than leaking it raw or hiding it", () => {
    // CancelReason is an enum with exactly one member today; a value this
    // map does not know is possible later and must not render a raw token
    // with an underscore in front of a user, or vanish silently.
    expect(cancelReasonLabel("some_new_reason")).toContain("Some New Reason");
  });

  it("still says the cancellation was automatic for a reason it does not recognise", () => {
    // Order.cancel_reason is set only by the engine, never by a trader's own
    // cancel -- true of every member this enum could ever grow, known or not.
    expect(cancelReasonLabel("some_new_reason")).toMatch(/automatically/i);
  });
});
