"""Customer links: one private page per job with the bill, ways to pay, what we found, photos and next work.

These check outcomes, not clicks: the page's total, paid and balance match the job page and get_job to the cent,
each photo sits under the finding or line it shows, other people's photos never show, an expired or unknown link
opens nothing, and the assistant's tools hand back the right link and save photos without texting anyone.
Made-up data, private database. Nothing texts or emails anyone."""
import base64
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import text

from test_agent_api import ALL, _Setup

from app import customer_links, estimate_pdf, security_controls
from app.agent_keys import AgentAction
from app.dispatch_model import DispatchItem
from app.models import (Communication, Customer, Invoice, JobDeposit, LineItem, Payment, RepairOrder,
                        RoAttachment, RoInspectionItem, Vehicle)

TOKEN = "coy-like-token-" + "x" * 30
OTHER = "someone-else-token-" + "y" * 30
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def money(page, attr):
    found = re.search(rf'{attr}="([\d.]+)"', page)
    return float(found.group(1)) if found else None


class _Job(_Setup):
    """A job shaped like Coy's Q5 (job 25): oil change and inspection done, $18.80 off, pan gasket recommended."""

    def setUp(self):
        super().setUp()
        with self.Session() as db:
            db.add(Customer(id=1, first_name="Coy", last_name="Sample", phone="(602) 555-0100"))
            db.add(Vehicle(id=1, customer_id=1, year=2014, make="Audi", model="Q5"))
            db.add(RepairOrder(id=25, customer_id=1, vehicle_id=1, status="complete", public_token=TOKEN))
            db.add(Customer(id=2, first_name="Sam", last_name="Other", phone="(602) 555-0101"))
            db.add(Vehicle(id=2, customer_id=2, year=2010, make="Ford", model="F-150"))
            db.add(RepairOrder(id=26, customer_id=2, vehicle_id=2, status="in_progress", public_token=OTHER))
            db.add_all([
                LineItem(id=1, repair_order_id=25, description="Oil change, synthetic", item_type="labor",
                         quantity=1, unit_price=79.99, approval="approved"),
                LineItem(id=2, repair_order_id=25, description="Pre-purchase inspection", item_type="labor",
                         quantity=1, unit_price=158.81, approval="approved"),
                LineItem(id=3, repair_order_id=25, description="Discount", item_type="discount",
                         quantity=1, unit_price=-18.80, taxable=False),
                # Recommended next: $591.74 labor + $69.46 part (+ 9.2% tax = $6.39) = $667.59 with tax.
                LineItem(id=4, repair_order_id=25, description="OPTIONAL: Oil pan gasket, labor", item_type="labor",
                         quantity=1, unit_price=591.74, approval="pending"),
                LineItem(id=5, repair_order_id=25, description="OPTIONAL: Oil pan gasket", item_type="part",
                         quantity=1, unit_price=69.46, approval="pending"),
                LineItem(id=6, repair_order_id=25, description="OPTIONAL: Cabin filter", item_type="part",
                         quantity=1, unit_price=30, approval="declined"),
                LineItem(id=7, repair_order_id=26, description="Brake job", item_type="labor", quantity=1,
                         unit_price=400, approval="approved"),
            ])
            db.add_all([
                RoInspectionItem(repair_order_id=25, area="Fluids and leaks", condition="now",
                                 note="Oil pan gasket leaking", recorded_by="owner"),
                RoInspectionItem(repair_order_id=25, area="Tires and tread", condition="good", recorded_by="owner"),
            ])
            db.commit()
        self.owner = self.sign_in("owner")
        self.public = self.anon()

    def anon(self):
        from fastapi.testclient import TestClient
        from app.main import app
        return TestClient(app, follow_redirects=False)

    def photo(self, ro_id, name, line_id=None, visibility="customer", data=PNG, kind="image/png"):
        with self.Session() as db:
            att = RoAttachment(repair_order_id=ro_id, line_item_id=line_id, filename=name, content_type=kind,
                               size=len(data), data=data, visibility=visibility, uploaded_by="owner")
            db.add(att)
            db.commit()
            return att.id

    def page(self, client=None, token=TOKEN):
        r = (client or self.public).get(f"/status/{token}")
        self.assertEqual(r.status_code, 200, r.text[:300])
        return r.text


class PageAddsUp(_Job):
    EXPECTED_TOTAL = round(79.99 + 158.81 - 18.80, 2)  # 220.00: all labor, no parts, so no tax

    def test_total_matches_the_job_page_and_get_job(self):
        page = self.page()
        self.assertEqual(money(page, "data-total"), self.EXPECTED_TOTAL)
        with self.Session() as db:
            ro = db.get(RepairOrder, 25)
            from app import money_rules
            billable = [li for li in ro.line_items if li.billable]  # what the job page's subtotal counts
            self.assertEqual(round(sum(li.total for li in billable) + money_rules.tax_on(billable), 2),
                             self.EXPECTED_TOTAL)
            self.assertEqual(estimate_pdf.totals(ro)["recommended"]["total"], self.EXPECTED_TOTAL)  # get_job
        self.assertEqual(money(page, "data-balance"), 220.00)
        self.assertIn("Hi Coy, here", page)
        self.assertIn("Ready for pickup", page)

    def test_recommended_work_is_priced_with_tax_and_not_in_the_bill(self):
        page = self.page()
        self.assertEqual(money(page, "data-recommended"), round(591.74 + 69.46 + round(69.46 * 0.092, 2), 2))
        self.assertIn("Oil pan gasket, labor", page)
        self.assertNotIn("OPTIONAL:", page)            # the shop's prefix stays shop-side
        self.assertNotIn("Cabin filter", page)         # declined: never shown as recommended
        self.assertIn("Pick what you want done", page)  # still waiting on them, so it points to the approval page

    def test_a_deposit_comes_off_the_balance(self):
        with self.Session() as db:
            db.add(JobDeposit(repair_order_id=25, amount=100, method="zelle", recorded_by="owner"))
            db.commit()
        page = self.page()
        self.assertEqual(money(page, "data-total"), 220.00)
        self.assertEqual(money(page, "data-paid"), 100.00)
        self.assertEqual(money(page, "data-balance"), 120.00)

    def test_with_an_invoice_the_invoice_decides_and_paid_in_full_says_so(self):
        with self.Session() as db:
            inv = Invoice(repair_order_id=25, subtotal=220, tax_rate=0.092, tax_amount=0, total=220, status="sent")
            db.add(inv)
            db.flush()
            db.add(Payment(invoice_id=inv.id, amount=220, method="zelle"))
            db.commit()
        page = self.page()
        self.assertEqual(money(page, "data-balance"), 0.0)
        self.assertIn("Paid in full", page)
        self.assertNotIn('id="pay"', page)  # nothing to pay, so no pay section

    def test_pay_section_shows_zelle_and_the_job_number(self):
        page = self.page()
        self.assertIn('id="pay"', page)
        self.assertIn("jaelan@imperialautocarellc.com", page)
        self.assertIn('"RO 25"', page)
        self.assertNotIn("Snap", page)  # off unless the office turns it on

    def test_pdf_is_an_invoice_with_the_same_balance(self):
        r = self.public.get(f"/status/{TOKEN}/bill.pdf")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "application/pdf")
        self.assertIn("Invoice_RO25", r.headers["content-disposition"])
        with self.Session() as db:
            ro = db.get(RepairOrder, 25)
            bill = customer_links.bill(ro)
            self.assertEqual((bill["total"], bill["balance"]), (220.00, 220.00))

    def test_an_open_estimate_is_called_an_estimate(self):
        with self.Session() as db:
            db.get(RepairOrder, 26).status = "waiting_approval"
            db.get(LineItem, 7).approval = "pending"
            db.commit()
        page = self.page(token=OTHER)
        self.assertIn("Your estimate", page)
        self.assertNotIn("Balance due", page)
        self.assertIn("Review &amp; approve", page)


class PhotosLandInTheRightPlace(_Job):
    def test_photos_sit_under_their_finding_or_line_and_shop_only_photos_stay_hidden(self):
        leak = self.photo(25, "leak.png")
        filter_pic = self.photo(25, "pan.png", line_id=4)
        general = self.photo(25, "dash.png")
        private = self.photo(25, "shop-only.png", visibility="internal")
        theirs = self.photo(26, "other-car.png")
        r = self.owner.post("/ro/25/customer-link", data={
            **{f"show_{k}": "on" for k, (_l, d) in customer_links.SHOWS.items() if d},
            "top_note": "Ready today, open until 6.", "pay_link": "",
            f"caption_{leak}": "Oil seeping at the pan", f"area_{leak}": "Fluids and leaks",
            f"caption_{filter_pic}": "", f"area_{filter_pic}": "",
            f"caption_{general}": "Service reminder reset", f"area_{general}": ""})
        self.assertEqual(r.status_code, 303)
        self.assertIn("link=saved", r.headers["location"])
        page = self.page()
        findings = page[page.index('id="findings"'):page.index('id="recommended"')]
        self.assertIn(f"/files/{leak}", findings)
        self.assertIn("Oil seeping at the pan", findings)
        leak_row = findings[findings.index('data-area="Fluids and leaks"'):findings.index('data-area="Tires and tread"')]
        self.assertIn(f"/files/{leak}", leak_row)  # under the leak finding, not under tires
        recommended = page[page.index('id="recommended"'):page.index('id="photos"')]
        self.assertIn(f"/files/{filter_pic}", recommended)
        rest = page[page.index('id="photos"'):]
        self.assertIn(f"/files/{general}", rest)
        self.assertIn("Service reminder reset", rest)
        self.assertIn("Ready today, open until 6.", page)
        for hidden in (private, theirs):
            self.assertNotIn(f"/files/{hidden}", page)
            self.assertEqual(self.public.get(f"/status/{TOKEN}/files/{hidden}").status_code, 404)

    def test_the_only_script_comes_after_everything_the_customer_reads(self):
        # An inline script waits for the stylesheets, and the browser shows nothing after it until then
        # (found Dec 5: the website booking check saw the page stop at the status pill).
        html = self.public.get(f"/status/{TOKEN}").text
        self.assertGreater(html.index("<script"), html.index("Reference"))
        self.assertGreater(html.index("<script"), html.index("Questions? Text or call us"))

    def test_switches_hide_sections(self):
        self.photo(25, "leak.png")
        r = self.owner.post("/ro/25/customer-link", data={"show_bill": "on", "show_pay": "on"})
        self.assertEqual(r.status_code, 303)
        page = self.page()
        self.assertIn('id="bill"', page)
        for gone in ('id="findings"', 'id="recommended"', 'id="photos"', "/bill.pdf"):
            self.assertNotIn(gone, page)
        self.assertEqual(self.public.get(f"/status/{TOKEN}/bill.pdf").status_code, 404)

    def test_card_link_must_be_quickbooks(self):
        r = self.owner.post("/ro/25/customer-link", data={"show_bill": "on", "show_pay": "on",
                                                           "pay_link": "https://evil.example.com/pay"})
        self.assertIn("bad-pay-link", r.headers["location"])
        self.assertNotIn("evil.example.com", self.page())
        r = self.owner.post("/ro/25/customer-link", data={"show_bill": "on", "show_pay": "on",
                                                           "pay_link": "https://connect.intuit.com/pay/abc"})
        self.assertIn("link=saved", r.headers["location"])
        self.assertIn('href="https://connect.intuit.com/pay/abc"', self.page())

    def test_techs_cannot_change_what_the_customer_sees(self):
        with self.Session() as db:
            from app.auth import hash_password
            from app.models import User
            from test_agent_api import PASSWORD
            db.add(User(id=9, username="crew", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()
        tech = self.sign_in("crew")
        self.assertEqual(tech.post("/ro/25/customer-link", data={"show_tech_notes": "on"}).status_code, 403)
        self.assertEqual(tech.post("/ro/25/customer-link/new").status_code, 403)
        self.assertNotIn("Customer link", tech.get("/ro/25").text)


class LinkItself(_Job):
    def test_opened_counts_customers_not_staff(self):
        self.page(self.owner)
        with self.Session() as db:
            self.assertIsNone(db.get(customer_links.CustomerLink, 25))
        self.page()
        self.page()
        with self.Session() as db:
            row = db.get(customer_links.CustomerLink, 25)
            self.assertEqual(row.open_count, 2)
            self.assertIsNotNone(row.first_opened_at)
        job = self.owner.get("/ro/25").text
        self.assertIn("Customer link", job)
        self.assertIn("(2 times)", job)
        self.assertIn("https://imperialautophx.com/status/" + TOKEN, job)

    def test_new_link_stops_the_old_one(self):
        r = self.owner.post("/ro/25/customer-link/new")
        self.assertIn("link=new", r.headers["location"])
        self.assertEqual(self.public.get(f"/status/{TOKEN}").status_code, 404)
        self.assertEqual(self.public.get(f"/sign/ro/{TOKEN}").status_code in (404, 302, 303), True)
        with self.Session() as db:
            new = db.get(RepairOrder, 25).public_token
        self.assertNotEqual(new, TOKEN)
        self.assertEqual(self.public.get(f"/status/{new}").status_code, 200)

    def test_unknown_and_expired_links_open_nothing(self):
        self.assertEqual(self.public.get("/status/not-a-real-token").status_code, 404)
        self.assertEqual(self.public.get("/status/not-a-real-token/bill.pdf").status_code, 404)
        with self.Session() as db:
            ro = db.get(RepairOrder, 25)
            ro.status = "delivered"
            ro.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=200)
            db.commit()
        real = security_controls.value
        with patch.object(security_controls, "value",
                          lambda key: 90 if key == "status_link_days_after_pickup" else real(key)):
            self.assertEqual(self.public.get(f"/status/{TOKEN}").status_code, 404)
            self.assertEqual(self.public.get(f"/status/{TOKEN}/bill.pdf").status_code, 404)

    def test_page_works_before_the_database_update(self):
        with self.engine.begin() as conn:
            conn.execute(text("DROP TABLE customer_links"))
        customer_links._table_ready.clear()
        page = self.page()
        self.assertEqual(money(page, "data-total"), 220.00)  # defaults show
        job = self.owner.get("/ro/25").text
        self.assertIn("after the database update", job)
        self.assertIn("needs-update", self.owner.post("/ro/25/customer-link", data={}).headers["location"])

    def test_nothing_is_texted(self):
        self.page()
        self.owner.post("/ro/25/customer-link", data={"show_bill": "on"})
        self.owner.post("/ro/25/customer-link/new")
        with self.Session() as db:
            self.assertEqual(db.query(DispatchItem).count(), 0)
            self.assertEqual(db.query(Communication).count(), 0)


class AssistantTools(_Job):
    def rpc(self, headers, name, arguments):
        r = self.client.post("/internal/agent/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        return r.json()["result"]

    def test_get_customer_link_returns_the_right_job_and_money(self):
        _, headers = self.issue(ALL)
        out = self.rpc(headers, "get_customer_link", {"job_id": 25})
        self.assertFalse(out["isError"], out)
        data = json.loads(out["content"][0]["text"])
        self.assertEqual(data["url"], "https://imperialautophx.com/status/" + TOKEN)
        self.assertEqual((data["total"], data["paid"], data["balance"]), (220.0, 0, 220.0))
        self.assertEqual(data["recommended_total"], 667.59)
        self.assertIn("Nothing was sent", data["note"])

    def test_get_customer_link_makes_one_when_missing(self):
        with self.Session() as db:
            db.get(RepairOrder, 26).public_token = None
            db.commit()
        _, headers = self.issue(ALL)
        data = json.loads(self.rpc(headers, "get_customer_link", {"job_id": 26})["content"][0]["text"])
        with self.Session() as db:
            token = db.get(RepairOrder, 26).public_token
            self.assertTrue(token)
            self.assertEqual([a.action for a in db.query(AgentAction).all()], ["customer_link.make"])
        self.assertTrue(data["url"].endswith(token))

    def test_add_job_photo_lands_under_the_finding_with_its_caption(self):
        _, headers = self.issue(ALL)
        out = self.rpc(headers, "add_job_photo", {
            "job_id": 25, "image_base64": base64.b64encode(JPG).decode(), "caption": "Leak at the pan",
            "finding": "fluids and leaks", "show_customer": True})
        self.assertFalse(out["isError"], out)
        photo_id = json.loads(out["content"][0]["text"])["photo_id"]
        page = self.page()
        findings = page[page.index('id="findings"'):]
        self.assertIn(f"/files/{photo_id}", findings)
        self.assertIn("Leak at the pan", findings)
        with self.Session() as db:
            att = db.get(RoAttachment, photo_id)
            self.assertEqual((att.content_type, att.visibility), ("image/jpeg", "customer"))
            self.assertTrue(att.uploaded_by.startswith("assistant:"))

    def test_add_job_photo_is_shop_only_unless_told_and_refuses_bad_input(self):
        _, headers = self.issue(ALL)
        out = self.rpc(headers, "add_job_photo", {"job_id": 25, "image_base64": base64.b64encode(PNG).decode()})
        photo_id = json.loads(out["content"][0]["text"])["photo_id"]
        self.assertNotIn(f"/files/{photo_id}", self.page())
        for bad in ({"image_base64": base64.b64encode(b"not an image at all").decode()},
                    {"image_base64": base64.b64encode(PNG).decode(), "line_id": 7},           # someone else's line
                    {"image_base64": base64.b64encode(PNG).decode(), "finding": "Brakes"}):   # not on this job
            self.assertTrue(self.rpc(headers, "add_job_photo", {"job_id": 25, **bad})["isError"], bad)

    def test_tools_need_the_estimates_write_scope(self):
        _, headers = self.issue(["estimates:read"])
        self.assertTrue(self.rpc(headers, "get_customer_link", {"job_id": 25})["isError"])
        self.assertTrue(self.rpc(headers, "add_job_photo", {
            "job_id": 25, "image_base64": base64.b64encode(PNG).decode()})["isError"])


if __name__ == "__main__":
    unittest.main()
