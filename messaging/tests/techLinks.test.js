const test = require("node:test");
const assert = require("node:assert/strict");
const { sendTechLink } = require("../src/lib/techLinks");

test("a tech's job link is sent once, never after a carrier STOP, and never retried", async () => {
  const link = { key: "techlink:4", phone: "+16025550142", text: "Fixture job link" };
  for (const scenario of ["new number", "earlier thread", "carrier stop", "unreadable thread", "ambiguous send", "plain no"]) {
    const sends = [];
    const reports = [];
    const logged = [];
    const quo = {
      listMessages: async () => {
        if (scenario === "unreadable thread") return { error: "fixture" };
        if (scenario === "new number") return { data: [] };
        return { data: [
          { id: "a", direction: "outgoing", text: "Fixture earlier link" },
          ...(scenario === "carrier stop" ? [{ id: "b", direction: "incoming", text: "STOP" }] : []),
          ...(scenario === "plain no" ? [{ id: "c", direction: "incoming", text: "no, the battery is fine" }] : []),
        ] };
      },
      sendMessage: async (message) => {
        sends.push(message);
        if (scenario === "ambiguous send") throw Error("fixture timeout");
        return { id: "sent", createdAt: "2026-12-05T18:00:00Z" };
      },
    };
    const shopClient = {
      logCommunication: async (row) => logged.push(row),
      dispatchOutbound: async (report) => reports.push(report),
    };
    await sendTechLink({ link, quo, shopClient });
    const sent = ["new number", "earlier thread", "plain no"].includes(scenario);
    assert.equal(sends.length, sent || scenario === "ambiguous send" ? 1 : 0, scenario);
    if (sends.length) assert.deepEqual(sends[0], { to: link.phone, content: link.text }, scenario);
    assert.equal(logged.length, sent ? 1 : 0, scenario);
    assert.deepEqual(reports, [{ key: "techlink:4", status: sent ? "sent"
      : scenario === "ambiguous send" ? "failed" : "skipped" }], scenario);
  }
});

test("the dispatch loop sends tech links only while the office's texts are on", async () => {
  const { deliverOwnerMessages } = require("../src/lib/dispatchActions");
  const saved = { ...process.env };
  try {
    for (const on of [true, false]) {
      process.env.OWNER_TEXTS_ENABLED = on ? "true" : "false";
      process.env.CUSTOMER_FOLLOWUP_WORKER_ENABLED = "false";
      process.env.BOOKING_CONFIRMATIONS_ENABLED = "true";
      const sends = [];
      const reports = [];
      const quo = {
        listMessages: async () => ({ data: [] }),
        sendMessage: async (message) => { sends.push(message); return { id: "sent" }; },
      };
      const shopClient = {
        dispatchTick: async () => ({ ownerPhone: "+16025550100",
          techLinks: [{ key: "techlink:9", phone: "+16025550142", text: "Fixture link" }] }),
        logCommunication: async () => {},
        dispatchOutbound: async (report) => reports.push(report),
      };
      await deliverOwnerMessages({ quo, shopClient });
      assert.deepEqual(sends, on ? [{ to: "+16025550142", content: "Fixture link" }] : [], String(on));
      assert.deepEqual(reports, [{ key: "techlink:9", status: on ? "sent" : "skipped" }], String(on));
    }
  } finally {
    process.env = saved;
  }
});
