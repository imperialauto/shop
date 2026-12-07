"""Ask for approval on lines added to a job already under way texts (or queues) the customer's link
without dragging the job back to Waiting Approval. A job still before approval moves there as before,
and the job's money doesn't change. Made-up data, private database, no live services; nothing is texted."""
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import customer_file, money_rules
from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchEvent, DispatchItem
from app.main import app
from app.models import Customer, LineItem, RepairOrder, User, Vehicle
from app.routes import dispatch

PASSWORD = "fixture-password-1"
UNDER_WAY = ("in_progress", "waiting_parts", "complete")


def thread(path, phone):
    return {"messages": [{"id": "AC1", "direction": "INBOUND"}]}, None


class AskForApprovalStageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.read_only = app.state.read_only
        app.state.read_only = False
        with self.Session() as db:
            for uid, name, role in ((1, "owner", "owner"), (2, "office", "office")):
                db.add(User(id=uid, username=name, password_hash=hash_password(PASSWORD), role=role))
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="(602) 555-0100"))
            db.add(Vehicle(id=1, customer_id=1, year=2016, make="Ford", model="Focus"))
            db.commit()
        self.clients = {}

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def client(self, name):
        if name not in self.clients:
            c = TestClient(app, follow_redirects=False)
            c.post("/login", data={"username": name, "password": PASSWORD})
            self.clients[name] = c
        return self.clients[name]

    def job(self, status, approved=True):
        """A job with approved work (unless approved=False) and one line added that nobody has asked about."""
        with self.Session() as db:
            self.made = getattr(self, "made", 0) + 1
            ro = RepairOrder(customer_id=1, vehicle_id=1, status=status, public_token=f"made-up-token-{self.made}")
            db.add(ro)
            db.flush()
            if approved:
                db.add(LineItem(repair_order_id=ro.id, description="Water pump", quantity=1, unit_price=420,
                                approval="approved"))
            db.add(LineItem(repair_order_id=ro.id, description="Thermostat", quantity=2, unit_price=65.5))
            db.commit()
            return ro.id

    def money(self, ro_id):
        with self.Session() as db:
            ro = db.get(RepairOrder, ro_id)
            lines = sorted((li.description, li.quantity, li.unit_price, li.total) for li in ro.line_items)
            return lines, round(money_rules.tax_on(ro.line_items), 2)

    def ask(self, who, ro_id):
        before = self.money(ro_id)
        with patch.object(customer_file, "_bridge", thread):
            r = self.client(who).post(f"/ro/{ro_id}/request-approval")
        self.assertIn(r.status_code, (302, 303), r.text)
        self.assertEqual(self.money(ro_id), before)
        with self.Session() as db:
            ro = db.get(RepairOrder, ro_id)
            pending = {li.description for li in ro.line_items if li.approval == "pending"}
            return ro.status, pending, db.query(DispatchItem).filter(DispatchItem.category == "approval_link").count()

    def test_owner_ask_on_work_under_way_keeps_its_column(self):
        for status in UNDER_WAY:
            with self.subTest(status=status):
                ro_id = self.job(status)
                state, pending, _ = self.ask("owner", ro_id)
                self.assertEqual(state, status)
                self.assertEqual(pending, {"Thermostat"})  # the added line still goes to the customer

    def test_office_ask_on_work_under_way_keeps_its_column(self):
        for status in UNDER_WAY:
            with self.subTest(status=status):
                ro_id = self.job(status)
                state, pending, _ = self.ask("office", ro_id)
                self.assertEqual(state, status)
                self.assertEqual(pending, {"Thermostat"})

    def test_owner_texting_a_changed_price_keeps_work_under_way_in_its_column(self):
        from app import line_changes
        for status in UNDER_WAY:
            with self.subTest(status=status):
                ro_id = self.job(status)
                with self.Session() as db:
                    pump = next(li for li in db.get(RepairOrder, ro_id).line_items if li.description == "Water pump")
                    line_changes.revise(db, pump, "owner", unit_price=445)
                    db.commit()
                state, pending, _ = self.ask("owner", ro_id)
                self.assertEqual(state, status)
                self.assertEqual(pending, {"Water pump", "Thermostat"})

    def test_new_estimate_still_moves_to_waiting_approval(self):
        for who in ("owner", "office"):
            for status in ("intake", "diagnosing", "approval_received"):
                with self.subTest(who=who, status=status):
                    ro_id = self.job(status, approved=False)
                    state, pending, _ = self.ask(who, ro_id)
                    self.assertEqual(state, "waiting_approval")
                    self.assertEqual(pending, {"Thermostat"})

    def test_every_status_moves_or_stays_as_the_table_says(self):
        """Before work starts (an unknown or empty status included) a job moves to Waiting approval;
        work under way, picked up or closed keeps its column. Checked on the rule and through the page."""
        from app import line_changes
        moves = ("intake", "diagnosing", "approval_received", "waiting_approval", "estimate", None)
        stays = ("waiting_parts", "in_progress", "complete", "delivered", "cancelled")
        self.assertEqual(set(stays), set(line_changes.UNDER_WAY))
        for status in moves + stays:
            with self.subTest(status=status):
                self.assertEqual(line_changes.can_reask(status), status in moves)
                ro_id = self.job("intake", approved=False)
                with self.Session() as db:
                    db.get(RepairOrder, ro_id).status = status
                    db.commit()
                state, pending, _ = self.ask("office", ro_id)
                self.assertEqual(state, "waiting_approval" if status in moves else status)
                self.assertEqual(pending, {"Thermostat"})  # the line waits on the customer either way

    def test_owner_text_command_keeps_work_under_way_in_its_column(self):
        def prepare(ro_id, message_id):
            with self.Session() as db:
                db.add(DispatchEvent(quo_message_id=message_id))
                for li in db.get(RepairOrder, ro_id).line_items:
                    li.approval = li.approval or "pending"
                db.commit()
                before = self.money(ro_id)
                with patch.object(dispatch, "_is_owner", lambda phone: True):
                    reply = dispatch._owner_prepare_link(db, dispatch.OwnerAction(
                        action="prepare_link", ownerPhone="+16025550000", ownerMessageId=message_id, roId=ro_id,
                        evidence=f"prepare approval RO #{ro_id} fitment verified", customerMessageId="AC1"))
                self.assertIn("Nothing sent", reply["ownerReply"])
                self.assertEqual(self.money(ro_id), before)
                return db.get(RepairOrder, ro_id).status

        self.assertEqual(prepare(self.job("in_progress"), "owner-1"), "in_progress")
        self.assertEqual(prepare(self.job("diagnosing", approved=False), "owner-2"), "waiting_approval")


if __name__ == "__main__":
    unittest.main()
