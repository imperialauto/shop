"""Call buttons that ring out from the shop line through Quo, so customers see the shop number, not Jae's cell.

Quo can't place a call for a person through its public API: its API sends texts and reads calls, and
its "agent" calls are the AI caller, not Jae. What Quo does support is a link that opens its phone app
with the dialer filled in, on a chosen Quo number:

    openphone://dial?number=%2B16235550100&from=%2B14809144144&action=call

Quo documents that link for its iPhone and Android apps only. So each Call button keeps a plain phone link
(which the Quo Mac app can answer when it is set as the Mac's calling app) and carries the Quo link in
data-quo-call; static/reply-desk.js swaps it in on a phone. With the quo_calling setting "off", the
buttons are plain phone links again.
"""
from urllib.parse import quote

from markupsafe import Markup, escape

from app import business_settings

SHOP_LINE = "+14809144144"  # the shop's Quo number, (480) 914-4144


def enabled() -> bool:
    return (business_settings.raw("quo_calling") or "on").strip().lower() not in ("off", "false", "0")


def e164(phone) -> str | None:
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return "+1" + digits if len(digits) == 10 else None


def quo_link(phone, line: str = SHOP_LINE) -> str | None:
    number = e164(phone)
    if number is None:
        return None
    return f"openphone://dial?number={quote(number, safe='')}&from={quote(line, safe='')}&action=call"


def call_attrs(phone) -> Markup:
    """href and data attributes for a Call link: <a class="btn-secondary" {{ call_attrs(phone) }}>Call</a>."""
    number = e164(phone)
    tel = number or "".join(c for c in str(phone or "") if c.isdigit() or c == "+")
    attrs = f'href="tel:{escape(tel)}"'
    if number and enabled():
        attrs += f' data-quo-call="{escape(quo_link(number))}" title="Calls from the shop line in Quo"'
    return Markup(attrs)
