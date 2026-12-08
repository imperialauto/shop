"""Discounts that depend on the customer's answer to a job (found Dec 6 on a customer link: "Approved so far"
counted the discounts of jobs still waiting on the customer). A discount inside a job counts once that job is
approved; one that says "if you approve all of / any of ..." counts once those jobs are. Made-up data only;
nothing texts anyone."""
import re
import shutil
import subprocess
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import customer_estimate, customer_links, discount_conditions, estimate_pdf
from app.database import Base, get_db
from app.main import app
from app.models import Customer, LineItem, RepairOrder, Vehicle

SIGNATURE = "data:image/png;base64,iVBORw0KGgo="
TOKEN = "cond-disc-token-1234"
LINES = (
    # description, type, price, approval, taxable
    ("[Air ride delete] Coil spring conversion kit", "part", 500.0, "pending", True),
    ("[Air ride delete] Labor: install rear coil springs", "labor", 120.0, "pending", False),
    ("[Air ride delete] Labor discount: overlap", "discount", -75.0, "approved", False),
    ("[Oil pan gasket] Labor: replace oil pan gasket", "labor", 315.0, "pending", False),
    ("[Oil pan gasket] Labor discount: front end apart", "discount", -45.0, "approved", False),
    ("[Shift cable] Labor: replace shift cable", "labor", 165.0, "pending", False),
    ("[Front wheel bearings] Hub and bearing", "part", 240.0, "approved", True),
    ("[Front wheel bearings] Labor: replace hubs", "labor", 285.0, "approved", False),
    ("[Front wheel bearings] Labor discount if you approve any of: Air ride delete, Oil pan gasket, Shift cable",
     "discount", -135.0, "approved", False),
    ("Bundle discount if you approve all of: Air ride delete, Oil pan gasket, Shift cable", "discount", -100.0,
     "approved", False),
    ("Inspection credit", "discount", -75.0, "approved", False),
)


class _Job(unittest.TestCase):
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
            c = Customer(first_name="Casey", last_name="Sample", phone="+16025550100")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2005, make="Cadillac", model="Escalade")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="waiting_approval", public_token=TOKEN)
            db.add(ro)
            db.flush()
            for desc, kind, price, approval, taxable in LINES:
                db.add(LineItem(repair_order_id=ro.id, description=desc, item_type=kind, quantity=1,
                                unit_price=price, approval=approval, taxable=taxable,
                                approval_source="shop" if kind == "discount" else None))
            db.commit()
            self.ro_id = ro.id
        self.client = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def ro(self, db):
        return db.get(RepairOrder, self.ro_id)

    def ids(self):
        with self.Session() as db:
            return {li.description: li.id for li in self.ro(db).line_items}

    def approvals(self):
        with self.Session() as db:
            return {li.description: li.approval for li in self.ro(db).line_items}

    def sign(self, **jobs):
        ids = self.ids()
        first = {"air": "[Air ride delete] Coil spring conversion kit",
                 "oil": "[Oil pan gasket] Labor: replace oil pan gasket",
                 "cable": "[Shift cable] Labor: replace shift cable"}
        data = {"approved_by": "Pat", "signature_data": SIGNATURE}
        for name, answer in jobs.items():
            data[f"job_{ids[first[name]]}"] = answer
        return self.client.post(f"/sign/ro/{TOKEN}", data=data)


class ApprovedSoFarTests(_Job):
    def test_waiting_jobs_discounts_are_not_approved_yet(self):
        with self.Session() as db:
            est = customer_estimate.summary(self.ro(db))
            total = estimate_pdf.totals(self.ro(db))["recommended"]["total"]
        # Approved now: bearings 240 + 285 + tax on 240 (22.08) - inspection credit 75 = 472.08.
        self.assertEqual(est["approved_total"], 472.08)
        # Waiting adds the three jobs with their discounts, the bundle and the bearing discount.
        self.assertEqual(est["to_answer_total"], round(500 + 120 + 315 + 165 + 46.0 - 75 - 45 - 135 - 100, 2))
        # The two halves still make the bill's total when everything is approved.
        self.assertAlmostEqual(est["approved_total"] + est["to_answer_total"], total, places=2)

    def test_customer_link_split(self):
        with self.Session() as db:
            b = customer_links.bill(self.ro(db))
        self.assertEqual(b["approved_total"], 472.08)

    def test_states(self):
        with self.Session() as db:
            ro = self.ro(db)
            by = {li.description: discount_conditions.state(li, ro) for li in ro.line_items
                  if li.item_type == "discount"}
        self.assertEqual(by["Inspection credit"], "met")
        self.assertTrue(all(v == "waiting" for k, v in by.items() if k != "Inspection credit"))


class AnswerTests(_Job):
    def test_declining_one_job_keeps_the_bearing_discount_and_drops_the_bundle(self):
        self.assertEqual(self.sign(air="declined", oil="approved", cable="approved").status_code, 200)
        got = self.approvals()
        self.assertEqual(got["[Air ride delete] Labor discount: overlap"], "declined")
        self.assertEqual(got["[Oil pan gasket] Labor discount: front end apart"], "approved")
        self.assertEqual(got["Bundle discount if you approve all of: Air ride delete, Oil pan gasket, Shift cable"],
                         "declined")
        self.assertEqual(got["[Front wheel bearings] Labor discount if you approve any of: Air ride delete, "
                             "Oil pan gasket, Shift cable"], "approved")
        self.assertEqual(got["Inspection credit"], "approved")
        with self.Session() as db:
            total = estimate_pdf.totals(self.ro(db))["recommended"]["total"]
        # Bearings 525 + 22.08 tax, oil pan 315 - 45, cable 165, bearing discount -135, credit -75.
        self.assertEqual(total, round(525 + 22.08 + 315 - 45 + 165 - 135 - 75, 2))

    def test_declining_all_three_drops_their_discounts(self):
        self.sign(air="declined", oil="declined", cable="declined")
        got = self.approvals()
        self.assertTrue(all(got[d] == "declined" for d, kind, *_ in LINES
                            if kind == "discount" and d != "Inspection credit"))
        self.assertEqual(got["Inspection credit"], "approved")

    def test_approving_all_keeps_every_discount(self):
        self.sign(air="approved", oil="approved", cable="approved")
        got = self.approvals()
        self.assertTrue(all(got[d] == "approved" for d, kind, *_ in LINES if kind == "discount"))


class SignPageTests(_Job):
    def test_running_total_counts_conditional_discounts_from_the_choices(self):
        page = self.client.get(f"/sign/ro/{TOKEN}").text
        # Fixed part: bearings 525 and the inspection credit; the job discounts wait on the choices.
        self.assertIn("var fixed = 450.00", page)
        self.assertIn('"mode": "any"', page)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_jobs_to_answer_come_first_with_their_own_discounts_off_the_heading(self):
        page = self.client.get(f"/sign/ro/{TOKEN}").text
        # Air ride delete: 500 + 120 - 75 own discount = 545.00, the same amount the customer link shows.
        self.assertIn("$545.00", page)
        self.assertNotIn("$620.00", page)
        air, shift = page.index('data-job="Air ride delete"'), page.index('data-job="Shift cable"')
        bundle, approved = page.index("Bundle discount if you approve all of"), page.index("Already approved")
        bearings = page.index('data-job="Front wheel bearings"')
        inspection = page.index("Inspection credit")
        self.assertLess(air, shift)
        self.assertLess(shift, bundle)
        self.assertLess(bundle, approved)
        self.assertLess(approved, bearings)
        self.assertLess(approved, inspection)

    def test_page_script_parses(self):
        page = self.client.get(f"/sign/ro/{TOKEN}").text
        for js in re.findall(r"<script>(.*?)</script>", page, re.S):
            out = subprocess.run(["node", "--check", "-"], input=js, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)


class RemoveTests(_Job):
    def test_removing_an_unseen_shop_discount_is_not_listed_as_removed(self):
        from datetime import datetime, timedelta, timezone
        from app import line_changes
        with self.Session() as db:
            ro = self.ro(db)
            answered = datetime.now(timezone.utc) - timedelta(hours=2)
            for li in ro.line_items:
                if li.description.startswith("[Front wheel bearings] Hub"):
                    li.approval_source, li.decided_at = "customer", answered
                if li.item_type == "discount":
                    li.decided_at = datetime.now(timezone.utc)
            db.commit()
            bundle = next(li for li in ro.line_items if li.description.startswith("Bundle"))
            line_changes.remove_sent(db, bundle, "test")
            db.commit()
            self.assertEqual(line_changes._removed(self.ro(db)), [])


if __name__ == "__main__":
    unittest.main()
