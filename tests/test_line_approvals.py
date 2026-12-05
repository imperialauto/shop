"""Customer approves or declines each estimate line. Made-up data, private database."""
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.dispatch_model import DispatchItem
from app.main import app
from app.models import Customer, Invoice, LineItem, RepairOrder, User, Vehicle

PASSWORD = "fixture-password-1"
SIGNATURE = "data:image/png;base64,iVBORw0KGgo="


class LineApprovalTests(unittest.TestCase):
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
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="crew", password_hash=hash_password(PASSWORD), role="tech"))
            customer = Customer(first_name="Pat", last_name="Sample", phone="+16025550100")
            db.add(customer)
            db.flush()
            vehicle = Vehicle(customer_id=customer.id, year=2016, make="Ford", model="Focus")
            db.add(vehicle)
            db.flush()
            order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="diagnosing", concern="Internal vendor margin note", public_token="made-up-token")
            db.add(order)
            db.flush()
            for description, kind, price in (("Front brakes", "labor", 349), ("Rear brakes", "labor", 349), ("Brake pads", "part", 100)):
                db.add(LineItem(repair_order_id=order.id, description=description, item_type=kind, quantity=1, unit_price=price))
            db.commit()
            self.job = order.id
        self.owner = TestClient(app, follow_redirects=False)
        self.owner.post("/login", data={"username": "owner", "password": PASSWORD})
        self.customer = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def lines(self):
        with self.Session() as db:
            return {li.description: li.approval for li in db.query(LineItem).all()}

    def ids(self):
        with self.Session() as db:
            return {li.description: li.id for li in db.query(LineItem).all()}

    def test_full_approval_flow(self):
        self.assertIn("asked=3", self.owner.post(f"/ro/{self.job}/request-approval").headers["location"])
        self.assertEqual(set(self.lines().values()), {"pending"})
        status = self.customer.get("/status/made-up-token").text
        self.assertIn("3 items to approve", status)
        self.assertIn("/sign/ro/made-up-token", status)
        self.assertNotIn("Internal vendor margin note", self.customer.get("/sign/ro/made-up-token").text)
        ids = self.ids()
        missing = self.customer.post("/sign/ro/made-up-token", data={"approved_by": "Pat", "signature_data": SIGNATURE,
                                                                     f"line_{ids['Front brakes']}": "approved"})
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(set(self.lines().values()), {"pending"})
        done = self.customer.post("/sign/ro/made-up-token", data={
            "approved_by": "Pat", "signature_data": SIGNATURE, f"line_{ids['Front brakes']}": "approved",
            f"line_{ids['Rear brakes']}": "declined", f"line_{ids['Brake pads']}": "approved"})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(self.lines(), {"Front brakes": "approved", "Rear brakes": "declined", "Brake pads": "approved"})
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, self.job).status, "approval_received")
            alert = db.query(DispatchItem).one()
            self.assertEqual((alert.category, alert.status), ("approval", "needs_owner"))
            self.assertIn("Approved 2 of 3 items, $449.00", alert.summary)
            self.assertIn("Rear brakes", alert.summary)
        self.owner.post(f"/invoices/create/{self.job}")
        with self.Session() as db:
            self.assertEqual(db.query(Invoice).one().subtotal, 449)

    def test_draft_lines_cannot_be_signed_or_seen(self):
        page = self.customer.get("/sign/ro/made-up-token")
        self.assertIn("No estimate is ready for approval.", page.text)
        self.assertNotIn("Authorize Work", page.text)
        self.assertNotIn("Front brakes", page.text)
        response = self.customer.post("/sign/ro/made-up-token", data={"signature_data": SIGNATURE})
        self.assertEqual(response.status_code, 422)
        with self.Session() as db:
            self.assertIsNone(db.get(RepairOrder, self.job).signed_at)

    def test_approval_pages_are_never_cached_or_indexed(self):
        page = self.customer.get("/sign/ro/made-up-token")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn("noindex", page.headers["x-robots-tag"])
        self.assertEqual(self.customer.get("/sign/ro/wrong-token").status_code, 404)

    def test_decisions_cannot_be_changed_by_resubmitting(self):
        self.owner.post(f"/ro/{self.job}/request-approval")
        ids = self.ids()
        form = {"approved_by": "Pat", "signature_data": SIGNATURE, **{f"line_{i}": "declined" for i in ids.values()}}
        self.customer.post("/sign/ro/made-up-token", data=form)
        self.customer.post("/sign/ro/made-up-token", data={**form, **{f"line_{i}": "approved" for i in ids.values()}})
        self.assertEqual(set(self.lines().values()), {"declined"})
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, self.job).status, "approval_received")
            self.assertEqual(db.query(DispatchItem).count(), 1)
        job = self.owner.get(f"/ro/{self.job}").text
        self.assertIn("Review declined work", job)
        self.assertNotIn("Approved. Start the work", job)

    def test_customer_cannot_open_or_sign_draft_invoice(self):
        token = "made-up-invoice-token"
        self.owner.post(f"/invoices/create/{self.job}")
        with self.Session() as db:
            db.get(RepairOrder, self.job).public_token = token
            invoice_id = db.query(Invoice).one().id
            db.commit()

        link = f"/sign/invoice/{invoice_id}?token={token}"
        self.assertNotIn("Review and sign Invoice", self.customer.get(f"/status/{token}").text)
        self.assertEqual(self.customer.get(link).status_code, 404)
        self.assertEqual(self.customer.post(link, data={"signature_data": SIGNATURE}).status_code, 404)
        with self.Session() as db:
            self.assertIsNone(db.get(Invoice, invoice_id).customer_signed_at)

        self.owner.post(f"/invoices/{invoice_id}/mark-sent")
        self.assertIn("Review and sign Invoice", self.customer.get(f"/status/{token}").text)
        self.assertEqual(self.customer.get(link).status_code, 200)
        with self.Session() as db:
            db.get(Invoice, invoice_id).status = "paid"
            db.commit()

        status = self.customer.get(f"/status/{token}").text
        self.assertIn("Download your receipt", status)
        self.assertIn("$0.00", status)  # marked paid: nothing left to owe
        receipt = self.customer.get(link).text
        self.assertIn("Paid receipt", receipt)
        self.assertNotIn("Sign &amp; Confirm Receipt", receipt)
        pdf = self.customer.get(f"/sign/invoice/{invoice_id}/receipt.pdf?token={token}")
        self.assertEqual(pdf.status_code, 200)
        self.assertIn(b"Marked paid by the shop", pdf.content)
        self.assertEqual(self.customer.post(link, data={"signature_data": SIGNATURE}).status_code, 303)

    def test_lines_never_sent_still_bill_as_before(self):
        self.owner.post(f"/invoices/create/{self.job}")
        with self.Session() as db:
            self.assertEqual(db.query(Invoice).one().subtotal, 798)

    def test_tech_cannot_send_for_approval(self):
        crew = TestClient(app, follow_redirects=False)
        crew.post("/login", data={"username": "crew", "password": PASSWORD})
        self.assertEqual(crew.post(f"/ro/{self.job}/request-approval").status_code, 403)
        self.assertEqual(set(self.lines().values()), {None})


    def editor_form(self, line_id):
        import re
        page = self.owner.get(f"/ro/{self.job}/edit-line-item/{line_id}")
        self.assertEqual(page.status_code, 200)
        revision = re.search(r'name="revision" value="([a-f0-9]+)"', page.text).group(1)
        return dict(description="Headlight inspection", item_type="labor",
                    quantity="0.5", unit_price="150", revision=revision)

    def test_edit_draft_line_preserves_identity_and_recalculates(self):
        line_id = self.ids()["Front brakes"]
        page = self.owner.get(f"/ro/{self.job}")
        self.assertIn(f'/ro/{self.job}/edit-line-item/{line_id}', page.text)
        data = self.editor_form(line_id)
        response = self.owner.post(f"/ro/{self.job}/edit-line-item/{line_id}", data=data)
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            li = db.get(LineItem, line_id)
            self.assertEqual((li.description, li.quantity, li.unit_price, li.total),
                             ("Headlight inspection", 0.5, 150, 75))
            self.assertIsNone(li.approval)
            self.assertEqual(db.query(LineItem).count(), 3)
        self.assertIn("$524.00", self.owner.get(f"/ro/{self.job}").text)
        self.assertEqual(self.owner.post(f"/ro/{self.job}/edit-line-item/{line_id}", data=data).status_code, 409)

    def test_edit_draft_on_previously_signed_job_preserves_signed_items(self):
        line_id = self.ids()["Front brakes"]
        approved_id = self.ids()["Rear brakes"]
        with self.Session() as db:
            db.get(LineItem, approved_id).approval = "approved"
            db.get(RepairOrder, self.job).signature_data = SIGNATURE
            db.commit()
        response = self.owner.post(f"/ro/{self.job}/edit-line-item/{line_id}", data=self.editor_form(line_id))
        self.assertEqual(response.status_code, 303)
        with self.Session() as db:
            self.assertEqual(db.get(LineItem, approved_id).approval, "approved")
            self.assertEqual(db.get(RepairOrder, self.job).signature_data, SIGNATURE)

    def test_edit_rejects_invalid_values_and_wrong_job(self):
        line_id = self.ids()["Front brakes"]
        data = self.editor_form(line_id)
        for changes in (dict(description=" "), dict(item_type="unknown"),
                        dict(quantity="0"), dict(quantity="-1"), dict(quantity="nan"),
                        dict(unit_price="-1"), dict(unit_price="inf"),
                        dict(quantity="1e308", unit_price="1e308")):
            with self.subTest(changes=changes):
                response = self.owner.post(f"/ro/{self.job}/edit-line-item/{line_id}",
                                           data={**data, **changes})
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.owner.post(f"/ro/{self.job + 100}/edit-line-item/{line_id}", data=data).status_code, 404)
        with self.Session() as db:
            self.assertEqual(db.get(LineItem, line_id).description, "Front brakes")

    def test_edit_rechecks_approval_and_invoice_after_page_open(self):
        line_id = self.ids()["Front brakes"]
        data = self.editor_form(line_id)
        for approval in ("pending", "approved", "declined"):
            with self.Session() as db:
                db.get(LineItem, line_id).approval = approval
                db.commit()
            # A sent line can be edited now (it goes back to the customer), but a form opened before the
            # customer answered is stale and must be reloaded first.
            self.assertEqual(self.owner.get(f"/ro/{self.job}/edit-line-item/{line_id}").status_code, 200)
            self.assertEqual(self.owner.post(f"/ro/{self.job}/edit-line-item/{line_id}", data=data).status_code, 409)
        with self.Session() as db:
            db.get(LineItem, line_id).approval = None
            db.add(Invoice(repair_order_id=self.job, subtotal=798, total=798, status="draft"))
            db.commit()
        self.assertEqual(self.owner.post(f"/ro/{self.job}/edit-line-item/{line_id}", data=data).status_code, 409)

    def test_edit_requires_office_access_and_respects_read_only(self):
        line_id = self.ids()["Front brakes"]
        data = self.editor_form(line_id)
        url = f"/ro/{self.job}/edit-line-item/{line_id}"
        self.assertEqual(self.customer.get(url).status_code, 302)
        self.assertEqual(self.customer.post(url, data=data).status_code, 302)
        crew = TestClient(app, follow_redirects=False)
        crew.post("/login", data={"username": "crew", "password": PASSWORD})
        self.assertEqual(crew.get(url).status_code, 403)
        self.assertEqual(crew.post(url, data=data).status_code, 403)
        app.state.read_only = True
        self.assertGreaterEqual(self.owner.post(url, data=data).status_code, 400)


if __name__ == "__main__":
    unittest.main()
