import assert from "node:assert/strict";
import { test } from "node:test";

import {
  filterCustomers,
  formatRupees,
  matchesQuery,
  repLabel,
  type CustomerRow,
} from "../src/customers/customerList.ts";

const rows: CustomerRow[] = [
  { id: "1", name: "Sharma Traders", tally_ledger_name: "Sharma Traders (Jaipur)",
    whatsapp_phone: "+91 98290 12345", assigned_sales_rep_id: "rep-a" },
  { id: "2", name: "Gupta Stores", tally_ledger_name: null,
    whatsapp_phone: "919876500000", assigned_sales_rep_id: null },
  { id: "3", name: "Moved Ledger", tally_ledger_name: "Old", whatsapp_phone: null,
    assigned_sales_rep_id: "rep-b" },
];

test("search matches name, ledger name and phone digits", () => {
  assert.ok(matchesQuery(rows[0], "sharma"));
  assert.ok(matchesQuery(rows[0], "jaipur"));
  assert.ok(matchesQuery(rows[0], "98290 123"));
  assert.ok(matchesQuery(rows[1], "+91-98765"));
  assert.ok(!matchesQuery(rows[1], "98"), "too few digits to search by phone");
  assert.ok(!matchesQuery(rows[2], "123"), "no phone");
  assert.ok(matchesQuery(rows[2], "  "));
});

test("filters: mine, unassigned, all", () => {
  assert.deepEqual(filterCustomers(rows, "", "mine", "rep-a").map((c) => c.id), ["1"]);
  assert.deepEqual(filterCustomers(rows, "", "mine", null), []);
  assert.deepEqual(filterCustomers(rows, "", "unassigned", null).map((c) => c.id), ["2"]);
  assert.deepEqual(filterCustomers(rows, "gupta", "all", null).map((c) => c.id), ["2"]);
});

test("rep labels", () => {
  const reps = [{ id: "rep-a", full_name: "Asha" }];
  assert.equal(repLabel(null, reps, "me"), "Not assigned");
  assert.equal(repLabel("rep-a", reps, "me"), "Asha");
  assert.equal(repLabel("me", reps, "me"), "You");
  assert.equal(repLabel("rep-z", [], "me"), "Another rep");
});

test("amounts use Indian digit grouping", () => {
  assert.equal(formatRupees("125000.50"), "Rs.1,25,000.50");
  assert.equal(formatRupees("12345678"), "Rs.1,23,45,678");
  assert.equal(formatRupees("999"), "Rs.999");
  assert.equal(formatRupees("-4500.00"), "-Rs.4,500");
  assert.equal(formatRupees("abc"), "Rs.abc");
});
