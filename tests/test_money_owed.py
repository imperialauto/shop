"""Estimates, repair orders and invoices kept apart, the money owed list and its Text balance button.
Made-up data, private database. Nothing is texted: the send path is checked by counting outbound rows."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from test_agent_api import _Setup

from app import customer_file, job_stage, money_owed, shop_board
from app.dispatch_model import DispatchItem, DispatchOutbound
from app.models import Customer, Invoice, JobDeposit, LineItem, Payment, RepairOrder, Vehicle


def thread(path, phone):
    return {"messages": [{"id": "AC1", "direction": "INBOUND"}]}, None


def broken(path, phone):
    return None, "not_connected"


class JobStageUnitTests(_Setup):
    def test_stage_follows_the_paperwork(self):
        def ro(status="diagnosing", approvals=(), invoices=()):
            return SimpleNamespace(status=status, line_items=[SimpleNamespace(approval=a) for a in approvals],
                                   invoices=list(invoices))
        self.assertEqual(job_stage.stage(ro(approvals=(None, "pending"))), job_stage.ESTIMATE)
        self.assertEqual(job_stage.stage(ro(approvals=("declined",))), job_stage.ESTIMATE)
        self.assertEqual(job_stage.stage(ro(approvals=("approved", "pending"))), job_stage.REPAIR_ORDER)
        live = SimpleNamespace(status="sent", balance=338.0, paid_total=413.0)
        self.assertEqual(job_stage.stage(ro(approvals=("approved",), invoices=(live,))), job_stage.INVOICE)
        void = SimpleNamespace(status="void", balance=0.0, paid_total=0.0)
        self.assertEqual(job_stage.stage(ro(approvals=("approved",), invoices=(void,))), job_stage.REPAIR_ORDER)
        self.assertEqual(job_stage.stage(ro(status="cancelled", approvals=("approved",))), job_stage.CLOSED)
        self.assertFalse(job_stage.is_work(ro(approvals=("pending",))))
        self.assertTrue(job_stage.is_work(ro(approvals=("approved",))))


class MoneyOwedTests(_Setup):
    """One customer, one truck: an injector job that was done and a lifter quote that was never approved."""

    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="(602) 555-0100"))
            db.add(Vehicle(id=1, customer_id=1, year=2018, make="Ram", model="1500"))
            db.add(RepairOrder(id=16, customer_id=1, vehicle_id=1, status="in_progress", public_token="t16"))
            db.add(RepairOrder(id=17, customer_id=1, vehicle_id=1, status="waiting_approval", public_token="t17"))
            db.add_all([
                LineItem(id=1, repair_order_id=16, description="Fuel injectors", item_type="part",
                         unit_price=400, approval="approved"),
                LineItem(id=2, repair_order_id=16, description="Labor: injectors", item_type="labor",
                         quantity=2, unit_price=150, approval="approved"),
                LineItem(id=3, repair_order_id=17, description="Lifters", item_type="part",
                         unit_price=1200, approval="pending"),
            ])
            db.add(JobDeposit(repair_order_id=16, amount=300, method="cash", recorded_by="owner"))
            db.commit()
        self.owner = self.sign_in("owner")
        self.office = self.sign_in("office")

    def finish_job_16(self):
        with self.Session() as db:
            for li in db.get(RepairOrder, 16).line_items:
                li.completed_at = datetime.now(timezone.utc) - timedelta(days=5)
            db.commit()

    def invoice_job_16(self, total=700.0, paid=300.0, days=10):
        with self.Session() as db:
            inv = Invoice(id=9, repair_order_id=16, subtotal=total, total=total, status="sent",
                          created_at=datetime.utcnow() - timedelta(days=days))
            db.add(inv)
            db.flush()
            db.add(Payment(invoice_id=inv.id, amount=paid, method="cash"))
            db.commit()

    def test_a_newer_quote_never_hides_approved_work_on_the_same_car(self):
        with self.Session() as db:
            ids = [o.id for o in shop_board.open_orders(db)]
        self.assertEqual(ids, [17, 16])

    def test_two_quotes_on_one_car_still_show_once(self):
        with self.Session() as db:
            db.add(RepairOrder(id=18, customer_id=1, vehicle_id=1, status="diagnosing", public_token="t18"))
            db.commit()
            ids = [o.id for o in shop_board.open_orders(db)]
        self.assertEqual(ids, [18, 16])

    def test_job_page_says_estimate_or_repair_order(self):
        self.assertIn("Estimate", self.owner.get("/ro/17").text.split('id="job-stage"')[1][:200])
        self.assertIn("Repair order", self.owner.get("/ro/16").text.split('id="job-stage"')[1][:200])

    def test_unfinished_work_and_quotes_stay_off_the_list(self):
        with self.Session() as db:
            data = money_owed.rows(db)
        self.assertEqual((data["invoices"], data["not_invoiced"], data["total"]), ([], [], 0))

    def test_finished_work_with_no_invoice_shows_what_is_left_after_the_deposit(self):
        self.finish_job_16()
        with self.Session() as db:
            data = money_owed.rows(db)
        [row] = data["not_invoiced"]
        self.assertEqual((row["job_id"], row["balance"], row["days"]), (16, round(row["total"] - 300, 2), 5))
        page = self.owner.get("/invoices/owed").text
        self.assertIn('action="/invoices/create/16"', page)
        self.assertNotIn("text-balance", page)
        self.assertNotIn("Lifters", page)

    def test_invoice_balance_shows_oldest_first_with_the_text_button(self):
        self.invoice_job_16()
        with self.Session() as db:
            [row] = money_owed.rows(db)["invoices"]
        self.assertEqual((row["invoice_id"], row["balance"], row["days"], row["can_text"]), (9, 400.0, 10, True))
        page = self.owner.get("/invoices/owed").text
        self.assertIn('action="/invoices/9/text-balance"', page)
        self.assertNotIn("text-balance", self.office.get("/invoices/owed").text)  # office can look, not text

    def test_text_balance_needs_the_owner_and_the_confirm(self):
        self.invoice_job_16()
        with patch.object(customer_file, "_bridge", thread):
            self.assertEqual(self.office.post("/invoices/9/text-balance", data={"confirm": "send"}).status_code, 403)
            self.assertEqual(self.owner.post("/invoices/9/text-balance", data={}).status_code, 400)
            with self.Session() as db:
                self.assertEqual(db.query(DispatchItem).count(), 0)
            r = self.owner.post("/invoices/9/text-balance", data={"confirm": "send"})
            self.assertEqual(r.status_code, 303)
            self.assertIn("/invoices/owed", r.headers["location"])
            again = self.owner.post("/invoices/9/text-balance", data={"confirm": "send"})
        self.assertIn("already", again.headers["location"])
        with self.Session() as db:
            [item] = db.query(DispatchItem).all()
            self.assertEqual((item.category, item.status), ("balance_text", "approved"))
            self.assertIn("$400.00", item.draft_reply)
            self.assertEqual(db.query(DispatchOutbound).count(), 1)

    def test_unreadable_thread_holds_the_text_for_the_owner(self):
        self.invoice_job_16()
        with patch.object(customer_file, "_bridge", broken):
            self.owner.post("/invoices/9/text-balance", data={"confirm": "send"})
        with self.Session() as db:
            [item] = db.query(DispatchItem).all()
            self.assertEqual(item.status, "needs_owner")
            self.assertEqual(db.query(DispatchOutbound).count(), 0)

    def test_paid_invoice_is_not_texted(self):
        self.invoice_job_16(paid=700.0)
        with patch.object(customer_file, "_bridge", thread):
            self.owner.post("/invoices/9/text-balance", data={"confirm": "send"})
        with self.Session() as db:
            self.assertEqual(db.query(DispatchItem).count(), 0)
            self.assertEqual(money_owed.rows(db)["invoices"], [])
