// First text to a NEW caller after a missed call on the shop line.
//
// Off unless MISSED_CALL_TEXT_ENABLED=true. It replaces Quo's own missed-call
// auto-replies, which text everyone: turn those off in Quo when this goes on,
// or new callers get two texts.
//
// A caller is skipped (no text; the missed call still reaches the owner as an
// alert with a drafted reply, as before) when any of these is true:
//   - they are a saved Quo contact with a real name (not our "New Lead" placeholder)
//   - their number is on a dashboard customer with any job, open or closed
//   - they texted or called the shop line, or the shop texted or called them, in the last 30 days
//   - they are on CONTACT_SYNC_SKIP, or the number is toll-free
//   - we already texted that number in the last 3 hours
// Any lookup that fails means no text: a repeat customer must never get this by mistake.

const { isMissed, isTollFree } = require("./callIntake");
const { rememberAutomatic } = require("./automaticSends");

const SHOP_TZ = "America/Phoenix";
// Day of week (0 = Sunday) -> [open hour, close hour], matching the shop line's
// business hours in Quo. Sunday is closed.
const SHOP_HOURS = { 1: [11, 19], 2: [11, 19], 3: [11, 19], 4: [11, 19], 5: [11, 19], 6: [12, 17] };
const RECENT_DAYS = 30;
const COOLDOWN_MS = 3 * 60 * 60 * 1000;
const PLACEHOLDER = /^new lead\b/i;

const OPEN_TEXT = "Hey, this is Jae at Imperial Auto Care. Sorry I missed you, I'm probably under a car. "
  + "Text me the year, make and model and what's going on, and I'll get back to you shortly. - Jae";
const CLOSED_TEXT = "Thanks for reaching Imperial Auto Care. We're closed right now. "
  + "Hours are Mon to Fri 11 AM to 7 PM and Sat noon to 5 PM. "
  + "Text me the year, make and model and what's going on, and I'll get back to you when we open. - Jae";

const DAYS = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };

function shopOpen(when) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: SHOP_TZ, weekday: "short", hour: "numeric", minute: "numeric", hourCycle: "h23",
  }).formatToParts(new Date(when)).map((p) => [p.type, p.value]));
  const hours = SHOP_HOURS[DAYS[parts.weekday]];
  if (!hours) return false;
  const minutes = Number(parts.hour) * 60 + Number(parts.minute);
  return minutes >= hours[0] * 60 && minutes < hours[1] * 60;
}

function textFor(when) {
  return shopOpen(when) ? OPEN_TEXT : CLOSED_TEXT;
}

function digits(phone) {
  return String(phone || "").replace(/\D/g, "").slice(-10);
}

function createMissedCallText({ quo, shopClient, contacts, phoneNumberId, ownNumber = process.env.QUO_DEFAULT_FROM_NUMBER, skip = new Set(), now = Date.now, log = console }) {
  const handled = new Set();
  const lastSent = new Map();

  // Returns null to send, or the reason this caller is skipped.
  async function skipReason(call, phone) {
    const key = digits(phone);
    if (skip.has(key)) return "skip list";
    if (isTollFree(phone)) return "toll-free";
    const sentAt = lastSent.get(key);
    if (sentAt && now() - sentAt < COOLDOWN_MS) return "texted in the last 3 hours";

    const name = contacts ? await contacts.nameFor(phone) : null;
    if (name && !PLACEHOLDER.test(name)) return "saved Quo contact";

    const context = await shopClient.getContextStrict(phone);
    if (context?.found) {
      if (typeof context.repairOrderCount !== "number") return "dashboard did not say whether they have a job";
      if (context.repairOrderCount > 0) return "has a job in the dashboard";
    }

    const since = new Date(new Date(call.createdAt).getTime() - RECENT_DAYS * 24 * 3600 * 1000).toISOString();
    const { data: messages = [] } = await quo.listMessages({ phoneNumberId, participants: [phone], createdAfter: since, maxResults: 1 });
    if (messages.length) return "texted with the shop in the last 30 days";
    const { data: calls = [] } = await quo.listCalls({ phoneNumberId, participants: [phone], createdAfter: since, maxResults: 10 });
    if (calls.some((c) => c.id !== call.id && new Date(c.createdAt) < new Date(call.createdAt))) return "called the shop in the last 30 days";
    return null;
  }

  async function handle(callId) {
    if (!callId || handled.has(callId)) return { sent: false, reason: "already handled" };
    handled.add(callId);
    if (handled.size > 2000) handled.delete(handled.values().next().value);
    let phone = null;
    try {
      const call = await quo.getCall(callId);
      if (!call || !isMissed(call)) {
        handled.delete(callId); // a later event for the same call may show it missed
        return { sent: false, reason: "not a missed call" };
      }
      if (phoneNumberId && call.phoneNumberId && call.phoneNumberId !== phoneNumberId) return { sent: false, reason: "other line" };
      phone = (call.participants || []).find((p) => digits(p) !== digits(ownNumber));
      if (!phone) return { sent: false, reason: "no caller number" };
      const reason = await skipReason(call, phone);
      if (reason) {
        log.log(`Missed-call text skipped for ...${digits(phone).slice(-4)}: ${reason}`);
        return { sent: false, reason };
      }
      const content = textFor(call.createdAt);
      rememberAutomatic(phone, content);
      const message = await quo.sendMessage({ to: phone, from: ownNumber, content });
      lastSent.set(digits(phone), now());
      await shopClient.logCommunication({
        phone, direction: "outbound", body: content, externalId: message?.id || `missed-call-text:${callId}`,
        createdAt: message?.createdAt || new Date(now()).toISOString(),
      });
      log.log(`Missed-call text sent to ...${digits(phone).slice(-4)}`);
      return { sent: true, content };
    } catch (err) {
      log.error(`Missed-call text not sent${phone ? ` to ...${digits(phone).slice(-4)}` : ""}: ${err.message}`);
      return { sent: false, reason: "lookup or send failed" };
    }
  }

  return { handle };
}

module.exports = { createMissedCallText, shopOpen, textFor, OPEN_TEXT, CLOSED_TEXT };
