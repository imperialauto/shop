"""Customers and Repair Orders lists: a page at a time with Show more, search as you type, same matches as before.

Made-up records only."""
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
from app.models import Customer, RepairOrder, User, Vehicle
from app.routes import customers as customer_routes
from app.routes import repair_orders as ro_routes

PASSWORD = "fixture-password-1"
CUSTOMERS = 120
JOBS = 60


def row_ids(html, kind):
    return [int(n) for n in re.findall(rf"window.location='/{kind}/(\d+)'", html)]


class ListPagingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            for n in range(1, CUSTOMERS + 1):
                last = ("Sample", "Fixture", "Example", "Zeta")[n % 4]
                db.add(Customer(id=n, first_name=f"Pat{n}", last_name=last, phone=f"(602) 555-{n:04d}" if n % 9 else None,
                                email=f"pat{n}@example.com" if n % 3 == 0 else None,
                                customer_type="fleet" if n % 10 == 0 else "individual",
                                fleet_name=f"Fleet {n} 50%_off" if n % 10 == 0 else None))
            db.add(Customer(id=CUSTOMERS + 1, first_name="José", last_name="Ñandú", phone="6235550999"))
            db.flush()
            for n in range(1, JOBS + 1):
                db.add(Vehicle(id=n, customer_id=n, year=2015, make="Ford", model="F-150"))
            db.flush()
            for n in range(1, JOBS + 1):
                db.add(RepairOrder(id=n, customer_id=n, vehicle_id=n, status="delivered" if n % 2 else "intake",
                                   public_token=f"t{n}"))
            db.commit()

        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        self.client = TestClient(app)
        self.client.post("/login", data={"username": "owner", "password": PASSWORD})

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def everyone(self, search="", type_filter="all"):
        """The old list: every customer, sorted by last name, filtered by matches() in Python."""
        with self.Session() as db:
            query = db.query(Customer)
            if type_filter != "all":
                query = query.filter(Customer.customer_type == type_filter)
            rows = query.order_by(Customer.last_name, Customer.id).all()
            return [c.id for c in rows if not search.strip() or customer_routes.matches(c, search)]

    def pages(self, path, kind, **params):
        ids, page = [], 1
        while True:
            html = self.client.get(path, params={**params, "page": page}).text
            ids += row_ids(html, kind)
            if "Show more" not in html:
                return ids, page
            self.assertIn(f"page={page + 1}", html)
            page += 1

    def test_customers_come_a_page_at_a_time_and_add_up_to_everyone(self):
        first = self.client.get("/customers/").text
        self.assertEqual(len(row_ids(first, "customers")), customer_routes.PAGE_SIZE)
        self.assertIn('hx-select="#customer-rows > tr" hx-target="#customers-more"', first)
        ids, pages = self.pages("/customers/", "customers")
        self.assertEqual(pages, 3)
        self.assertEqual(ids, self.everyone())
        self.assertIn("No more customers", self.client.get("/customers/", params={"page": 9}).text)

    def test_search_finds_the_same_customers_as_before(self):
        for term in ("pat1", "Sample", "pat12 sample", "602", "5550012", "+1 (602) 555-0012", "example.com", "50%_off",
                     "fleet 20", "josé", "ñandú", "JOSÉ", "nobody", "pat1 nobody", "  "):
            for type_filter in ("all", "fleet", "individual"):
                with self.subTest(term=term, type_filter=type_filter):
                    ids, _ = self.pages("/customers/", "customers", search=term, type_filter=type_filter)
                    self.assertEqual(ids, self.everyone(term, type_filter))

    def test_search_box_updates_the_list_as_you_type(self):
        html = self.client.get("/customers/").text
        self.assertIn('hx-trigger="input changed delay:300ms, search"', html)
        self.assertIn('hx-target="#customer-list" hx-select="#customer-list"', html)
        self.assertIn('hx-push-url="true"', html)
        self.assertIn('id="customer-list"', html)
        live = self.client.get("/customers/", params={"search": "Pat7", "type_filter": "all"}, headers={"HX-Request": "true"})
        self.assertEqual(row_ids(live.text, "customers"), self.everyone("Pat7"))

    def test_counts_per_customer_without_a_query_each(self):
        html = self.client.get("/customers/", params={"search": "pat12 sample"}).text
        row = html[html.index("window.location='/customers/12'"):]
        row = row[:row.index("</tr>")]
        self.assertEqual(re.findall(r'<td class="text-stone-400">(\d+)</td>', row), ["1", "1"])

    def test_jobs_come_a_page_at_a_time(self):
        first = self.client.get("/ro/", params={"status": "all"}).text
        self.assertEqual(len(row_ids(first, "ro")), ro_routes.PAGE_SIZE)
        self.assertIn('hx-target="#job-list" hx-select="#job-list"', first)
        ids, pages = self.pages("/ro/", "ro", status="all")
        self.assertEqual((pages, sorted(ids)), (2, list(range(1, JOBS + 1))))
        self.assertEqual(len(ids), len(set(ids)))
        ids, _ = self.pages("/ro/", "ro", status="open")
        self.assertEqual(sorted(ids), list(range(2, JOBS + 1, 2)))
        ids, _ = self.pages("/ro/", "ro", status="all", search="Pat7")
        self.assertEqual(sorted(ids), [7])

    def test_po_jumps_to_the_job_on_enter_but_only_lists_it_while_typing(self):
        jump = self.client.get("/ro/", params={"status": "all", "search": "PO 21"}, follow_redirects=False)
        self.assertEqual(jump.status_code, 303)
        self.assertTrue(jump.headers["location"].startswith("/ro/21?po_found="))
        live = self.client.get("/ro/", params={"status": "all", "search": "PO 2"}, headers={"HX-Request": "true"})
        self.assertEqual(live.status_code, 200)
        self.assertEqual(row_ids(live.text, "ro"), [2])


if __name__ == "__main__":
    unittest.main()
