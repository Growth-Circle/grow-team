import assert from "node:assert/strict";
import { timingSafeEqual } from "node:crypto";
import test from "node:test";
import { createHandler } from "./handler.mjs";

class EmailMessage {
  constructor(from, to, raw) {
    Object.assign(this, { from, to, raw });
  }
}

const payload = {
  from: "noreply@growc.id",
  to: "owner@example.com",
  raw: "From: Grow Team <noreply@growc.id>\r\nTo: owner@example.com\r\nSubject: Verify\r\n\r\nA verification link.",
};
const handler = createHandler(EmailMessage, timingSafeEqual);
const withHeaders = (headers) => ({ ...payload, raw: `${headers}\r\nSubject: Verify\r\n\r\nBody` });
const request = (body = payload, token = "test-token") => new Request("https://mail.example/send", {
  method: "POST",
  headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
  body: JSON.stringify(body),
});
const environment = (send) => ({ RELAY_TOKEN: "test-token", EMAIL: { send } });

test("rejects missing or incorrect credentials before email delivery", async () => {
  for (const token of ["", "wrong"]) {
    const response = await handler(request(payload, token), environment(() => assert.fail("Email sent")));
    assert.equal(response.status, 401);
  }
  const response = await handler(request(), { EMAIL: { send: () => assert.fail("Email sent") } });
  assert.equal(response.status, 503);
});

test("preserves MIME content and the envelope recipient", async () => {
  let delivered;
  const response = await handler(request(), environment(async (message) => { delivered = message; }));
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { success: true });
  assert.deepEqual({ ...delivered }, payload);
});

test("rejects unauthorized senders, invalid recipients, and empty MIME", async () => {
  for (const body of [
    { ...payload, from: "attacker@example.com" },
    { ...payload, to: "victim@example.com\r\nBcc: other@example.com" },
    { ...payload, raw: "" },
  ]) {
    const response = await handler(request(body), environment(() => assert.fail("Email sent")));
    assert.equal(response.status, 400);
  }
});

test("rejects an oversized MIME message", async () => {
  const response = await handler(request({ ...payload, raw: "x".repeat(5 * 1024 * 1024 + 1) }), environment(() => assert.fail("Email sent")));
  assert.equal(response.status, 413);
});

test("reports provider failure without exposing message content", async () => {
  const response = await handler(request(), environment(async () => { throw new Error("private message body"); }));
  assert.equal(response.status, 502);
  assert.deepEqual(await response.json(), { success: false, error: "E_DELIVERY_FAILED" });
});

test("returns the provider error code so the caller can log the cause", async () => {
  const response = await handler(request(), environment(async () => {
    throw Object.assign(new Error("private message body"), { code: "E_DAILY_LIMIT_EXCEEDED" });
  }));
  assert.equal(response.status, 502);
  assert.deepEqual(await response.json(), { success: false, error: "E_DAILY_LIMIT_EXCEEDED" });
});

test("compares the token with the injected constant-time primitive", async () => {
  const compared = [];
  const spy = createHandler(EmailMessage, (a, b) => { compared.push([a.byteLength, b.byteLength]); return timingSafeEqual(a, b); });
  const response = await spy(request(payload, "wrong-length-token"), environment(() => assert.fail("Email sent")));
  assert.equal(response.status, 401);
  assert.equal(compared.length > 0, true);
  assert.deepEqual(compared.at(-1)[0], compared.at(-1)[1]);
});

test("accepts the From header shapes Zulip produces", async () => {
  for (const from of [
    "From: Grow Team <noreply@growc.id>",
    "From: =?utf-8?q?Grow_Team?= <NoReply@GrowC.id>",
    "From: noreply@growc.id",
    'From: "Grow, Team" <noreply@growc.id>',
    "From: Grow Team\r\n <noreply@growc.id>",
  ]) {
    const response = await handler(request(withHeaders(`${from}\r\nTo: owner@example.com`)), environment(async () => undefined));
    assert.equal(response.status, 200, from);
  }
});

test("rejects a MIME From header that differs from the allowed sender", async () => {
  for (const from of [
    "From: Grow Team <attacker@example.com>",
    'From: "Grow Team <noreply@growc.id>" <attacker@example.com>',
    "From: Grow Team <noreply@growc.id>, attacker@example.com",
    "From: Grow Team <noreply@growc.id>\r\nFrom: attacker@example.com",
    "From: noreply@growc.id.evil.example",
    "X-From: noreply@growc.id",
  ]) {
    const response = await handler(request(withHeaders(`${from}\r\nTo: owner@example.com`)), environment(() => assert.fail(`Email sent: ${from}`)));
    assert.equal(response.status, 400, from);
  }
});

test("rejects more recipients than the configured limit", async () => {
  const many = (count) => withHeaders(`From: noreply@growc.id\r\nTo: ${Array.from({ length: count }, (_, i) => `user${i}@example.com`).join(", ")}`);
  const accepted = await handler(request(many(10)), environment(async () => undefined));
  assert.equal(accepted.status, 200);
  const rejected = await handler(request(many(11)), environment(() => assert.fail("Email sent")));
  assert.equal(rejected.status, 400);
  const lowered = await handler(request(many(3)), { ...environment(() => assert.fail("Email sent")), MAX_RECIPIENTS: "2" });
  assert.equal(lowered.status, 400);
  const cc = withHeaders("From: noreply@growc.id\r\nTo: a@example.com\r\nCc: b@example.com\r\nBcc: c@example.com");
  const limited = await handler(request(cc), { ...environment(() => assert.fail("Email sent")), MAX_RECIPIENTS: "2" });
  assert.equal(limited.status, 400);
});
