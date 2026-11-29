"""Money fixes from the Nov 28 code review. Made-up data, private database. Nothing here texts anyone."""
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import fixture_environment  # noqa: F401
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import estimate_pdf, job_closeout, job_deposits, money_rules, ro_delete, ro_status_policy, text_approval
from app.database import Base
from app.models import Communication, Customer, Invoice, JobDeposit, LineItem, RepairOrder, User, Vehicle
from app.routes import sign
from app.routes.invoices import totals_for


class Base_(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.db.add(User(id=1, username="owner", password_hash="x", role="owner"))
        self.db.add(Customer(id=1, first_name="Pat", last_name="Sample", phone="+16025550100"))
        self.db.add(Vehicle(id=1, customer_id=1, year=2015, make="Ford", model="Edge"))
        self.ro = RepairOrder(id=1, customer_id=1, vehicle_id=1, status="approval_received")
        self.db.add(self.ro)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def line(self, desc, price, kind="labor", approval="approved", taxable=True, qty=1):
        li = LineItem(repair_order_id=1, description=desc, item_type=kind, quantity=qty, unit_price=price,
                      approval=approval, taxable=taxable)
        self.db.add(li)
        self.db.commit()
        self.db.refresh(self.ro)
        return li

    def deposit(self, amount):
        self.db.add(JobDeposit(repair_order_id=1, amount=amount, method="zelle", received_at=datetime.utcnow()))
        self.db.commit()
        self.db.refresh(self.ro)


class UnsentLinesTests(Base_):
    def test_line_added_after_approval_is_not_billed(self):
        self.line("Brakes", 800)
        added = self.line("Struts", 1200, approval=None)
        self.assertTrue(money_rules.unsent(added))
        self.assertFalse(added.billable)
        self.assertEqual(totals_for([li for li in self.ro.line_items if li.billable])[3], 800)
        self.assertEqual(money_rules.invoice_block(self.ro), "unsent")

    def test_walk_in_job_with_nothing_sent_still_bills(self):
        li = self.line("Oil change", 79.99, approval=None)
        self.assertTrue(li.billable)
        self.assertIsNone(money_rules.invoice_block(self.ro))

    def test_shop_discount_always_counts(self):
        self.line("Brakes", 800)
        credit = self.line("Diagnostic credit", -75, kind="discount", approval=None)
        self.assertTrue(credit.billable)
        self.assertIsNone(money_rules.invoice_block(self.ro))


class PickupTests(Base_):
    def test_picked_up_needs_an_invoice(self):
        self.line("Brakes", 800)
        self.ro.status = "complete"
        self.db.commit()
        blocked = ro_status_policy.status_error(self.ro, "delivered", "owner")
        self.assertEqual(blocked[0], 409)
        self.assertIn("Make the invoice first", blocked[1])
        self.db.add(Invoice(repair_order_id=1, subtotal=800, tax_rate=0.092, tax_amount=0, total=800, status="sent"))
        self.db.commit()
        self.db.refresh(self.ro)
        self.assertIsNone(ro_status_policy.status_error(self.ro, "delivered", "owner"))

    def test_close_out_refuses_picked_up_without_invoice(self):
        li = self.line("Brakes", 800, approval=None)
        with self.assertRaises(job_closeout.CloseOutError) as caught:
            job_closeout.close_out(self.db, self.ro, "owner", [li.id], picked_up=True)
        self.assertEqual(caught.exception.status, 409)
        self.db.rollback()
        self.db.refresh(self.ro)
        result = job_closeout.close_out(self.db, self.ro, "owner", [li.id], picked_up=False)
        self.assertEqual(result["status"], "complete")

    def test_free_job_can_be_picked_up(self):
        self.line("Warranty recheck", 0)
        self.ro.status = "complete"
        self.db.commit()
        self.assertIsNone(ro_status_policy.status_error(self.ro, "delivered", "owner"))

    def test_only_owner_reopens_picked_up_job(self):
        self.line("Brakes", 800)
        self.ro.status = "delivered"
        self.db.commit()
        for role in ("office", "admin", "tech"):
            self.assertEqual(ro_status_policy.status_error(self.ro, "in_progress", role)[0], 403, role)
        self.assertIsNone(ro_status_policy.status_error(self.ro, "in_progress", "owner"))


class DepositTests(Base_):
    def test_job_with_deposit_cant_be_deleted(self):
        self.ro.status = "intake"
        self.line("Brakes", 800)
        self.deposit(400)
        self.assertTrue(any("deposit" in r for r in ro_delete.blockers(self.ro)))
        with self.assertRaises(ro_delete.DeleteRefused):
            ro_delete.delete_repair_order(self.db, self.ro, "owner")

    def test_job_with_deposit_cant_be_closed_as_not_going_ahead(self):
        self.line("Brakes", 800)
        self.deposit(400)
        blocked = ro_status_policy.status_error(self.ro, "cancelled", "owner")
        self.assertEqual(blocked[0], 409)
        self.assertIn("$400.00 deposit", blocked[1])

    def test_overpaid_deposit_is_flagged(self):
        self.line("Brakes", 500)
        declined = self.line("Struts", 1500)
        self.deposit(1000)
        declined.approval = "declined"
        self.db.commit()
        self.db.refresh(self.ro)
        self.assertEqual(job_deposits.overpaid(self.ro), 500)
        invoice = Invoice(repair_order_id=1, subtotal=500, tax_rate=0.092, tax_amount=0, total=500, status="draft")
        self.db.add(invoice)
        self.db.flush()
        job_deposits.apply_to_invoice(self.db, invoice)
        self.db.commit()
        self.assertEqual(money_rules.refund_owed(invoice), 500)


class OptionTests(Base_):
    def setUp(self):
        super().setUp()
        self.one = self.line("OPTION 1 (Duralast) pads and rotors", 1000, approval="pending")
        self.two = self.line("OPTION 2 (OE) pads and rotors", 1600, approval="pending")

    def test_pdf_and_deposit_count_one_option(self):
        sums = estimate_pdf.totals(self.ro)
        self.assertEqual(sums["recommended"]["total"], 1000)
        self.assertEqual(sums["deposit"], 500)
        self.assertEqual([o["total"] for o in sums["options"]], [1000, 1600])
        self.assertEqual(job_deposits.job_total(self.ro), 1000)

    def test_approved_option_counts(self):
        self.one.approval, self.two.approval = "declined", "approved"
        self.db.commit()
        self.db.refresh(self.ro)
        self.assertEqual(estimate_pdf.totals(self.ro)["recommended"]["total"], 1600)

    def test_two_options_approved_blocks_invoice(self):
        self.one.approval = self.two.approval = "approved"
        self.db.commit()
        self.db.refresh(self.ro)
        self.assertEqual(money_rules.invoice_block(self.ro), "two_options")

    def test_pdf_builds_with_options(self):
        self.assertTrue(estimate_pdf.build(self.ro).startswith(b"%PDF"))


class TextYesOptionTests(Base_):
    def test_yes_to_two_options_changes_nothing(self):
        self.ro.status = "waiting_approval"
        one = self.line("OPTION 1 pads", 1000, approval="pending")
        two = self.line("OPTION 2 pads", 1600, approval="pending")
        self.db.add(Communication(customer_id=1, direction="outbound", created_at=datetime.utcnow() - timedelta(hours=1),
                                  body="Hi Pat, your estimate for the 2015 Ford Edge is ready."))
        inbound = Communication(customer_id=1, direction="inbound", body="Yes", created_at=datetime.utcnow())
        self.db.add(inbound)
        self.db.commit()
        with patch.dict(os.environ, {"TEXT_YES_APPROVES": "true", "IMPERIAL_TASKS_ENABLED": "true"}):
            result = text_approval.handle_inbound(self.db, self.db.get(Customer, 1), inbound)
        self.assertEqual(result["action"], "unclear_option")
        self.db.refresh(one)
        self.db.refresh(two)
        self.assertEqual((one.approval, two.approval), ("pending", "pending"))

    def test_price_without_quote_words_is_not_a_quote(self):
        for body in ("Your $80 core refund is on the way", "Got your $200, thanks!",
                     "Your total came to $95, receipt attached"):
            self.assertFalse(text_approval.is_quote(body), body)
        for body in ("It'll be $450 for the front brakes", "Your total is $540.00 with a 50% deposit. Want us to go ahead?",
                     "Brakes all around come to $480. 50% deposit to order parts."):
            self.assertTrue(text_approval.is_quote(body), body)


class TaxTests(Base_):
    def test_no_tax_box_is_honored_everywhere(self):
        self.line("Customer's own battery fee", 500, kind="part", taxable=False)
        self.line("Pads", 100, kind="part")
        billable = [li for li in self.ro.line_items if li.billable]
        self.assertEqual(totals_for(billable)[2], 9.2)
        self.assertEqual(estimate_pdf.totals(self.ro)["recommended"]["tax"], 9.2)
        self.assertEqual(job_deposits.job_total(self.ro), 609.2)


class OldLinkTests(Base_):
    def test_link_closed_after_invoice_sent_or_pickup(self):
        self.line("Brakes", 800, approval="pending")
        self.assertFalse(sign.closed_for_approval(self.ro))
        self.db.add(Invoice(repair_order_id=1, subtotal=0, tax_rate=0.092, tax_amount=0, total=0, status="draft"))
        self.db.commit()
        self.db.refresh(self.ro)
        self.assertFalse(sign.closed_for_approval(self.ro))  # a draft still follows the lines
        self.ro.invoices[0].status = "sent"
        self.db.commit()
        self.assertTrue(sign.closed_for_approval(self.ro))
        self.ro.invoices[0].status = "void"
        self.ro.status = "delivered"
        self.db.commit()
        self.assertTrue(sign.closed_for_approval(self.ro))


if __name__ == "__main__":
    unittest.main()
