const { test, beforeEach } = require("node:test");
const assert = require("node:assert/strict");
const { optedOut, isAutomaticKey } = require("../src/lib/optOut");
const automatic = require("../src/lib/automaticSends");
const { handleIntakeResult, deliverOwnerMessages } = require("../src/lib/dispatchActions");

const PHONE = "+16025550100";
const OWNER = "+16025550199";

function thread(messages, pages = null) {
  return {
    listMessages: async ({ pageToken } = {}) => {
      if (pages) return pages[pageToken || "first"];
      return { data: messages };
    },
  };
}

beforeEach(() => {
  automatic.clear();
  delete process.env.OWNER_TEXTS_ENABLED;
  delete process.env.CUSTOMER_FOLLOWUP_WORKER_ENABLED;
  delete process.env.BOOKING_CONFIRMATIONS_ENABLED;
});

test("STOP in Quo counts, START turns texting back on, and a thread that can't be read counts as STOP", async () => {
  const stop = { id: "1", direction: "incoming", text: "STOP", createdAt: "2026-11-01T10:00:00Z" };
  const start = { id: "2", direction: "incoming", text: "start", createdAt: "2026-11-02T10:00:00Z" };
  const soft = { id: "3", direction: "incoming", text: "please stop texting me", createdAt: "2026-11-03T10:00:00Z" };
  const ours = { id: "4", direction: "outgoing", text: "STOP", createdAt: "2026-11-04T10:00:00Z" };
  assert.equal(await optedOut({ quo: thread([stop]), phone: PHONE }), true);
  assert.equal(await optedOut({ quo: thread([start, stop]), phone: PHONE }), false, "START after STOP, given out of order");
  assert.equal(await optedOut({ quo: thread([ours]), phone: PHONE }), false, "the shop's own words never count");
  assert.equal(await optedOut({ quo: thread([soft]), phone: PHONE }), false, "a soft ask doesn't stop an owner's reply");
  assert.equal(await optedOut({ quo: thread([soft]), phone: PHONE, automatic: true }), true, "but it stops an automatic text");
  assert.equal(await optedOut({ quo: { listMessages: async () => ({ error: "x" }) }, phone: PHONE }), true);
  assert.equal(await optedOut({ quo: {}, phone: PHONE }), true);
  // A STOP on an older page is still found.
  const pages = { first: { data: [{ id: "n", direction: "incoming", text: "thanks", createdAt: "2026-11-05T10:00:00Z" }], nextPageToken: "p2" },
                  p2: { data: [stop] } };
  assert.equal(await optedOut({ quo: thread(null, pages), phone: PHONE }), true);
  const loop = { first: { data: [], nextPageToken: "p2" }, p2: { data: [], nextPageToken: "p2" } };
  assert.equal(await optedOut({ quo: thread(null, loop), phone: PHONE }), true, "a looping thread is not guessed at");
});

test("review, oil, pickup and money texts are the automatic ones", () => {
  for (const key of ["rev:1:2:m", "oil:1:2:m", "pickup:1:2:m", "balance:1:2:m", "deposit:1:2:m", "snap:2:m"]) {
    assert.equal(isAutomaticKey(key), true, key);
  }
  for (const key of ["reply:1:m", "dashboard:1:m", "approval:1:m", "compose:x", "", null]) {
    assert.equal(isAutomaticKey(key), false, String(key));
  }
});

function replyFixture(messages) {
  const sends = [];
  const outcomes = [];
  const quo = {
    listMessages: async ({ participants }) => ({ data: participants[0] === OWNER ? [] : messages }),
    listCalls: async () => ({ data: [] }),
    sendMessage: async (m) => { sends.push(m); return { id: `AC${sends.length}`, createdAt: "2026-11-06T10:00:00Z" }; },
  };
  const shopClient = {
    dispatchOutbound: async (o) => { outcomes.push(o); return { recorded: true }; },
    dispatchTick: async () => ({ ownerPhone: OWNER, messages: [], customerReplies: [] }),
    logCommunication: async () => ({}),
  };
  return { quo, shopClient, sends, outcomes };
}

test("an approved review text is not sent to a customer who texted STOP in Quo", async () => {
  process.env.OWNER_TEXTS_ENABLED = "true";
  const messages = [
    { id: "s", direction: "incoming", text: "Stop", createdAt: "2026-11-01T10:00:00Z" },
    { id: "m1", direction: "outgoing", text: "Your car is ready", createdAt: "2026-11-02T10:00:00Z" },
  ];
  const f = replyFixture(messages);
  f.shopClient.dispatchTick = async () => ({ ownerPhone: OWNER, messages: [],
    customerReplies: [{ key: "rev:4:9:m1", itemId: 9, phone: PHONE, text: "Mind leaving a review?", messageId: "m1" }] });
  await deliverOwnerMessages(f);
  assert.deepEqual(f.sends, [{ to: OWNER, content: "#9 NOT sent: this customer asked not to be texted (STOP)." }]);
  assert.deepEqual(f.outcomes, [{ key: "rev:4:9:m1", status: "skipped" }]);
});

test("an automatic text is remembered so its echo doesn't close the customer's open item; an owner's answer isn't", async () => {
  process.env.OWNER_TEXTS_ENABLED = "true";
  const messages = [{ id: "m1", direction: "incoming", text: "Is it done?", createdAt: "2026-11-02T10:00:00Z" }];
  const f = replyFixture(messages);
  f.shopClient.dispatchTick = async () => ({ ownerPhone: OWNER, messages: [], customerReplies: [
    { key: "pickup:4:9:m1", itemId: 9, phone: PHONE, text: "Your truck is ready for pickup.", messageId: "m1" }] });
  await deliverOwnerMessages(f);
  assert.equal(f.outcomes[0].status, "sent");
  assert.equal(automatic.wasAutomatic("(602) 555-0100", "Your truck is ready for pickup. "), true);
  assert.equal(automatic.wasAutomatic(PHONE, "Your truck is ready for pickup."), true, "every echo matches");
  const g = replyFixture(messages);
  const reply = { key: "reply:9:m1", itemId: 9, phone: PHONE, text: "Yes, come get it.", messageId: "m1", conversationId: "CN" };
  await handleIntakeResult({ result: { customerReply: reply }, messageId: "o1", phone: OWNER, ...g });
  assert.equal(g.outcomes[0].status, "sent");
  assert.equal(automatic.wasAutomatic(PHONE, "Yes, come get it."), false);
});

test("a remembered send expires", () => {
  automatic.rememberAutomatic(PHONE, "Hello", 1000);
  assert.equal(automatic.wasAutomatic(PHONE, "Hello", 1000 + 29 * 60 * 1000), true);
  assert.equal(automatic.wasAutomatic(PHONE, "Hello", 1000 + 31 * 60 * 1000), false);
  assert.equal(automatic.wasAutomatic("+16025550111", "Hello", 1000), false);
});
