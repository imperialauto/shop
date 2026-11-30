const { test } = require("node:test");
const assert = require("node:assert/strict");
const { createMissedCallText, shopOpen, OPEN_TEXT, CLOSED_TEXT } = require("../src/lib/missedCallText");
const { createCallEvents } = require("../src/lib/callEvents");

const SHOP = "+14805550144";
const CALLER = "+16025550111";
// Wednesday Nov 25, 2026, 4:30 PM in Phoenix (UTC-7, no daylight saving).
const OPEN_AT = "2026-11-25T23:30:00.000Z";
// Monday Nov 23, 2026, 7:32 PM in Phoenix.
const CLOSED_AT = "2026-11-24T02:32:00.000Z";

function fixture({ call = {}, name = null, context = { found: false }, messages = [], calls = [], contextError = false, sendError = false } = {}) {
  const log = { sent: [], logged: [], lines: [] };
  const missed = { id: "AC1", direction: "incoming", status: "no-answer", duration: 0, participants: [CALLER, SHOP], phoneNumberId: "PN1", createdAt: OPEN_AT, ...call };
  const quo = {
    getCall: async (id) => (id === missed.id ? missed : null),
    listMessages: async () => ({ data: messages }),
    listCalls: async () => ({ data: [missed, ...calls] }),
    sendMessage: async (m) => {
      if (sendError) throw new Error("Quo down");
      log.sent.push(m);
      return { id: `MSG${log.sent.length}`, createdAt: missed.createdAt };
    },
  };
  const shopClient = {
    getContextStrict: async () => {
      if (contextError) throw new Error("dashboard down");
      return context;
    },
    logCommunication: async (c) => { log.logged.push(c); return { logged: true }; },
  };
  const contacts = { nameFor: async () => name };
  const quiet = { log: (line) => log.lines.push(line), error: (line) => log.lines.push(line) };
  let clock = Date.parse(missed.createdAt);
  const text = createMissedCallText({ quo, shopClient, contacts, phoneNumberId: "PN1", ownNumber: SHOP, now: () => clock, log: quiet });
  return { text, log, missed, advance: (ms) => { clock += ms; } };
}

test("a brand-new caller during shop hours gets the shop-hours text", async () => {
  const { text, log } = fixture();
  const result = await text.handle("AC1");
  assert.equal(result.sent, true);
  assert.equal(log.sent.length, 1);
  assert.deepEqual(log.sent[0], { to: CALLER, from: SHOP, content: OPEN_TEXT });
  assert.equal(log.logged[0].direction, "outbound");
  assert.equal(log.logged[0].body, OPEN_TEXT);
});

test("a brand-new caller after hours gets the after-hours text", async () => {
  const { text, log } = fixture({ call: { createdAt: CLOSED_AT } });
  await text.handle("AC1");
  assert.equal(log.sent[0].content, CLOSED_TEXT);
});

test("a saved Quo contact gets no text", async () => {
  const { text, log } = fixture({ name: "Richard Flores" });
  const result = await text.handle("AC1");
  assert.equal(result.sent, false);
  assert.equal(result.reason, "saved Quo contact");
  assert.equal(log.sent.length, 0);
});

test("our own New Lead placeholder does not count as a saved contact", async () => {
  const { text, log } = fixture({ name: "New Lead" });
  await text.handle("AC1");
  assert.equal(log.sent.length, 1);
});

test("a dashboard customer with any job, even closed, gets no text", async () => {
  const { text, log } = fixture({ context: { found: true, repairOrderCount: 1, openRepairOrder: null } });
  const result = await text.handle("AC1");
  assert.equal(result.reason, "has a job in the dashboard");
  assert.equal(log.sent.length, 0);
});

test("a dashboard customer record with no job still counts as new", async () => {
  const { text, log } = fixture({ context: { found: true, repairOrderCount: 0 } });
  await text.handle("AC1");
  assert.equal(log.sent.length, 1);
});

test("an older dashboard that doesn't report jobs means no text", async () => {
  const { text, log } = fixture({ context: { found: true } });
  await text.handle("AC1");
  assert.equal(log.sent.length, 0);
});

test("someone who texted with the shop in the last 30 days gets no text", async () => {
  const { text, log } = fixture({ messages: [{ id: "M1", direction: "incoming", createdAt: "2026-11-10T18:00:00.000Z" }] });
  const result = await text.handle("AC1");
  assert.equal(result.reason, "texted with the shop in the last 30 days");
  assert.equal(log.sent.length, 0);
});

test("someone who called the shop in the last 30 days gets no text", async () => {
  const { text, log } = fixture({ calls: [{ id: "AC0", direction: "incoming", createdAt: "2026-11-20T18:00:00.000Z" }] });
  const result = await text.handle("AC1");
  assert.equal(result.reason, "called the shop in the last 30 days");
  assert.equal(log.sent.length, 0);
});

test("a call that was answered gets no text", async () => {
  const { text, log } = fixture({ call: { status: "completed", duration: 95, answeredAt: OPEN_AT } });
  await text.handle("AC1");
  assert.equal(log.sent.length, 0);
});

test("a call the AI receptionist answered gets no text", async () => {
  const { text, log } = fixture({ call: { aiHandled: true } });
  await text.handle("AC1");
  assert.equal(log.sent.length, 0);
});

test("toll-free numbers get no text", async () => {
  const { text, log } = fixture({ call: { participants: ["+18005550199", SHOP] } });
  await text.handle("AC1");
  assert.equal(log.sent.length, 0);
});

test("if the dashboard can't be reached, nobody gets a text", async () => {
  const { text, log } = fixture({ contextError: true });
  const result = await text.handle("AC1");
  assert.equal(result.sent, false);
  assert.equal(log.sent.length, 0);
});

test("the same call reported twice sends one text", async () => {
  const { text, log } = fixture();
  await Promise.all([text.handle("AC1"), text.handle("AC1")]);
  assert.equal(log.sent.length, 1);
});

test("a send failure is caught and reported, not thrown", async () => {
  const { text, log } = fixture({ sendError: true });
  const result = await text.handle("AC1");
  assert.equal(result.sent, false);
  assert.match(log.lines.join("\n"), /not sent/);
});

test("shop hours follow Phoenix time", () => {
  assert.equal(shopOpen("2026-11-25T18:00:00.000Z"), true); // Wed 11:00 AM
  assert.equal(shopOpen("2026-11-25T17:59:00.000Z"), false); // Wed 10:59 AM
  assert.equal(shopOpen("2026-11-26T02:00:00.000Z"), false); // Wed 7:00 PM
  assert.equal(shopOpen("2026-11-28T19:00:00.000Z"), true); // Sat noon
  assert.equal(shopOpen("2026-11-29T00:00:00.000Z"), false); // Sat 5:00 PM
  assert.equal(shopOpen("2026-11-29T19:00:00.000Z"), false); // Sunday
});

test("call events hand missed calls to the text, and leave it out when off", async () => {
  const handled = [];
  const missedText = { handle: async (id) => { handled.push(id); } };
  const base = { quo: { getCall: async () => null }, shopClient: {}, runPass: async () => {}, deliver: async () => {}, schedule: () => {} };
  const on = createCallEvents({ ...base, missedText });
  await on.handle({ id: "EV9", type: "call.missed", data: { object: { id: "AC9" } } });
  const off = createCallEvents(base);
  await off.handle({ id: "EV10", type: "call.missed", data: { object: { id: "AC10" } } });
  assert.deepEqual(handled, ["AC9"]);
});
