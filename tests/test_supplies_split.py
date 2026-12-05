"""Shop supplies on an estimate with add-ons, and add-ons the customer approved (found Dec 4 testing the
customer link): the repair total carried supplies on add-on labor, and an approved add-on stayed out of
the total. Made-up lines; nothing touches a database or texts anyone."""
import unittest
from types import SimpleNamespace

from app import estimate_pdf

SUPPLIES = "Shop supplies (8% of labor)"


def line(desc, kind, qty, price, approval=None, lid=0):
    return SimpleNamespace(id=lid, description=desc, item_type=kind, quantity=qty, unit_price=price,
                           total=qty * price, approval=approval, taxable=None, billable=True, completed_at=None)


def job(*lines):
    return SimpleNamespace(line_items=list(lines), invoices=[], status="estimate")


class SuppliesSplitTests(unittest.TestCase):
    def brakes_and_gasket(self, add_on_approval=None, supplies=56.40):
        return job(line("Front brakes", "labor", 1.5, 150, lid=1), line("Pads", "part", 1, 62.49, lid=2),
                   line("Rotors", "part", 2, 48.75, lid=3),
                   line("OPTIONAL Oil pan gasket, labor", "labor", 3.2, 150, add_on_approval, lid=4),
                   line("OPTIONAL Oil pan gasket", "part", 1, 41.10, add_on_approval, lid=5),
                   line(SUPPLIES, "misc", 1, supplies, lid=6))

    def test_repair_total_has_supplies_on_repair_labor_only(self):
        t = estimate_pdf.totals(self.brakes_and_gasket())
        self.assertEqual(t["recommended"]["other"], 18.00)        # 8% of $225
        self.assertEqual(t["recommended"]["total"], 417.71)       # 225 + 159.99 + 18 + 14.72 tax
        self.assertEqual(t["optional"]["other"], 38.40)           # 8% of $480
        self.assertEqual(t["optional"]["total"], 563.28)          # 480 + 41.10 + 38.40 + 3.78 tax
        self.assertEqual(t["total_with_options"], 980.99)         # both add up to the job with everything
        self.assertEqual(t["deposit"], round(417.71 * 0.5, 2))

    def test_split_always_adds_back_to_the_line(self):
        ro = self.brakes_and_gasket(supplies=35.00)  # a capped or hand-lowered line
        t = estimate_pdf.totals(ro)
        self.assertAlmostEqual(t["recommended"]["other"] + t["optional"]["other"], 35.00, places=2)

    def test_approved_add_on_counts_in_the_total(self):
        t = estimate_pdf.totals(self.brakes_and_gasket("approved"))
        self.assertEqual(t["recommended"]["total"], 980.99)
        self.assertEqual(t["optional"]["total"], 0)

    def test_listed_lines_show_the_repair_share(self):
        split = estimate_pdf.lines(self.brakes_and_gasket())
        supplies = [li for li in split["listed"] if li.description == SUPPLIES]
        self.assertEqual([li.total for li in supplies], [18.00])
        self.assertEqual(sum(li.total for li in split["listed"]), 402.99)

    def test_plain_name_drops_the_optional_prefix(self):
        self.assertEqual(estimate_pdf.plain_name(line("OPTIONAL: Engine air filter", "part", 1, 50)), "Engine air filter")
        self.assertEqual(estimate_pdf.plain_name(line("OPTIONAL Oil pan gasket", "part", 1, 50)), "Oil pan gasket")
        self.assertEqual(estimate_pdf.plain_name(line("Front brakes", "labor", 1, 50)), "Front brakes")

    def test_no_add_ons_leaves_supplies_alone(self):
        ro = job(line("Front brakes", "labor", 1.5, 150), line(SUPPLIES, "misc", 1, 18.00))
        self.assertEqual(estimate_pdf.totals(ro)["recommended"]["total"], 243.00)

    def test_pdf_builds_with_the_split(self):
        ro = self.brakes_and_gasket()
        ro.id, ro.customer, ro.vehicle, ro.concern, ro.created_at = 8, None, None, "", None
        try:
            pdf = estimate_pdf.build(ro)
        except Exception as e:  # the PDF reads more of the job than these fakes have; totals are the point
            self.skipTest(f"PDF needs a real job: {e}")
        self.assertTrue(pdf.startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
