import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CANCELLABLE,
  agentHealth,
  errorMessage,
  formatMoney,
  isValidTemplateName,
  orderStatus,
  timeAgo,
  webhookUrl,
} from "../src/lib.ts";

test("errorMessage reads FastAPI string and validation details", () => {
  assert.equal(errorMessage(409, { detail: "Order already cancelled" }), "Order already cancelled");
  assert.equal(
    errorMessage(422, {
      detail: [
        { loc: ["body", "reason"], msg: "String should have at least 3 characters" },
        { loc: ["query", "limit"], msg: "too big" },
      ],
    }),
    "reason: String should have at least 3 characters; query.limit: too big",
  );
  assert.equal(errorMessage(403, null), "You don't have permission to do that.");
  assert.match(errorMessage(502, "<html>"), /server had a problem/);
});

test("formatMoney uses Indian grouping and handles blanks", () => {
  assert.equal(formatMoney("1234567.5"), "₹12,34,567.50");
  assert.equal(formatMoney(null), "—");
  assert.equal(formatMoney("abc"), "abc");
});

test("timeAgo buckets", () => {
  const now = new Date("2026-12-23T12:00:00Z");
  assert.equal(timeAgo(null, now), "never");
  assert.equal(timeAgo("2026-12-23T11:59:30Z", now), "just now");
  assert.equal(timeAgo("2026-12-23T11:15:00Z", now), "45 min ago");
  assert.equal(timeAgo("2026-12-22T12:00:00Z", now), "24 h ago");
  assert.equal(timeAgo("2026-12-13T12:00:00Z", now), "10 days ago");
});

test("agentHealth: revoked, never connected, online, offline", () => {
  const now = new Date("2026-12-23T12:00:00Z");
  assert.equal(agentHealth({ is_revoked: true, last_heartbeat_at: null }, 15, now).label, "Revoked");
  assert.equal(agentHealth({ is_revoked: false, last_heartbeat_at: null }, 15, now).label, "Never connected");
  assert.equal(
    agentHealth({ is_revoked: false, last_heartbeat_at: "2026-12-23T11:50:00Z" }, 15, now).label,
    "Online",
  );
  assert.equal(
    agentHealth({ is_revoked: false, last_heartbeat_at: "2026-12-23T11:40:00Z" }, 15, now).tone,
    "danger",
  );
});

test("order statuses and cancellable set match the backend", () => {
  assert.equal(orderStatus("pending_approval").tone, "warning");
  assert.equal(orderStatus("weird_new_state").label, "weird new state");
  assert.deepEqual(
    [...CANCELLABLE].sort(),
    ["confirmed", "dispatched", "packed", "pending_approval", "synced_to_tally"],
  );
  assert.equal(CANCELLABLE.has("delivered"), false);
});

test("template names and webhook URL", () => {
  assert.equal(isValidTemplateName("order_update_v2"), true);
  assert.equal(isValidTemplateName("Order Update"), false);
  assert.equal(
    webhookUrl("https://admin.example.com/", "sharma-traders"),
    "https://admin.example.com/api/v1/webhooks/whatsapp/sharma-traders",
  );
});
