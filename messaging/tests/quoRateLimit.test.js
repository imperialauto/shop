const { test, beforeEach, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const quo = require("../src/lib/quoClient");

const realFetch = global.fetch;
let calls;
let waits;

function respond(status, body, headers = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => headers[name.toLowerCase()] ?? null },
    json: async () => body,
  };
}

beforeEach(() => {
  process.env.QUO_API_KEY = "test-key";
  process.env.QUO_DEFAULT_FROM_NUMBER = "+14809144144";
  calls = [];
  waits = [];
  quo._setSleepForTests(async (ms) => { waits.push(ms); });
});

afterEach(() => { global.fetch = realFetch; });

function script(...responses) {
  global.fetch = async (url, options) => {
    calls.push({ url, method: options.method || "GET" });
    return responses.shift();
  };
}

test("a send Quo turns away as too busy is tried again and goes out once", async () => {
  script(
    respond(429, { message: "Rate limit exceeded. Please retry after the specified time." }, { "retry-after": "2" }),
    respond(202, { data: { id: "AC1", createdAt: "2026-12-06T04:20:43Z" } }),
  );
  const sent = await quo.sendMessage({ to: "+14805550100", content: "Hi" });
  assert.equal(sent.id, "AC1");
  assert.equal(calls.length, 2);
  assert.deepEqual(waits, [2000]);
});

test("with no Retry-After it waits a little longer each time", async () => {
  script(respond(429, {}), respond(429, {}), respond(200, { data: [] }));
  await quo.listMessages({ phoneNumberId: "PN1", participants: ["+14805550100"] });
  assert.deepEqual(waits, [1000, 2000]);
});

test("it gives up after a few tries and says Quo was too busy", async () => {
  script(respond(429, { message: "Rate limit exceeded." }), respond(429, {}), respond(429, {}),
    respond(429, { message: "Rate limit exceeded." }));
  await assert.rejects(quo.sendMessage({ to: "+14805550100", content: "Hi" }),
    (err) => err.status === 429 && err.rateLimited === true);
  assert.equal(calls.length, 4);
});

test("a long Retry-After is capped so a send never hangs", async () => {
  script(respond(429, {}, { "retry-after": "600" }), respond(200, { data: [] }));
  await quo.listMessages({ phoneNumberId: "PN1", participants: ["+14805550100"] });
  assert.deepEqual(waits, [30000]);
});

test("other errors are not retried, so an unclear send can't go out twice", async () => {
  script(respond(500, { message: "boom" }));
  await assert.rejects(quo.sendMessage({ to: "+14805550100", content: "Hi" }), (err) => err.status === 500);
  assert.equal(calls.length, 1);
  assert.deepEqual(waits, []);
});
