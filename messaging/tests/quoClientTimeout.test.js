const { test } = require("node:test");
const assert = require("node:assert/strict");

// Synthetic: fetch is replaced, nothing reaches Quo.
test("every Quo call carries a time limit", async () => {
  process.env.QUO_API_KEY = "test-only-key";
  process.env.QUO_DEFAULT_FROM_NUMBER = "+16025550100";
  const seen = [];
  const realFetch = global.fetch;
  global.fetch = async (url, options) => {
    seen.push({ url, options });
    return { ok: true, json: async () => ({ data: { id: "MSG1" } }) };
  };
  try {
    const quo = require("../src/lib/quoClient");
    await quo.sendMessage({ to: "+16025550101", content: "Test only" });
    await quo.listPhoneNumbers();
  } finally {
    global.fetch = realFetch;
  }
  assert.equal(seen.length, 2);
  for (const call of seen) {
    assert.ok(call.options.signal instanceof AbortSignal, `no time limit on ${call.url}`);
    assert.equal(call.options.signal.aborted, false);
  }
});

test("a Quo call that hangs is given up on after 15 seconds", async () => {
  process.env.QUO_API_KEY = "test-only-key";
  const realFetch = global.fetch;
  const realTimeout = AbortSignal.timeout;
  const asked = [];
  const controller = new AbortController();
  AbortSignal.timeout = (ms) => { asked.push(ms); return controller.signal; }; // fire it by hand below
  global.fetch = (url, options) => new Promise((_, reject) => {
    options.signal.addEventListener("abort", () => reject(options.signal.reason));
  });
  try {
    const quo = require("../src/lib/quoClient");
    const pending = quo.listPhoneNumbers();
    controller.abort(new DOMException("The operation timed out.", "TimeoutError"));
    await assert.rejects(pending, (err) => err.name === "TimeoutError");
  } finally {
    global.fetch = realFetch;
    AbortSignal.timeout = realTimeout;
  }
  assert.deepEqual(asked, [15000]);
});
