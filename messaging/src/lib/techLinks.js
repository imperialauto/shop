// Job-link texts to the shop's techs. The office presses "Text job link" on a job; the shop app builds the
// wording (with the tech's private one-job link) and hands it over once. This only sends it, from the shop
// line. Never retried; skipped if the tech's number ever sent a carrier STOP or the thread can't be read.
// Runs only while OWNER_TEXTS_ENABLED is on, since every one of these is the office's own send.

const { optedOut } = require("./optOut");
const { rememberAutomatic } = require("./automaticSends");

async function sendTechLink({ link, quo, shopClient }) {
  let status = "skipped";
  try {
    if (link?.phone && link?.text && !(await optedOut({ quo, phone: link.phone }))) {
      status = "failed";  // Never retry an ambiguous provider result.
      rememberAutomatic(link.phone, link.text);
      const sent = await quo.sendMessage({ to: link.phone, content: link.text });
      if (!sent?.id) throw Error("Quo did not return a message ID");
      status = "sent";
      await shopClient.logCommunication({ phone: link.phone, direction: "outbound", body: link.text,
        externalId: sent?.id, createdAt: sent?.createdAt });
    }
  } catch (error) {
    console.error("Tech job link:", error.message);
  }
  await shopClient.dispatchOutbound({ key: link.key, status });
  return status;
}

module.exports = { sendTechLink };
