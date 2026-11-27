// Turns missed calls and voicemails into queue items, and gives drafts the
// recent call context for that same phone number. Reads Quo only.

const CALL_CONTEXT_CHARS = 2500;

const NOT_LEADS = /google (business|listing)|business listing|business insurance|past due|delinquent|your (car'?s )?extended warranty|your (requested )?(print|order|prescription|package)\b.{0,60}ready for pickup/i;

function isMissed(call) {
  if (call.direction !== "incoming" || call.aiHandled) return false;
  if (["missed", "no-answer", "abandoned"].includes(call.status)) return true;
  return call.status === "completed" && !call.duration && !call.answeredAt;
}

function isTollFree(phone) {
  return /^\+?1?8(00|33|44|55|66|77|88)/.test(String(phone || ""));
}

function callBody(voicemail) {
  const text = voicemail?.transcript?.trim();
  if (text) return `Voicemail: ${text}`;
  return voicemail ? "Left a voicemail with no transcript." : "Missed call, no voicemail.";
}

function reachedAfter(call, calls, messages) {
  const missedAt = new Date(call.createdAt);
  const talked = calls.some((c) => c.id !== call.id && new Date(c.createdAt) > missedAt && lastConversationAt([c]));
  // A later text only counts if the customer has not written again since.
  const after = messages.filter((m) => new Date(m.createdAt) > missedAt)
    .sort((a, b) => new Date(b.createdAt) - new Date(a.createdAt));
  const texted = after.length > 0 && /^out/i.test(after[0].direction || "");
  return talked || texted;
}

async function missedCall({ quo, phone, phoneNumberId, since, messages = [], skip = new Set() }) {
  if (skip.has(String(phone).replace(/\D/g, "").slice(-10))) return null;
  const { data = [] } = await quo.listCalls({ phoneNumberId, participants: [phone], createdAfter: since, maxResults: 10 });
  const newest = data.filter(isMissed).sort((a, b) => new Date(b.createdAt) - new Date(a.createdAt))[0];
  if (!newest || reachedAfter(newest, data, messages)) return null;
  const voicemail = await quo.getVoicemail(newest.id).catch(() => null);
  if (!voicemail && isTollFree(phone)) return null;
  const body = callBody(voicemail);
  return NOT_LEADS.test(body) ? null : { id: newest.id, body, at: newest.createdAt };
}

// The newest moment a person at the shop spoke with this customer by phone.
function lastConversationAt(calls = []) {
  const talked = calls.filter((c) => !c.aiHandled && (c.duration > 0) && (c.direction === "outgoing" || c.answeredAt));
  const times = talked.map((c) => c.completedAt || c.answeredAt || c.createdAt).sort();
  return times[times.length - 1] || null;
}

function spokenLines(dialogue = [], customerPhone) {
  return dialogue
    .filter((line) => line.content)
    .map((line) => `${line.identifier === customerPhone ? "Customer" : "Shop"}: ${line.content}`)
    .join("\n");
}

async function callContext({ quo, phone, phoneNumberId }) {
  try {
    const { data = [] } = await quo.listCalls({ phoneNumberId, participants: [phone], maxResults: 3 });
    const calls = [...data].sort((a, b) => new Date(a.createdAt) - new Date(b.createdAt));
    const lines = [];
    for (const call of calls) {
      const voicemail = await quo.getVoicemail(call.id).catch(() => null);
      if (voicemail?.transcript) lines.push(`Voicemail at ${call.createdAt}: ${voicemail.transcript}`);
      const transcript = await quo.getTranscript(call.id).catch(() => null);
      const spoken = spokenLines(transcript?.dialogue, phone);
      // Keep the end of the call: that is where plans get settled.
      if (spoken) lines.push(`Phone call at ${call.createdAt}${call.aiHandled ? " (AI answered)" : ""}:\n${spoken.slice(-CALL_CONTEXT_CHARS)}`);
    }
    return lines.join("\n") || null;
  } catch (err) {
    console.error("Call context failed:", err.message);
    return null;
  }
}

module.exports = { spokenLines, lastConversationAt, missedCall, callContext, isMissed, isTollFree };
