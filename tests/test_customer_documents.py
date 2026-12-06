"""A findings and options PDF on a job shows on that customer's own link, and nowhere else.
Made-up data, private database; nothing texts or emails anyone."""
import re
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, LineItem, RepairOrder, RoAttachment, User, Vehicle

PASSWORD = "fixture-password-1"
PDF = b"%PDF-1.4\n% made-up findings and options\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
OTHER_PDF = b"%PDF-1.4\n% someone else's report\n%%EOF\n"
PHOTO = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def total_on(page):
    found = re.search(r'id="approved-total">\$([\d,]+\.\d\d)<', page)
    return found.group(1) if found else None


class CustomerDocuments(unittest.TestCase):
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
            jobs = {}
            for name, token, status in (("Pat", "rv-job-token", "diagnosing"), ("Sam", "other-job-token", "diagnosing")):
                customer = Customer(first_name=name, last_name="Sample", phone="+16025550100")
                db.add(customer)
                db.flush()
                vehicle = Vehicle(customer_id=customer.id, year=2001, make="Damon", model="Motorhome")
                db.add(vehicle)
                db.flush()
                ro = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status=status, public_token=token)
                db.add(ro)
                db.flush()
                jobs[name] = ro.id
            # Pat's job has an estimate out: $175 labor pending, $41.33 part pending (taxed 9.2% = $3.80).
            db.add(LineItem(repair_order_id=jobs["Pat"], description="Replace ignition switch", item_type="labor",
                            quantity=1, unit_price=175, approval="pending"))
            db.add(LineItem(repair_order_id=jobs["Pat"], description="Ignition switch", item_type="part",
                            quantity=1, unit_price=41.33, approval="pending"))
            db.commit()
            self.pat, self.sam = jobs["Pat"], jobs["Sam"]
        self.owner = TestClient(app, follow_redirects=False)
        self.owner.post("/login", data={"username": "owner", "password": PASSWORD})
        self.tech = TestClient(app, follow_redirects=False)
        self.tech.post("/login", data={"username": "crew", "password": PASSWORD})
        self.public = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def upload(self, job, name, data, kind="application/pdf", customer=True, client=None):
        form = {"visibility": "customer"} if customer else {}
        r = (client or self.owner).post(f"/ro/{job}/attachments", data=form, files={"files": (name, data, kind)})
        self.assertEqual(r.status_code, 303, r.text[:200])
        self.assertNotIn("upload=failed", r.headers["location"])
        with self.Session() as db:
            return db.query(RoAttachment).filter(RoAttachment.filename == name).one().id

    def test_findings_pdf_shows_on_that_customers_link_only(self):
        before = self.public.get("/sign/ro/rv-job-token").text
        doc = self.upload(self.pat, "RV_Findings_and_Options_2026-11-30.pdf", PDF)
        other = self.upload(self.sam, "Someone_Else_Report.pdf", OTHER_PDF)

        for path in ("/sign/ro/rv-job-token", "/status/rv-job-token"):
            page = self.public.get(path).text
            self.assertIn('id="shop-documents"', page, path)
            self.assertIn("Findings and options", page, path)
            self.assertIn("RV Findings and Options 2026-11-30", page, path)  # readable name, no .pdf
            self.assertIn(f'href="/status/rv-job-token/files/{doc}"', page, path)
            self.assertIn(f'href="/status/rv-job-token/files/{doc}?download=1"', page, path)
            self.assertNotIn("Someone Else Report", page, path)
            self.assertNotIn(f"/files/{other}", page, path)
            self.assertNotIn("PDF · tap to open", page, path)  # not buried in the photo grid any more
        sam_page = self.public.get("/status/other-job-token").text
        self.assertNotIn("RV Findings", sam_page)
        self.assertNotIn(f"/files/{doc}", sam_page)

        # The estimate on the approval page is the same with the report attached: $175 + $41.33 + $3.80 tax.
        after = self.public.get("/sign/ro/rv-job-token").text
        self.assertEqual(total_on(before), "220.13")
        self.assertEqual(total_on(after), "220.13")

    def test_the_file_opens_and_downloads_and_is_the_same_file(self):
        doc = self.upload(self.pat, "RV_Findings.pdf", PDF)
        view = self.public.get(f"/status/rv-job-token/files/{doc}")
        self.assertEqual(view.status_code, 200)
        self.assertEqual(view.headers["content-type"], "application/pdf")
        self.assertTrue(view.headers["content-disposition"].startswith("inline"))
        self.assertEqual(view.content, PDF)
        save = self.public.get(f"/status/rv-job-token/files/{doc}?download=1")
        self.assertTrue(save.headers["content-disposition"].startswith("attachment"))
        self.assertIn("RV_Findings.pdf", save.headers["content-disposition"])
        self.assertEqual(save.content, PDF)
        self.assertIn("no-store", view.headers.get("cache-control", ""))

    def test_another_customers_link_cant_reach_it(self):
        doc = self.upload(self.pat, "RV_Findings.pdf", PDF)
        self.assertEqual(self.public.get(f"/status/other-job-token/files/{doc}").status_code, 404)
        self.assertEqual(self.public.get(f"/status/other-job-token/files/{doc}?download=1").status_code, 404)
        self.assertEqual(self.public.get(f"/status/made-up-guess/files/{doc}").status_code, 404)
        self.assertEqual(self.public.get(f"/ro/{self.pat}/attachments/{doc}").status_code, 302)  # staff copy needs sign-in

    def test_shop_only_pdf_stays_hidden(self):
        hidden = self.upload(self.pat, "Internal_Notes.pdf", PDF, customer=False)
        self.assertNotIn("Internal Notes", self.public.get("/sign/ro/rv-job-token").text)
        self.assertNotIn('id="shop-documents"', self.public.get("/status/rv-job-token").text)
        self.assertEqual(self.public.get(f"/status/rv-job-token/files/{hidden}").status_code, 404)
        # A tech's upload stays shop only until the office shows it.
        tech_doc = self.upload(self.pat, "Tech_Findings.pdf", PDF, client=self.tech)
        self.assertEqual(self.public.get(f"/status/rv-job-token/files/{tech_doc}").status_code, 404)
        r = self.owner.post(f"/ro/{self.pat}/attachments/{tech_doc}/visibility", data={"visibility": "customer"})
        self.assertEqual(r.status_code, 303)
        self.assertIn("Tech Findings", self.public.get("/status/rv-job-token").text)

    def test_report_shows_even_with_no_estimate_waiting(self):
        """Sam's job has no lines out for approval, but the report still shows on the approval link."""
        self.upload(self.sam, "Findings_and_Options.pdf", PDF)
        page = self.public.get("/sign/ro/other-job-token").text
        self.assertIn('id="shop-documents"', page)
        self.assertIn("No estimate is ready for approval.", page)

    def test_photos_still_show_as_photos(self):
        photo = self.upload(self.pat, "switch.png", PHOTO, kind="image/png")
        self.upload(self.pat, "RV_Findings.pdf", PDF)
        page = self.public.get("/sign/ro/rv-job-token").text
        self.assertIn(f'src="/status/rv-job-token/files/{photo}"', page)
        self.assertIn('id="inspection-photos"', page)

    def test_job_page_offers_pdf_and_its_switch_is_not_squashed(self):
        page = self.owner.get(f"/ro/{self.pat}").text
        self.assertIn("Add photos, videos or PDF", page)
        self.assertNotRegex(page, r'name="visibility" value="customer"[^>]*style="[^"]*width')


if __name__ == "__main__":
    unittest.main()
