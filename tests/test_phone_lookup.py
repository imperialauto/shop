"""Phone lookups narrowed in the database pick the same customer the old whole-table scan picked.

Made-up numbers only. No network."""
import random
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import phone_lookup, quo_contact_names, quo_import
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, User
from app.routes.internal_messaging import _find_customer_by_phone, _normalize_phone

PASSWORD = "fixture-password-1"
FORMATS = ("{a}{b}{c}", "({a}) {b}-{c}", "+1 {a}.{b}.{c}", "+1{a}{b}{c}", "1-{a}-{b}-{c}", "{a}-{b}-{c} ext 4",
           "{a} {b} {c}", "{b}-{c}", "+44 {a}{b}{c}", " {a}/{b}/{c} ")


def last10(phone):
    return "".join(ch for ch in (phone or "") if ch.isdigit())[-10:]


class PhoneLookupTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        rng = random.Random(7)
        self.numbers = []
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            for n in range(1, 301):
                a, b, c = f"{rng.choice((480, 602, 623, 928))}", f"{rng.randint(200, 999)}", f"{rng.randint(0, 9999):04d}"
                if n % 25 == 0:  # some numbers saved twice in different formats
                    a, b, c = self.numbers[-1]
                self.numbers.append((a, b, c))
                phone = None if n % 40 == 0 else ("" if n % 41 == 0 else FORMATS[n % len(FORMATS)].format(a=a, b=b, c=c))
                db.add(Customer(id=n, first_name=f"Pat{n}", last_name="Sample", phone=phone))
            db.commit()

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def targets(self):
        out = ["", "0100", "5550100", "9999999999"]
        for a, b, c in self.numbers[::7]:
            out += [f"{a}{b}{c}", f"{b}{c}", f"1{a}{b}{c}"[-10:]]
        return out

    def test_candidates_hold_every_digit_match_and_fewer_rows(self):
        with self.Session() as db:
            everyone = db.query(Customer).filter(Customer.phone.isnot(None)).all()
            for target in self.targets():
                with self.subTest(target=target):
                    narrowed = phone_lookup.candidates(db, target)
                    # Same customers, same order, for the exact-tail check and the substring search.
                    self.assertEqual([c.id for c in narrowed if last10(c.phone) == target],
                                     [c.id for c in everyone if last10(c.phone) == target])
                    self.assertEqual([c.id for c in narrowed if target in last10(c.phone)],
                                     [c.id for c in everyone if target in last10(c.phone)])
                    if len(target) == 10:
                        self.assertLess(len(narrowed), len(everyone) // 10)

    def test_inbound_text_matches_the_same_customer(self):
        with self.Session() as db:
            everyone = db.query(Customer).filter(Customer.phone.isnot(None)).all()
            for a, b, c in self.numbers[::5]:
                for incoming in (f"+1{a}{b}{c}", f"({a}) {b}-{c}"):
                    target = _normalize_phone(incoming)
                    expected = next((x for x in everyone if _normalize_phone(x.phone) == target), None)
                    found = _find_customer_by_phone(db, incoming)
                    self.assertEqual(found.id if found else None, expected.id if expected else None, incoming)
            self.assertIsNone(_find_customer_by_phone(db, ""))
            self.assertIsNone(_find_customer_by_phone(db, "+1 999 999 9999"))

    def test_new_customer_form_opens_the_existing_file_for_a_formatted_number(self):
        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        client = TestClient(app)
        with patch.object(app.state, "read_only", False):
            client.post("/login", data={"username": "owner", "password": PASSWORD})
            with self.Session() as db:
                db.get(Customer, 7).phone = "(602) 555-0177"
                db.commit()
            r = client.post("/customers/new", data={"first_name": "New", "last_name": "Person", "phone": "+1 602.555.0177"},
                            follow_redirects=False)
        self.assertEqual(r.headers["location"], "/customers/7?existing=1")

    def test_quo_contact_change_renames_the_same_customers_as_the_full_index(self):
        a, b, c = self.numbers[10]
        contact = {"id": "QC1", "firstName": "Robin", "lastName": "Fixture", "phones": [f"+1{a}{b}{c}"], "emails": []}
        with self.Session() as db:
            full = quo_contact_names._index(db)
            narrowed = quo_contact_names._index(db, {f"{a}{b}{c}"})
            self.assertEqual([x.id for x in narrowed.get(f"{a}{b}{c}", [])], [x.id for x in full.get(f"{a}{b}{c}", [])])
            self.assertEqual(quo_contact_names._index(db, set()), {})
            result = quo_contact_names.apply(db, contact)
            renamed = sorted(x.id for x in db.query(Customer).filter(Customer.first_name == "Robin"))
        self.assertEqual(result["updated"], len(full.get(f"{a}{b}{c}", [])))
        self.assertEqual(renamed, sorted(x.id for x in full.get(f"{a}{b}{c}", [])))

    def test_quo_import_knows_the_same_numbers(self):
        with self.Session() as db:
            known = {quo_import.digits(c.phone) for c in db.query(Customer).all() if c.phone}
            a, b, c = self.numbers[3]
            directory = {"contacts": [{"phones": [f"{a}{b}{c}"]}, {"phones": ["9995550123"]}], "texted": []}
            rows = quo_import.preview(db, directory)
        self.assertIn(f"{a}{b}{c}", known)
        self.assertEqual([r["phone"] for r in rows], ["9995550123"])


if __name__ == "__main__":
    unittest.main()
