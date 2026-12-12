"""Security batch (review items 16-18). Made-up data only."""
import logging
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient

from app import agent_connector, agent_keys, log_redact
from app.agent_keys import AgentKey
from app.models import Customer, LineItem, RepairOrder, Vehicle
from app.routes import public_site as public_routes
from test_agent_api import _Setup

DRAFTS = ["customers:read", "estimates:read", "estimates:write"]


class DraftsKeyCannotTouchMoney(_Setup):
    def make_job(self, status="approval_received", approval="approved"):
        with self.Session() as db:
            c = Customer(first_name="Sam", last_name="Example", phone="6025550111")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2005, make="Dodge", model="Ram 3500")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status=status, public_token=secrets.token_hex(20))
            db.add(ro)
            db.flush()
            li = LineItem(repair_order_id=ro.id, description="Transmission service", unit_price=180, approval=approval)
            db.add(li)
            db.commit()
            return ro.id, li.id

    def test_drafts_key_cannot_record_deposits_approve_lines_or_close_jobs(self):
        ro_id, line_id = self.make_job()
        _, headers = self.issue(scopes=DRAFTS)
        base = f"/internal/agent/v1/jobs/{ro_id}"
        refused = [
            self.client.post(base + "/deposits", headers=headers, json={"amount": 50, "method": "zelle"}),
            self.client.post(base + "/lines/approval", headers=headers,
                             json={"line_ids": [line_id], "decision": "approved", "source": "phone"}),
            self.client.post(base + "/close-out", headers=headers, json={"approved_line_ids": [line_id]}),
            self.client.post(base + "/status", headers=headers, json={"status": "complete"}),
        ]
        self.assertEqual([r.status_code for r in refused], [403, 403, 403, 403], [r.text for r in refused])
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, ro_id).status, "approval_received")
        # Ordinary draft work still goes through.
        moved = self.client.post(base + "/status", headers=headers, json={"status": "in_progress"})
        self.assertEqual(moved.status_code, 200, moved.text)

    def test_the_new_permissions_open_those_steps(self):
        ro_id, line_id = self.make_job()
        _, headers = self.issue(scopes=DRAFTS + ["jobs:close", "payments:write"])
        base = f"/internal/agent/v1/jobs/{ro_id}"
        self.assertNotEqual(self.client.post(base + "/deposits", headers=headers,
                                             json={"amount": 50, "method": "zelle"}).status_code, 403)
        self.assertEqual(self.client.post(base + "/status", headers=headers, json={"status": "complete"}).status_code, 200)

    def test_connector_hides_money_tools_from_a_drafts_key(self):
        with self.Session() as db:
            key, _ = agent_keys.issue(db, 1, "Claude", DRAFTS, 90)
            names = {t["name"] for t in agent_connector._tool_list(key)}
            result = agent_connector._call_tool(db, key, {"name": "record_deposit",
                                                          "arguments": {"job_id": 1, "amount": 5, "method": "cash"}})
        self.assertFalse({"record_deposit", "close_out_job", "set_line_approval"} & names)
        self.assertIn("add_estimate_lines", names)
        self.assertTrue(result["isError"])
        self.assertEqual(agent_connector.TOOLS["record_deposit"][0], "payments:write")
        self.assertEqual(agent_connector.TOOLS["close_out_job"][0], "jobs:close")
        self.assertEqual(agent_connector.TOOLS["set_line_approval"][0], "jobs:close")

    def test_money_permissions_are_never_pre_ticked(self):
        self.assertEqual(agent_keys.OFF_BY_DEFAULT, {"jobs:close", "payments:write", "settings:prices"})
        self.assertFalse(set(agent_keys.default_checked()) & agent_keys.OFF_BY_DEFAULT)
        self.assertFalse(set(agent_keys.default_checked(list(agent_keys.SCOPES))) & agent_keys.OFF_BY_DEFAULT)
        self.assertNotIn("drafts only", agent_keys.SCOPES["estimates:write"])
        page = self.sign_in().get("/developer/access")  # assistant keys live in Developer > Logs & access
        for scope in agent_keys.OFF_BY_DEFAULT:
            self.assertNotIn(f'value="{scope}" checked', page.text)
        self.assertIn('value="customers:read" checked', page.text)


class AccessLogKeepsCodesOut(unittest.TestCase):
    def test_codes_and_query_strings_are_hidden(self):
        tok = secrets.token_urlsafe(32)
        cases = {
            f"/status/{tok}": "/status/…",
            f"/status/{tok}/visit.ics": "/status/…/visit.ics",
            f"/status/{tok}/files/12": "/status/…/files/12",
            f"/sign/ro/{tok}": "/sign/ro/…",
            f"/sign/invoice/7?token={tok}": "/sign/invoice/7?…",
            f"/live/overlay/{tok}/data": "/live/overlay/…/data",
            f"/webhooks/railway/{tok}": "/webhooks/railway/…",
            f"/calendar-feed/{tok}.ics": "/calendar-feed/….ics",
            "/ro/41": "/ro/41",
            "/ro/41/edit": "/ro/41/edit",
            "/site/services/brakes": "/site/services/brakes",
            "/healthz": "/healthz",
        }
        for raw, want in cases.items():
            self.assertEqual(log_redact.redact_path(raw), want, raw)
            self.assertNotIn(tok, log_redact.redact_path(raw))

    def test_filter_rewrites_the_uvicorn_line(self):
        tok = secrets.token_urlsafe(32)
        record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                                   ("1.2.3.4:5", "GET", f"/status/{tok}", "1.1", 200), None)
        log_redact.AccessLogRedactor().filter(record)
        self.assertNotIn(tok, record.getMessage())
        self.assertIn("/status/…", record.getMessage())

    def test_the_app_installs_it(self):
        import app.main  # noqa: F401
        self.assertTrue(any(isinstance(f, log_redact.AccessLogRedactor)
                            for f in logging.getLogger("uvicorn.access").filters))


class WebsiteLookupIsViewOnly(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from app.database import Base, get_db
        from app.main import app
        self.app = app
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        public_routes.STATUS_LIMIT.seen.clear()
        self.client = TestClient(app, follow_redirects=False)
        self.token = secrets.token_urlsafe(32)
        with self.Session() as db:
            c = Customer(first_name="Pat", last_name="Example", phone="6025550123")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2012, make="Ford", model="Focus")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="waiting_approval", public_token=self.token)
            db.add(ro)
            db.flush()
            db.add(LineItem(repair_order_id=ro.id, description="Front brakes", unit_price=300, approval="pending"))
            db.commit()
            self.ro_id = ro.id

    def tearDown(self):
        from app.database import get_db
        self.app.dependency_overrides.pop(get_db, None)
        self.client.close()
        self.engine.dispose()

    def test_lookup_shows_status_but_never_the_approval_link(self):
        r = self.client.post("/site/status", data={"reference": f"WEB-{self.ro_id}", "phone": "6025550123"})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/site/status/view")
        self.assertNotIn(self.token, r.headers["location"])
        page = self.client.get("/site/status/view")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"WEB-{self.ro_id}", page.text)
        self.assertIn("Waiting Approval", page.text)
        self.assertNotIn(self.token, page.text)
        self.assertNotIn("/sign/ro/", page.text)
        self.assertIn("link we texted you", page.text)
        # The lookup page's "saved status" shortcut doesn't leak it either.
        self.assertNotIn(self.token, self.client.get("/site/status").text)

    def test_view_needs_a_fresh_lookup(self):
        self.assertEqual(self.client.get("/site/status/view").headers["location"], "/site/status")
        self.client.post("/site/status", data={"reference": f"WEB-{self.ro_id}", "phone": "6025550123"})
        import time as real_time
        later = real_time.time() + public_routes.STATUS_VIEW_SECONDS + 5
        with patch.object(public_routes.time, "time", return_value=later):
            self.assertEqual(self.client.get("/site/status/view").headers["location"], "/site/status")

    def test_wrong_phone_still_gets_nothing(self):
        r = self.client.post("/site/status", data={"reference": f"WEB-{self.ro_id}", "phone": "6025550100"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.client.get("/site/status/view").status_code, 303)

    def test_the_private_texted_link_still_approves(self):
        page = self.client.get(f"/status/{self.token}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"/sign/ro/{self.token}", page.text)


if __name__ == "__main__":
    unittest.main()


class SmallerSignInFixes(_Setup):
    def test_someone_elses_bad_tries_dont_lock_out_a_good_key(self):
        from app.security import limiter
        _, headers = self.issue(scopes=DRAFTS)
        for _ in range(40):
            self.client.get("/internal/agent/v1/whoami", headers={"Authorization": "Bearer iak_" + "x" * 40})
        self.assertEqual(self.client.get("/internal/agent/v1/whoami",
                                         headers={"Authorization": "Bearer iak_" + "y" * 40}).status_code, 429)
        self.assertEqual(self.client.get("/internal/agent/v1/whoami", headers=headers).status_code, 200)
        mcp = self.client.post("/internal/agent/mcp", headers=headers,
                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        self.assertEqual(mcp.status_code, 200, mcp.text)
        limiter.clear("agent:ip:testclient")

    def test_login_checks_a_password_even_for_unknown_names(self):
        import app.main as main
        with patch.object(main, "verify_password", wraps=main.verify_password) as checked:
            self.client.post("/login", data={"username": "nobody-here", "password": "wrong-password-1"})
        self.assertEqual(checked.call_count, 1)

    def test_problem_report_wont_bounce_to_another_site(self):
        client = self.sign_in()
        with patch("app.routes.imperial_tasks.require_tasks_enabled"), \
             patch("app.routes.imperial_tasks.create_problem_report", return_value=type("T", (), {"id": 1, "status": "open"})()):
            r = client.post("/problems", data={"page": "/\\evil.example/x", "comment": "test"})
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/dashboard"), r.headers["location"])

    def test_connect_page_says_who_asks_and_what_it_replaces(self):
        from urllib.parse import urlencode
        from test_agent_connector import CALLBACK, pkce
        with self.Session() as db:
            agent_keys.issue(db, 1, agent_connector.CONNECTOR_NAME, DRAFTS, 90)
        client_id = self.client.post("/internal/agent/oauth/register",
                                     json={"client_name": "Claude", "redirect_uris": [CALLBACK]}).json()["client_id"]
        _, challenge = pkce()
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "code_challenge": challenge,
                  "code_challenge_method": "S256", "state": "s", "scope": ""}
        page = self.sign_in().get("/connect/authorize?" + urlencode(params))
        self.assertEqual(page.status_code, 200)
        self.assertIn("Asked by: Claude", page.text)
        self.assertIn("If you got here from a link someone sent you, tap Deny", page.text)
        self.assertIn("Claude connections already working here", page.text)  # names them, so a second account can keep both
        self.assertIn("Claude connector, made", page.text)
        for scope in agent_keys.OFF_BY_DEFAULT:
            self.assertNotIn(f'value="{scope}" checked', page.text)
