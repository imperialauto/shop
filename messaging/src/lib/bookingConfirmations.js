// Website booking confirmation texts. The shop app decides which bookings get one (off unless the
// owner turns it on) and builds the wording; this only sends it. One send per booking, never
// retried, skipped if the customer ever texted STOP or the thread can't be read. No owner notice.

const { optedOut: stopped } = require("./optOut");
const { rememberAutomatic } = require("./automaticSends");

// Reads the whole Quo thread, not just its newest page.
async function optedOut(quo, phone) {
  return stopped({ quo, phone, automatic: true });
}

async function sendBookingConfirmation({ confirmation, quo, shopClient }) {
  let status = "skipped";
  try {
    if (confirmation?.phone && confirmation?.text && !(await optedOut(quo, confirmation.phone))) {
      status = "failed";  // Never retry an ambiguous provider result.
      rememberAutomatic(confirmation.phone, confirmation.text);
      const sent = await quo.sendMessage({ to: confirmation.phone, content: confirmation.text });
      if (!sent?.id) throw Error("Quo did not return a message ID");
      status = "sent";
      await shopClient.logCommunication({ phone: confirmation.phone, direction: "outbound", body: confirmation.text,
        externalId: sent?.id, createdAt: sent?.createdAt });
    }
  } catch (error) {
    console.error("Booking confirmation:", error.message);
  }
  await shopClient.dispatchOutbound({ key: confirmation.key, status });
  return status;
}

module.exports = { sendBookingConfirmation };
