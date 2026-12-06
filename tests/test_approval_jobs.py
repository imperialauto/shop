"""Jobs on the customer's approval page: "[Job name] ..." lines are approved or declined as one job,
so a customer can't approve a job's parts and decline its labor. Made-up data only."""
import re
from datetime import datetime
import shutil
import subprocess
import unittest

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import approval_jobs
from app.database import Base, get_db
from app.main import app
from app.models import Customer, JobDeposit, LineItem, RepairOrder, Vehicle

SIGNATURE = "data:image/png;base64,iVBORw0KGgo="
TOKEN = "jobs-token-12345678"
LINES = (
    # description, type, price, approval
    ("[Front end] Control arm kit", "part", 400, "approved"),
    ("[Front end] Labor: replace control arms", "labor", 390, "pending"),
    ("[Air ride delete] Coil spring conversion kit", "part", 500, "pending"),
    ("[Air ride delete] Labor: install rear coil springs", "labor", 120, "pending"),
    ("[Air ride delete] Shocks and springs replace the air ride", "misc", 0, "pending"),
    ("[ Oil pan gasket ] Oil pan gasket", "part", 50, "pending"),
    ("[Oil pan gasket] Labor: replace oil pan gasket", "labor", 540, "pending"),
    ("Wiper blades", "part", 30, "pending"),
)


class ApprovalJobTests(unittest.TestCase):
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
            c = Customer(first_name="Pat", last_name="Sample", phone="+16025550100")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2005, make="Cadillac", model="Escalade")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="waiting_approval", public_token=TOKEN)
            db.add(ro)
            db.flush()
            for d, t, p, a in LINES:
                db.add(LineItem(repair_order_id=ro.id, description=d, item_type=t, quantity=1, unit_price=p, approval=a))
            db.commit()
            self.ro_id = ro.id
        self.customer = TestClient(app, follow_redirects=False)

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def ids(self):
        with self.Session() as db:
            return {li.description: li.id for li in db.query(LineItem).filter_by(repair_order_id=self.ro_id)}

    def approvals(self):
        with self.Session() as db:
            return {li.description: li.approval for li in db.query(LineItem).filter_by(repair_order_id=self.ro_id)}

    def key(self, description):
        return self.ids()[description]

    def form(self, **answers):
        data = {"approved_by": "Pat", "signature_data": SIGNATURE}
        data.update(answers)
        return data

    def test_page_shows_each_job_once_with_one_choice(self):
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        self.assertIn("Approve or decline each job", page)
        self.assertIn("you approve or decline the whole job", page)
        for job in ("Front end", "Air ride delete", "Oil pan gasket"):
            self.assertEqual(page.count(f'data-job="{job}"'), 1)
        self.assertNotIn("[Air ride delete]", page)  # the job name is the heading, not repeated on each line
        self.assertIn("Coil spring conversion kit", page)
        self.assertEqual(page.count('value="approved"'), 4)  # 3 jobs + the wipers, not one per line
        air = self.key("[Air ride delete] Coil spring conversion kit")
        self.assertIn(f'name="job_{air}"', page)
        self.assertIn('data-amount="620.00"', page)  # kit 500 + labor 120, one price for the job
        self.assertIn('data-tax-amount="500.00"', page)  # tax only on the kit
        for li_id in self.ids().values():
            if li_id != self.key("Wiper blades"):
                self.assertNotIn(f'name="line_{li_id}"', page)
        self.assertIn(f'name="line_{self.key("Wiper blades")}"', page)

    def test_text_counts_jobs_and_items_like_the_page(self):
        from app import line_changes
        with self.Session() as db:
            ro = db.get(RepairOrder, self.ro_id)
            ro.line_items.append(LineItem(description="Cabin air filter", item_type="part", quantity=1,
                                          unit_price=25, approval=None))  # not sent yet: counts once it goes out
            db.commit()
            text = line_changes.message(db.get(RepairOrder, self.ro_id))
        page = self.customer.get(f"/status/{TOKEN}").text
        # 3 jobs (Front end, Air ride delete, Oil pan gasket) and 2 loose items, never one per line
        self.assertIn("3 jobs and 2 items need your OK", text)
        self.assertNotIn("7 items", text)
        self.assertIn("3 jobs and 1 item to approve or decline", page)  # the filter isn't marked waiting yet

    def test_already_approved_line_shows_in_its_job_without_a_choice(self):
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        front = page[page.index('data-job="Front end"'):page.index('data-job="Air ride delete"')]
        self.assertIn("Control arm kit", front)
        self.assertIn("Approved", front)
        self.assertEqual(front.count('value="approved"'), 1)  # one choice for the changed labor only

    def test_approving_a_job_approves_its_parts_and_labor_together(self):
        ids = self.ids()
        done = self.customer.post(f"/sign/ro/{TOKEN}", data=self.form(**{
            f"job_{ids['[Front end] Labor: replace control arms']}": "approved",
            f"job_{ids['[Air ride delete] Coil spring conversion kit']}": "approved",
            f"job_{ids['[ Oil pan gasket ] Oil pan gasket']}": "declined",
            f"line_{ids['Wiper blades']}": "approved",
        }))
        self.assertEqual(done.status_code, 200)
        got = self.approvals()
        self.assertEqual(got["[Air ride delete] Coil spring conversion kit"], "approved")
        self.assertEqual(got["[Air ride delete] Labor: install rear coil springs"], "approved")
        self.assertEqual(got["[Air ride delete] Shocks and springs replace the air ride"], "approved")
        self.assertEqual(got["[ Oil pan gasket ] Oil pan gasket"], "declined")
        self.assertEqual(got["[Oil pan gasket] Labor: replace oil pan gasket"], "declined")
        self.assertEqual(got["Wiper blades"], "approved")

    def test_declined_job_takes_its_no_charge_note_with_it(self):
        ids = self.ids()
        self.customer.post(f"/sign/ro/{TOKEN}", data=self.form(**{
            f"job_{ids['[Front end] Labor: replace control arms']}": "approved",
            f"job_{ids['[Air ride delete] Coil spring conversion kit']}": "declined",
            f"job_{ids['[ Oil pan gasket ] Oil pan gasket']}": "approved",
            f"line_{ids['Wiper blades']}": "declined",
        }))
        got = self.approvals()
        self.assertEqual(got["[Air ride delete] Shocks and springs replace the air ride"], "declined")
        self.assertEqual(got["[Air ride delete] Labor: install rear coil springs"], "declined")

    def test_a_job_cannot_be_split_by_answering_its_lines(self):
        ids = self.ids()
        data = self.form(**{f"line_{i}": "approved" for i in ids.values()})
        data[f"line_{ids['[Air ride delete] Labor: install rear coil springs']}"] = "declined"
        refused = self.customer.post(f"/sign/ro/{TOKEN}", data=data)
        self.assertEqual(refused.status_code, 422)
        self.assertIn("Choose Approve or Decline for each job and item.", refused.text)
        self.assertEqual({a for d, a in self.approvals().items() if not d.startswith("[Front end] Control")}, {"pending"})

    def test_job_answer_wins_over_line_answers_sent_with_it(self):
        ids = self.ids()
        data = self.form(**{f"line_{i}": "declined" for i in ids.values()})
        data.update({
            f"job_{ids['[Front end] Labor: replace control arms']}": "approved",
            f"job_{ids['[Air ride delete] Coil spring conversion kit']}": "approved",
            f"job_{ids['[ Oil pan gasket ] Oil pan gasket']}": "approved",
        })
        self.assertEqual(self.customer.post(f"/sign/ro/{TOKEN}", data=data).status_code, 200)
        got = self.approvals()
        self.assertEqual(got["[Air ride delete] Labor: install rear coil springs"], "approved")
        self.assertEqual(got["Wiper blades"], "declined")

    def test_helpers(self):
        self.assertEqual(approval_jobs.job_of("[ Air  ride delete ] Kit"), "Air ride delete")
        self.assertIsNone(approval_jobs.job_of("OPTION 1 (Brand A): arm"))
        self.assertIsNone(approval_jobs.job_of("Kit [not a job]"))
        self.assertEqual(approval_jobs.display("[Air ride delete] Kit"), "Kit")
        self.assertEqual(approval_jobs.display("Wipers"), "Wipers")

        class L:
            def __init__(self, i, d, t): self.id, self.description, self.total = i, d, t
        lines = [L(1, "[A] part", 100), L(2, "[a] labor", 50), L(3, "[A] note", 0), L(4, "loose", 10), L(5, "[B] note", 0)]
        got = approval_jobs.groups(lines, no_charge_ids={3, 5})
        self.assertEqual([(g["name"], g["key"], g["ids"], g["total"]) for g in got],
                         [("A", 1, [1, 2, 3], 150.0), ("B", None, [5], 0.0)])
        answers = approval_jobs.decisions(lines, {"job_1": "declined", "line_4": "approved", "line_2": "approved"}, {3, 5})
        self.assertEqual(answers, {1: "declined", 2: "declined", 3: "declined", 4: "approved", 5: "approved"})

    def test_estimate_without_jobs_is_unchanged(self):
        with self.Session() as db:
            for li in db.query(LineItem).filter_by(repair_order_id=self.ro_id):
                li.description = approval_jobs.display(li.description)
            db.commit()
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        self.assertIn("Approve or decline each item", page)
        self.assertNotIn("data-job=", page)
        self.assertNotIn('name="job_', page)

    def test_page_shows_the_deposit_already_paid_and_what_is_left(self):
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        self.assertNotIn("Already paid", page)  # no deposit, no line for one
        with self.Session() as db:
            db.add(JobDeposit(repair_order_id=self.ro_id, amount=890, method="zelle"))
            db.add(JobDeposit(repair_order_id=self.ro_id, amount=50, method="cash",
                              removed_at=datetime.now()))  # removed: not counted
            db.commit()
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        self.assertIn("Already paid (your deposit)", page)
        self.assertIn('data-paid="890.00"', page)
        self.assertIn('data-paid="890.00">-$890.00<', page)
        # Amounts print with a thousands comma, like the bill ($1,028.32, not $1028.32; Dec 5).
        total = float(re.search(r'id="approved-total">\$([0-9,.]+)<', page).group(1).replace(",", ""))
        left = float(re.search(r'id="left-to-pay">\$([0-9,.]+)<', page).group(1).replace(",", ""))
        self.assertAlmostEqual(left, round(total - 890, 2), places=2)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_page_script_parses(self):
        page = self.customer.get(f"/sign/ro/{TOKEN}").text
        for js in re.findall(r"<script>(.*?)</script>", page, re.S):
            out = subprocess.run(["node", "--check", "-"], input=js, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
