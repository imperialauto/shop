"""The assistant records a customer's answer on estimate lines, on the owner's word. Made-up data only."""
from test_agent_api import _Setup
from test_agent_connector import _Flow
from test_estimate_tools import SAMPLE, make_job

from app.agent_keys import AgentAction
from app.dispatch_model import DispatchAudit
from app.models import Communication, Invoice, LineItem, RepairOrder

URL = "/internal/agent/v1/jobs/{}/lines/approval"


class LineApprovalTests(_Setup):
    def post(self, headers, ro_id, **body):
        return self.client.post(URL.format(ro_id), headers=headers, json=body)

    def test_declined_lines_drop_out_of_the_totals_and_are_logged(self):
        _, headers = self.issue()
        lines = [dict(line, approval="approved") for line in SAMPLE[:4]] + SAMPLE[4:]
        ro_id, ids = make_job(self.Session, lines, status="in_progress")
        before = self.client.get(f"/internal/agent/v1/jobs/{ro_id}", headers=headers).json()
        out = self.post(headers, ro_id, line_ids=ids[4:], decision="declined", source="phone",
                        note="Customer can't afford it right now")
        self.assertEqual(out.status_code, 200, out.text)
        self.assertEqual(out.json()["changed"], ids[4:])
        self.assertLess(out.json()["totals"]["total_with_options"], before["totals"]["total_with_options"])
        with self.Session() as db:
            for li in db.query(LineItem).filter(LineItem.id.in_(ids[4:])):
                self.assertEqual((li.approval, li.approval_source), ("declined", "phone"))
                self.assertTrue(li.approval_recorded_by.startswith("assistant:"))
                self.assertIsNotNone(li.decided_at)
            self.assertEqual(db.get(RepairOrder, ro_id).status, "in_progress")
            [audit] = db.query(DispatchAudit).filter(DispatchAudit.action == "line_approval_owner_word").all()
            self.assertIn("owner's word", audit.detail)
            self.assertIn("afford", audit.detail)
            self.assertEqual([a.action for a in db.query(AgentAction)], ["estimate.line_approval"])
            self.assertEqual(db.query(Communication).count(), 0)
        again = self.post(headers, ro_id, line_ids=ids[4:], decision="declined")
        self.assertEqual(again.json()["changed"], [])

    def test_approve_moves_the_job_on_and_waiting_puts_it_back(self):
        _, headers = self.issue()
        ro_id, ids = make_job(self.Session, [dict(line, approval="pending") for line in SAMPLE],
                              status="waiting_approval")
        out = self.post(headers, ro_id, line_ids=ids, decision="approved", source="in_person")
        self.assertEqual(out.status_code, 200, out.text)
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, ro_id).status, "approval_received")
        back = self.post(headers, ro_id, line_ids=ids[4:], decision="waiting")
        self.assertEqual(back.status_code, 200, back.text)
        with self.Session() as db:
            li = db.get(LineItem, ids[4])
            self.assertEqual((li.approval, li.decided_at, li.approval_source), ("pending", None, None))

    def test_same_limits_as_the_job_page(self):
        _, headers = self.issue()
        ro_id, ids = make_job(self.Session, SAMPLE, invoiced=True)
        with self.Session() as db:
            db.query(Invoice).update({"status": "sent"})
            db.commit()
        self.assertEqual(self.post(headers, ro_id, line_ids=ids[:1], decision="declined").status_code, 409)

        ro_id, ids = make_job(self.Session, SAMPLE + [
            {"description": "Referral credit", "item_type": "discount", "unit_price": -25}])
        self.assertEqual(self.post(headers, ro_id, line_ids=ids[-1:], decision="declined").status_code, 409)
        self.assertEqual(self.post(headers, ro_id, line_ids=[99999], decision="declined").status_code, 404)
        self.assertEqual(self.post(headers, ro_id, line_ids=ids[:1], decision="maybe").status_code, 422)
        self.assertEqual(self.post(headers, ro_id, line_ids=ids[:1], decision="declined", source="email").status_code, 422)

        with self.Session() as db:
            li = db.get(LineItem, ids[0])
            from datetime import datetime, timezone
            li.completed_at = datetime.now(timezone.utc)
            db.commit()
        self.assertEqual(self.post(headers, ro_id, line_ids=ids[:1], decision="declined").status_code, 409)

        ro_id, ids = make_job(self.Session, [dict(SAMPLE[1], approval="approved")], status="in_progress")
        refused = self.post(headers, ro_id, line_ids=ids, decision="declined")
        self.assertEqual(refused.status_code, 409)
        self.assertIn("nothing approved", refused.json()["detail"])

        ro_id, ids = make_job(self.Session, SAMPLE, status="delivered")
        self.assertEqual(self.post(headers, ro_id, line_ids=ids[:1], decision="declined").status_code, 409)
        with self.Session() as db:
            self.assertEqual(db.query(AgentAction).count(), 0)


class LineApprovalToolTests(_Flow):
    def test_tool_declines_lines(self):
        headers, _ = self.connect()
        ro_id, ids = make_job(self.Session, SAMPLE)
        out = self.rpc(headers, "tools/call", {"name": "set_line_approval", "arguments": {
            "job_id": ro_id, "line_ids": ids[4:], "decision": "declined", "source": "phone"}}).json()["result"]
        self.assertFalse(out["isError"], out)
        with self.Session() as db:
            self.assertEqual({db.get(LineItem, i).approval for i in ids[4:]}, {"declined"})
