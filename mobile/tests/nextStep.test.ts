import assert from "node:assert/strict";
import { test } from "node:test";

import { nextFulfilmentStep, stepLabel, telUrl } from "../src/tasks/nextStep.ts";

test("orders move packed -> dispatched -> delivered", () => {
  assert.equal(nextFulfilmentStep("confirmed"), "packed");
  assert.equal(nextFulfilmentStep("synced_to_tally"), "packed");
  assert.equal(nextFulfilmentStep("packed"), "dispatched");
  assert.equal(nextFulfilmentStep("dispatched"), "delivered");
  assert.equal(stepLabel("delivered"), "Mark Delivered");
});

test("finished, blocked or unknown orders have no next step", () => {
  for (const status of ["delivered", "pending_approval", "rejected", "cancelled", null, ""]) {
    assert.equal(nextFulfilmentStep(status), null);
  }
});

test("customer phone becomes a dialable URL", () => {
  assert.equal(telUrl("919811100001"), "tel:+919811100001");
});
