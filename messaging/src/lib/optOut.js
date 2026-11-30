// Has this customer told us to stop texting them? Read from Quo itself, not the dashboard's
// copy of the thread, so a STOP that never reached the dashboard still counts.
//
// Carrier stop words (STOP, UNSUBSCRIBE, ...) count for every text. A later START or UNSTOP
// from the customer turns texting back on, as it does at the carrier.
// Automatic texts (review, oil change, pickup, balance, deposit, Snap) also stop on softer
// words like "please stop texting" or "not interested".
// If the thread can't be read in full, the answer is yes: nothing is sent.

const { OPT_OUT } = require("./customerFollowups");

const CARRIER_STOP = /^\s*(?:stop|stop\s*all|stopall|unsubscribe|cancel|end|quit|opt[\s-]*out|revoke)\s*[.!]?\s*$/i;
const CARRIER_START = /^\s*(?:start|unstop|yes\s*start|opt[\s-]*in)\s*[.!]?\s*$/i;
const AUTOMATIC_KEY = /^(?:rev|oil|pickup|balance|deposit|snap):/;
const MAX_PAGES = 20;

function isAutomaticKey(key) {
  return AUTOMATIC_KEY.test(String(key || ""));
}

function textOf(message) {
  return String(message?.text || message?.body || "");
}

async function optedOut({ quo, phone, automatic = false }) {
  if (!phone || typeof quo?.listMessages !== "function") return true;
  const inbound = [];
  let pageToken;
  const seen = new Set();
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const result = await quo.listMessages({ participants: [phone], maxResults: 100, ...(pageToken ? { pageToken } : {}) });
    if (!Array.isArray(result?.data)) return true;
    for (const message of result.data) {
      if (/^in/i.test(message.direction || "")) inbound.push(message);
    }
    pageToken = result.nextPageToken;
    if (!pageToken) break;
    if (seen.has(pageToken)) return true;
    seen.add(pageToken);
    if (page === MAX_PAGES - 1) return true;  // too long to read in full: don't guess
  }
  inbound.sort((a, b) => (Date.parse(a.createdAt) || 0) - (Date.parse(b.createdAt) || 0));
  let stopped = false;
  for (const message of inbound) {
    const text = textOf(message);
    if (CARRIER_STOP.test(text) || (automatic && OPT_OUT.test(text))) stopped = true;
    else if (CARRIER_START.test(text)) stopped = false;
  }
  return stopped;
}

module.exports = { optedOut, isAutomaticKey, CARRIER_STOP, CARRIER_START };
