// Texts this service sends on its own (follow-ups, booking confirmations, missed-call texts,
// review/oil/pickup texts, auto replies). Quo reports each one back as an outgoing message;
// that echo must not count as someone answering the customer, or the customer's open
// "needs you" item would close itself. Remembered before the send, so a fast echo still matches.

const TTL_MS = 30 * 60 * 1000;
const LIMIT = 2000;
const pending = new Map(); // "digits|text" -> [expiry, ...]

function keyFor(phone, text) {
  const digits = String(phone || "").replace(/\D/g, "");
  return `${digits.length === 10 ? `1${digits}` : digits}|${String(text || "").trim()}`;
}

function prune(now) {
  for (const [key, expiries] of pending) {
    const live = expiries.filter((at) => at > now);
    if (live.length) pending.set(key, live);
    else pending.delete(key);
  }
  while (pending.size > LIMIT) pending.delete(pending.keys().next().value);
}

function rememberAutomatic(phone, text, now = Date.now()) {
  const key = keyFor(phone, text);
  pending.set(key, [...(pending.get(key) || []), now + TTL_MS]);
  prune(now);
}

// True for every echo of a remembered send (Quo can report the same text more than once,
// for example as sent and then delivered) until it expires.
function wasAutomatic(phone, text, now = Date.now()) {
  prune(now);
  return Boolean(pending.get(keyFor(phone, text))?.length);
}

function clear() {
  pending.clear();
}

module.exports = { rememberAutomatic, wasAutomatic, clear };
