"""Claude connector: owner sign-in hands Claude a key without it passing through chat. Made-up data only."""
import base64
import hashlib
import os
import secrets
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi.testclient import TestClient

from test_agent_api import PASSWORD, _Setup

from app import agent_connector, agent_keys
from app.agent_keys import AgentAction, AgentKey
from app.main import app
from app.models import Customer, RepairOrder, Vehicle

CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class _Flow(_Setup):
    def setUp(self):
        super().setUp()
        agent_connector._used_codes.clear()

    def register(self, uris=(CALLBACK,)):
        return self.client.post("/internal/agent/oauth/register", json={"client_name": "Claude", "redirect_uris": list(uris)})

    def auth_params(self, client_id, challenge, scope=""):
        return {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                "code_challenge": challenge, "code_challenge_method": "S256", "state": "st-123", "scope": scope}

    def approve(self, owner, client_id, challenge, scopes=None, decision="allow", days=90, label=""):
        data = dict(self.auth_params(client_id, challenge))
        data.update(decision=decision, days=str(days), scopes=scopes or list(agent_keys.SCOPES), label=label)
        return owner.post("/connect/authorize", data=data)

    def connect(self, scopes=None, label=""):
        client_id = self.register().json()["client_id"]
        verifier, challenge = pkce()
        owner = self.sign_in()
        back = urlparse(self.approve(owner, client_id, challenge, scopes, label=label).headers["location"])
        code = parse_qs(back.query)["code"][0]
        got = self.client.post("/internal/agent/oauth/token", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "client_id": client_id, "redirect_uri": CALLBACK})
        self.assertEqual(got.status_code, 200, got.text)
        return {"Authorization": "Bearer " + got.json()["access_token"]}, got.json()

    def rpc(self, headers, method, params=None, id_=1):
        return self.client.post("/internal/agent/mcp", headers=headers,
                                json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


class DiscoveryTests(_Flow):
    def test_off_until_feature_is_on(self):
        with patch.dict(os.environ, {"AGENT_API_ENABLED": "false"}):
            for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"):
                self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.register().status_code, 404)
            self.assertEqual(self.client.post("/internal/agent/mcp", json={}).status_code, 404)

    def test_metadata_points_at_this_dashboard(self):
        res = self.client.get("/.well-known/oauth-protected-resource").json()
        self.assertTrue(res["resource"].endswith("/internal/agent/mcp"))
        meta = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertTrue(meta["authorization_endpoint"].endswith("/connect/authorize"))
        self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])

    def test_mcp_without_token_points_claude_to_sign_in(self):
        got = self.client.post("/internal/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(got.status_code, 401)
        self.assertIn("resource_metadata=", got.headers["www-authenticate"])


class RegistrationTests(_Flow):
    def test_only_claude_callbacks_are_accepted(self):
        self.assertEqual(self.register(["https://evil.example/cb"]).status_code, 400)
        self.assertEqual(self.register([CALLBACK, "https://evil.example/cb"]).status_code, 400)
        self.assertEqual(self.register().status_code, 201)

    def test_forged_client_id_is_refused(self):
        _, challenge = pkce()
        owner = self.sign_in()
        page = owner.get("/connect/authorize?" + urlencode(self.auth_params("made-up", challenge)))
        self.assertEqual(page.status_code, 400)
        self.assertEqual(self.approve(owner, "made-up", challenge).status_code, 400)


class ConsentTests(_Flow):
    def test_signed_out_owner_goes_to_login_and_comes_back_to_the_whole_request(self):
        client_id = self.register().json()["client_id"]
        _, challenge = pkce()
        url = "/connect/authorize?" + urlencode(self.auth_params(client_id, challenge))
        browser = TestClient(app, follow_redirects=False)
        first = browser.get(url, headers={"accept": "text/html"})
        self.assertEqual(first.headers["location"], "/login")
        back = browser.post("/login", data={"username": "owner", "password": PASSWORD})
        self.assertEqual(parse_qs(urlparse(back.headers["location"]).query)["client_id"][0], client_id)
        page = browser.get(back.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("Allow", page.text)

    def test_allow_page_lets_the_browser_return_to_claude(self):
        client_id = self.register().json()["client_id"]
        _, challenge = pkce()
        page = self.sign_in().get("/connect/authorize?" + urlencode(self.auth_params(client_id, challenge)))
        policy = page.headers["content-security-policy"]
        form_action = next(p for p in policy.split(";") if p.strip().startswith("form-action"))
        self.assertIn("https://claude.ai", form_action)
        self.assertIn("frame-ancestors 'none'", policy)

    def test_only_the_owner_can_allow(self):
        client_id = self.register().json()["client_id"]
        _, challenge = pkce()
        office = self.sign_in("office")
        self.assertEqual(office.get("/connect/authorize?" + urlencode(self.auth_params(client_id, challenge))).status_code, 403)
        self.assertEqual(self.approve(office, client_id, challenge).status_code, 403)

    def test_deny_sends_claude_away_without_a_code(self):
        client_id = self.register().json()["client_id"]
        _, challenge = pkce()
        back = self.approve(self.sign_in(), client_id, challenge, decision="deny")
        query = parse_qs(urlparse(back.headers["location"]).query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertNotIn("code", query)


class TokenTests(_Flow):
    def test_full_connect_issues_a_hashed_connector_key(self):
        headers, body = self.connect()
        self.assertEqual(body["token_type"], "Bearer")
        raw = headers["Authorization"][7:]
        with self.Session() as db:
            key = db.query(AgentKey).one()
            self.assertEqual(key.name, agent_connector.CONNECTOR_NAME)
            self.assertNotIn(raw, (key.key_hash, key.key_prefix))

    def test_wrong_verifier_reused_or_tampered_codes_fail(self):
        client_id = self.register().json()["client_id"]
        verifier, challenge = pkce()
        back = self.approve(self.sign_in(), client_id, challenge)
        code = parse_qs(urlparse(back.headers["location"]).query)["code"][0]
        base = {"grant_type": "authorization_code", "client_id": client_id, "redirect_uri": CALLBACK}
        bad = self.client.post("/internal/agent/oauth/token", data={**base, "code": code, "code_verifier": "x" * 50})
        self.assertEqual(bad.json()["error"], "invalid_grant")
        bad = self.client.post("/internal/agent/oauth/token", data={**base, "code": code + "x", "code_verifier": verifier})
        self.assertEqual(bad.json()["error"], "invalid_grant")
        good = self.client.post("/internal/agent/oauth/token", data={**base, "code": code, "code_verifier": verifier})
        self.assertEqual(good.status_code, 200)
        again = self.client.post("/internal/agent/oauth/token", data={**base, "code": code, "code_verifier": verifier})
        self.assertEqual(again.json()["error"], "invalid_grant")

    def test_reconnecting_replaces_the_old_connector_key(self):
        old, _ = self.connect()
        new, _ = self.connect()
        self.assertEqual(self.rpc(old, "ping").status_code, 401)
        self.assertEqual(self.rpc(new, "ping").status_code, 200)
        with self.Session() as db:
            self.assertEqual(len(agent_keys.active_keys(db)), 1)

    def test_a_second_named_connection_keeps_both_working(self):
        first, _ = self.connect()
        second, _ = self.connect(label="Second account")
        self.assertEqual(self.rpc(first, "ping").status_code, 200)
        self.assertEqual(self.rpc(second, "ping").status_code, 200)
        again, _ = self.connect(label="second   account")  # same name, spacing aside: replaces only that one
        self.assertEqual(self.rpc(second, "ping").status_code, 401)
        self.assertEqual(self.rpc(first, "ping").status_code, 200)
        self.assertEqual(self.rpc(again, "ping").status_code, 200)
        with self.Session() as db:
            self.assertEqual(sorted(k.name for k in agent_keys.active_keys(db)),
                             ["Claude connector", "Claude connector · second account"])  # the newer spelling stays

    def test_consent_page_lists_connections_and_suggests_a_new_name(self):
        self.connect()
        client_id = self.register().json()["client_id"]
        _, challenge = pkce()
        page = self.sign_in().get("/connect/authorize?" + urlencode(self.auth_params(client_id, challenge))).text
        self.assertIn("Claude connector, made", page)
        self.assertIn('value="Second account"', page)
        self.assertNotIn("turns off the Claude connection", page)

    def test_connection_names_are_capped(self):
        for n in range(agent_connector.MAX_CONNECTIONS):
            self.connect(label=f"acct {n}")
        client_id = self.register().json()["client_id"]
        _, challenge = pkce()
        refused = self.approve(self.sign_in(), client_id, challenge, label="one more")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("Revoke one in Settings", refused.text)


class McpTests(_Flow):
    def test_initialize_list_and_call(self):
        headers, _ = self.connect()
        init = self.rpc(headers, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "test", "version": "1"}}).json()
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.client.post("/internal/agent/mcp", headers=headers,
                                          json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code, 202)
        names = {t["name"] for t in self.rpc(headers, "tools/list").json()["result"]["tools"]}
        self.assertEqual(names, set(agent_connector.TOOLS))
        made = self.rpc(headers, "tools/call", {"name": "add_customer", "arguments": {
            "first_name": "Pat", "last_name": "Example", "phone": "(602) 555-0100"}}).json()["result"]
        self.assertFalse(made["isError"], made)
        found = self.rpc(headers, "tools/call", {"name": "find_customers", "arguments": {"query": "6025550100"}}).json()["result"]
        self.assertIn("Pat", found["content"][0]["text"])
        with self.Session() as db:
            self.assertEqual([a.action for a in db.query(AgentAction).all()], ["customer.create"])

    def test_scopes_limit_tools(self):
        headers, _ = self.connect(scopes=["customers:read"])
        names = {t["name"] for t in self.rpc(headers, "tools/list").json()["result"]["tools"]}
        self.assertEqual(names, {"find_customers", "get_customer"})
        refused = self.rpc(headers, "tools/call", {"name": "add_customer", "arguments": {
            "first_name": "Pat", "last_name": "Example"}}).json()["result"]
        self.assertTrue(refused["isError"])

    def test_bad_arguments_and_missing_records_are_tool_errors(self):
        headers, _ = self.connect()
        bad = self.rpc(headers, "tools/call", {"name": "get_customer", "arguments": {"customer_id": "x"}}).json()["result"]
        self.assertTrue(bad["isError"])
        missing = self.rpc(headers, "tools/call", {"name": "get_job", "arguments": {"job_id": 999}}).json()["result"]
        self.assertTrue(missing["isError"])
        self.assertIn("not found", missing["content"][0]["text"])

    def test_set_job_status_tool(self):
        headers, _ = self.connect()
        with self.Session() as db:
            c = Customer(first_name="Sam", last_name="Example")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, make="Dodge")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="intake", public_token="u" * 40)
            db.add(ro)
            db.commit()
            ro_id = ro.id
        moved = self.rpc(headers, "tools/call", {"name": "set_job_status", "arguments": {
            "job_id": ro_id, "status": "diagnosing", "note": "scan for codes"}}).json()["result"]
        self.assertFalse(moved["isError"], moved)
        self.assertIn('"status": "diagnosing"', moved["content"][0]["text"])
        refused = self.rpc(headers, "tools/call", {"name": "set_job_status", "arguments": {
            "job_id": ro_id, "status": "delivered"}}).json()["result"]
        self.assertTrue(refused["isError"])
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, ro_id).status, "diagnosing")
            self.assertEqual([a.action for a in db.query(AgentAction).all()], ["job.status"])

    def test_revoking_in_settings_cuts_claude_off(self):
        headers, _ = self.connect()
        with self.Session() as db:
            agent_keys.revoke(db, db.query(AgentKey).one().id, 1)
        self.assertEqual(self.rpc(headers, "tools/list").status_code, 401)


class SendApprovalToolTests(_Flow):
    """Claude's send_approval_request goes through the owner's own send, so it lands on the job. Nothing real is texted."""

    def setUp(self):
        super().setUp()
        from app.models import Customer, LineItem, RepairOrder, Vehicle
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="(602) 555-0100"))
            db.add(Vehicle(id=1, customer_id=1, year=2013, make="Ford", model="Explorer"))
            db.add(RepairOrder(id=12, customer_id=1, vehicle_id=1, status="diagnosing", public_token="made-up-token"))
            db.add(LineItem(repair_order_id=12, description="Oil cooler", unit_price=98.99))
            db.commit()

    @staticmethod
    def thread(path, phone):
        return {"messages": [{"id": "AC1", "direction": "INBOUND", "body": "any news?"}]}, None

    def send(self, headers, **args):
        from app import customer_file
        with patch.object(customer_file, "_bridge", self.thread):
            out = self.rpc(headers, "tools/call", {"name": "send_approval_request",
                                                    "arguments": {"job_id": 12, **args}}).json()["result"]
        import json
        return out["isError"], json.loads(out["content"][0]["text"])

    def outbound(self):
        from app.dispatch_model import DispatchOutbound
        with self.Session() as db:
            return [(o.kind, o.status) for o in db.query(DispatchOutbound).all()]

    def test_needs_its_own_scope(self):
        headers, _ = self.connect(scopes=[s for s in agent_keys.SCOPES if s != "estimates:send"])
        names = {t["name"] for t in self.rpc(headers, "tools/list").json()["result"]["tools"]}
        self.assertNotIn("send_approval_request", names)
        error, _ = self.send(headers)
        self.assertTrue(error)
        self.assertEqual(self.outbound(), [])

    def test_sends_once_with_its_own_wording_and_logs_it(self):
        from app.dispatch_model import DispatchAudit, DispatchItem
        headers, _ = self.connect()
        error, got = self.send(headers, message="Hi, your Explorer quote is ready. Jae")
        self.assertFalse(error, got)
        self.assertEqual((got["state"], got["sent"]), ("sending", True))
        self.assertIn("Hi, your Explorer quote is ready. Jae", got["text"])
        self.assertIn("/status/made-up-token", got["text"])  # the job's link is always in it
        self.assertEqual(self.outbound(), [("dashboard_reply", "queued")])
        with self.Session() as db:
            item = db.query(DispatchItem).one()
            self.assertEqual((item.status, item.decided_by, item.quo_conversation_id), ("approved", 1, "LINK12"))
            self.assertEqual([a.action for a in db.query(AgentAction).all()], ["approval.send"])
            self.assertIn("Claude connector", db.query(DispatchAudit).filter_by(action="owner_approve").one().detail)
        error, again = self.send(headers)
        self.assertEqual((again["state"], again["sent"]), ("in_flight", False))
        self.assertEqual(len(self.outbound()), 1)

    def test_paused_texting_sends_nothing(self):
        from app.dispatch_model import DispatchAudit
        from app.sending_pause import PAUSED
        headers, _ = self.connect()
        with self.Session() as db:
            db.add(DispatchAudit(actor="owner", action=PAUSED, detail="test"))
            db.commit()
        _, got = self.send(headers)
        self.assertEqual(got["state"], "paused")
        self.assertEqual(self.outbound(), [])


if __name__ == "__main__":
    unittest.main()


class JobVehicleAndScanToolTests(_Flow):
    """A job opened on the wrong one of a customer's cars moves to the right one, and a scan waiting for a job
    goes on it. Made-up cars and VINs; nothing is texted."""

    def setUp(self):
        super().setUp()
        from app.scan_reports import ScanReport
        with self.Session() as db:
            c = Customer(first_name="Dana", last_name="Example")
            other = Customer(first_name="Lee", last_name="Example")
            db.add_all([c, other])
            db.flush()
            x3 = Vehicle(customer_id=c.id, year=2016, make="BMW", model="X3", vin="5UXTEST0000000003")
            x1 = Vehicle(customer_id=c.id, year=2016, make="BMW", model="X1", vin="WBXTEST0000000001")
            theirs = Vehicle(customer_id=other.id, year=2018, make="Ford", model="F-150")
            db.add_all([x3, x1, theirs])
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=x3.id, status="waiting_approval", public_token="j" * 40)
            done = RepairOrder(customer_id=c.id, vehicle_id=x3.id, status="delivered", public_token="k" * 40)
            db.add_all([ro, done])
            db.flush()
            scan = ScanReport(status="needs_job", vin="WBXTEST0000000001", make="BMW", model="X1", year=2016,
                              codes="[]", fingerprint="f1")
            wrong = ScanReport(status="needs_job", vin="1G1TEST0000000009", make="CHEVROLET", model="Cruze",
                               codes="[]", fingerprint="f2")
            db.add_all([scan, wrong])
            db.commit()
            self.ids = dict(x3=x3.id, x1=x1.id, theirs=theirs.id, ro=ro.id, done=done.id, scan=scan.id, wrong=wrong.id)

    def call(self, headers, name, **arguments):
        return self.rpc(headers, "tools/call", {"name": name, "arguments": arguments}).json()["result"]

    def test_job_moves_to_the_customers_other_car_with_a_note(self):
        headers, _ = self.connect()
        i = self.ids
        moved = self.call(headers, "set_job_vehicle", job_id=i["ro"], vehicle_id=i["x1"])
        self.assertFalse(moved["isError"], moved)
        self.assertIn('"changed": true', moved["content"][0]["text"])
        again = self.call(headers, "set_job_vehicle", job_id=i["ro"], vehicle_id=i["x1"])
        self.assertIn('"changed": false', again["content"][0]["text"])
        with self.Session() as db:
            ro = db.get(RepairOrder, i["ro"])
            self.assertEqual(ro.vehicle_id, i["x1"])
            self.assertIn("Vehicle changed from 2016 BMW X3 to 2016 BMW X1.", ro.tech_notes)
            self.assertEqual([a.action for a in db.query(AgentAction).all()], ["job.vehicle"])

    def test_another_customers_car_or_a_closed_job_is_refused(self):
        headers, _ = self.connect()
        i = self.ids
        self.assertTrue(self.call(headers, "set_job_vehicle", job_id=i["ro"], vehicle_id=i["theirs"])["isError"])
        self.assertTrue(self.call(headers, "set_job_vehicle", job_id=i["done"], vehicle_id=i["x1"])["isError"])
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, i["ro"]).vehicle_id, i["x3"])
            self.assertEqual(db.get(RepairOrder, i["done"]).vehicle_id, i["x3"])
            self.assertEqual(db.query(AgentAction).count(), 0)

    def test_scan_files_only_once_the_job_is_on_the_matching_car(self):
        from app.scan_reports import ScanReport
        headers, _ = self.connect()
        i = self.ids
        refused = self.call(headers, "file_scan", scan_id=i["scan"], job_id=i["ro"])
        self.assertTrue(refused["isError"])
        self.assertIn("doesn't match", refused["content"][0]["text"])
        self.call(headers, "set_job_vehicle", job_id=i["ro"], vehicle_id=i["x1"])
        filed = self.call(headers, "file_scan", scan_id=i["scan"], job_id=i["ro"])
        self.assertFalse(filed["isError"], filed)
        self.assertIn('"changed": true', filed["content"][0]["text"])
        again = self.call(headers, "file_scan", scan_id=i["scan"], job_id=i["ro"])
        self.assertIn('"changed": false', again["content"][0]["text"])
        elsewhere = self.call(headers, "file_scan", scan_id=i["scan"], job_id=i["done"])
        self.assertTrue(elsewhere["isError"])
        self.assertTrue(self.call(headers, "file_scan", scan_id=i["wrong"], job_id=i["ro"])["isError"])
        with self.Session() as db:
            scan = db.get(ScanReport, i["scan"])
            self.assertEqual((scan.status, scan.repair_order_id), ("filed", i["ro"]))
            self.assertEqual(db.get(ScanReport, i["wrong"]).status, "needs_job")
            self.assertEqual(sorted(a.action for a in db.query(AgentAction).all()), ["job.vehicle", "scan.filed"])

    def test_a_scan_fills_the_vin_of_a_car_that_has_none(self):
        from app.scan_reports import ScanReport
        headers, _ = self.connect()
        i = self.ids
        with self.Session() as db:
            db.get(Vehicle, i["x1"]).vin = None
            db.get(RepairOrder, i["ro"]).vehicle_id = i["x1"]
            db.commit()
        self.assertFalse(self.call(headers, "file_scan", scan_id=i["scan"], job_id=i["ro"])["isError"])
        with self.Session() as db:
            self.assertEqual(db.get(Vehicle, i["x1"]).vin, "WBXTEST0000000001")
            self.assertEqual(db.get(ScanReport, i["scan"]).repair_order_id, i["ro"])

    def test_scopes_keep_the_tools_to_estimate_writers(self):
        headers, _ = self.connect(scopes=["estimates:read"])
        names = [t["name"] for t in self.rpc(headers, "tools/list").json()["result"]["tools"]]
        self.assertNotIn("set_job_vehicle", names)
        self.assertNotIn("file_scan", names)
