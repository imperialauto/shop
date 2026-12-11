"""Every dashboard and website page must be in the phone and desktop walkthrough (tests/e2e/walkthrough.py).

Jae, Nov 30: "Anything that we add or anything that has already been added needs to be tested across mobile
and desktop. Nothing goes untested." A new page fails this test until it is added to the walkthrough's PAGES
or flows, or listed below with the reason it isn't a page a person looks at.
"""
import re
import unittest
from pathlib import Path

import fixture_environment  # noqa: F401

WALKTHROUGH = Path(__file__).parent / "e2e" / "walkthrough.py"

# Not pages a person reads: data feeds, files, sign-in hand-offs, machine endpoints and pages that need a
# one-time token. Each still has its own unit tests.
NOT_A_SCREEN = {
    "/calendar-feed/{name}", "/connect/authorize", "/dispatch/queue-rows", "/dispatch/{item_id}/draft", "/dispatch/{item_id}/state",
    "/live/control/data", "/live/overlay/{token}", "/live/overlay/{token}/data", "/login/verify", "/logout",
    "/mail/a/{attachment_id}", "/mail/connect", "/mail/m/{message_id}/html", "/mail/oauth/callback",
    "/mail/t/{thread_id}", "/owner-setup", "/robots.txt", "/sitemap.xml", "/settings/security-privacy/review/{key}",
    "/sign/invoice/{invoice_id}", "/site/status/view", "/uhaul/{req_id}", "/site/privacy", "/site/terms", "/site/rentals",
    "/site/financing/apply",  # a redirect to Snap Finance's own application, not a page of ours
    "/board/panel",  # the piece the shop TV swaps into /board every few seconds, not a page of its own
    "/app/pulse", "/app/push/key", "/sw.js",  # app version: live-update stream, phone-alert key, offline worker script
    "/ro/receipts/unmatched/{receipt_id}",  # the saved AutoZone PDF itself, opened in the browser's own viewer
    "/scans/{scan_id}/file",  # the saved scan report PDF itself, opened in the browser's own viewer
}
SKIP_PREFIXES = ("/internal", "/static", "/docs", "/redoc", "/openapi", "/.well-known", "/oauth", "/healthz", "/readyz", "/api/")


def screens(app) -> set[str]:
    found = set()

    def walk(routes, prefix=""):
        for route in routes:
            if type(route).__name__ == "_IncludedRouter":
                walk(route.original_router.routes, prefix + (getattr(route.include_context, "prefix", "") or ""))
            elif getattr(route, "methods", None) and "GET" in route.methods:
                found.add(prefix + route.path)
            elif hasattr(route, "routes") and hasattr(route, "path") and not hasattr(route, "methods"):
                pass  # mounted static files
    walk(app.routes)
    return {p for p in found if not p.startswith(SKIP_PREFIXES)}


def covered(path: str, source: str) -> bool:
    base = re.sub(r"\{[^}]+\}.*$", "", path).rstrip("/")
    if not base:
        return True
    return any(base + end in source for end in ('"', "/", "?", "'", "1", "6"))


class EveryPageIsWalkedThrough(unittest.TestCase):
    def test_every_page_is_checked_on_a_phone_and_a_computer(self):
        from app.main import app
        source = WALKTHROUGH.read_text()
        missing = sorted(p for p in screens(app) if p.rstrip("/") not in {s.rstrip("/") for s in NOT_A_SCREEN}
                         and not covered(p, source))
        self.assertEqual(missing, [], "Add these pages to tests/e2e/walkthrough.py PAGES (or a flow) so they're "
                                      "checked on a phone and a computer: " + ", ".join(missing))

    def test_the_walkthrough_uses_both_screen_sizes(self):
        source = WALKTHROUGH.read_text()
        self.assertIn('"phone"', source)
        self.assertIn('"desktop"', source)
        self.assertIn('"width": 390', source)


if __name__ == "__main__":
    unittest.main()
