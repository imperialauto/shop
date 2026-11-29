"""Costs page: every recurring and pay-per-use charge with a live monthly total, on made-up figures."""
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

import fixture_environment  # noqa: F401 -- disposable sqlite before app imports
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import business_settings as store
from app import cost_plan as cplan
from app import usage_meter
from app.appointments import PHOENIX
from app.auth import hash_password
from app.cost_model import RecurringCost, UsageCount
from app.database import Base, get_db
from app.finance_model import FinanceBill, FinanceChange
from app.finance_plan import StatementRow
from app.main import app
from app.models import Communication, User
from app.routes import costs, finance

PASSWORD = "fixture-password-1"
TODAY = date(2026, 11, 21)  # 21 of November's 30 days have started
LONG_AGO = datetime(2026, 6, 1, tzinfo=timezone.utc)


def cost(**kw):
    values = dict(scope="business", category="other", billing="monthly", amount_cents=0, unit_micros=0,
                  status="active", confirmed=True, source="typed", created_at=LONG_AGO)
    values.update(kw)
    return RecurringCost(**values)


def bill(**kw):
    values = dict(scope="business", category="other", repeats="monthly", status="open")
    values.update(kw)
    return FinanceBill(**values)


class CostMathTests(unittest.TestCase):
    def test_prices_and_rounding(self):
        self.assertEqual(cplan.to_micros("0.0079"), 7900)
        self.assertEqual(cplan.to_micros("$1"), 1_000_000)
        self.assertEqual(cplan.to_micros("0.000125"), 125)
        for bad in ("abc", "-1", "0.0000001"):
            with self.assertRaises(ValueError):
                cplan.to_micros(bad)
        self.assertEqual(cplan.micros_to_cents(300 * 7900), 237)    # 300 texts at $0.0079
        self.assertEqual(cplan.micros_to_cents(5_000), 1)            # half a cent rounds up

    def test_every_billing_becomes_a_monthly_figure(self):
        self.assertEqual(cplan.per_month(28444, "monthly"), 28444)
        self.assertEqual(cplan.per_month(12000, "yearly"), 1000)
        self.assertEqual(cplan.per_month(900, "quarterly"), 300)
        self.assertEqual(cplan.per_month(1000, "weekly"), 4333)     # 52 weeks over 12 months

    def test_charge_dates_roll_forward(self):
        self.assertEqual(cplan.upcoming(date(2026, 9, 15), "monthly", TODAY), date(2026, 12, 15))
        self.assertEqual(cplan.upcoming(date(2026, 11, 21), "monthly", TODAY), TODAY)
        self.assertEqual(cplan.upcoming(date(2025, 12, 1), "yearly", TODAY), date(2026, 12, 1))
        self.assertEqual(cplan.upcoming(date(2026, 11, 2), "weekly", TODAY), date(2026, 11, 23))
        self.assertEqual(cplan.add_months(date(2027, 1, 31), 1), date(2027, 2, 28))
        self.assertIsNone(cplan.upcoming(None, "monthly", TODAY))

    def test_live_counts_are_carried_to_month_end(self):
        self.assertEqual(cplan.projected(210, TODAY), 300)
        self.assertEqual(cplan.projected(0, TODAY), 0)

    def test_typed_lines(self):
        entry = cplan.parse_entry(["ALLDATA", "284.44", "monthly", "12/11", "data"], TODAY)
        self.assertEqual((entry.amount_cents, entry.billing, entry.next_charge, entry.category, entry.scope),
                         (28444, "monthly", date(2026, 12, 11), "data", "business"))
        texts = cplan.parse_entry(["Quo texts", "0", "each 0.0079 text", "texts_out", "phone"], TODAY)
        self.assertEqual((texts.billing, texts.unit_micros, texts.unit_label, texts.meter),
                         ("per_use", 7900, "text", "texts_out"))
        found = cplan.parse_entry(["Spotify", "20.72", "personal", "?", "annual", "note family plan"], TODAY)
        self.assertEqual((found.scope, found.confirmed, found.billing, found.note), ("personal", False, "yearly", "family plan"))
        typed = cplan.parse_entry(["Cloud API", "5", "each 0.01 call", "used 1,200"], TODAY)
        self.assertEqual((typed.billing, typed.units_typed, typed.amount_cents), ("per_use", 1200, 500))
        for bad in (["", "5"], ["X"], ["X", "-5"], ["X", "0", "per use"], ["X", "5", "whenever"], ["X", "5", "used lots"]):
            with self.assertRaises(ValueError):
                cplan.parse_entry(bad, TODAY)

    def test_pasted_lines_report_bad_ones_by_number(self):
        entries, problems = cplan.parse_paste(
            "# shop software\nALLDATA | 284.44 | 12/11\nBroken | lots\n\nRailway | 5 | hosting\n", TODAY)
        self.assertEqual([e.name for e in entries], ["ALLDATA", "Railway"])
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("Line 3:"))

    def test_repeating_charges_are_found_in_a_bank_download(self):
        rows = [StatementRow(date(2026, 9, 12), "NETFLIX.COM 09/12 #4471", -1549),
                StatementRow(date(2026, 10, 12), "NETFLIX.COM 10/12 #5521", -1549),
                StatementRow(date(2026, 11, 12), "NETFLIX.COM 11/12 #6610", -1599),
                StatementRow(date(2026, 9, 3), "ZELLE TO PAT SAMPLE", -20000),
                StatementRow(date(2026, 10, 3), "ZELLE TO PAT SAMPLE", -20000),
                StatementRow(date(2026, 11, 3), "ZELLE TO PAT SAMPLE", -20000),
                StatementRow(date(2026, 10, 5), "ONE TIME PARTS STORE", -8812),
                StatementRow(date(2026, 10, 1), "CUSTOMER PAYMENT", 50000),
                StatementRow(date(2026, 11, 1), "CUSTOMER PAYMENT", 50000),
                StatementRow(date(2026, 11, 2), "CAR WASH", -2000),
                StatementRow(date(2026, 11, 9), "CAR WASH", -2000),
                StatementRow(date(2026, 11, 16), "CAR WASH", -2000),
                StatementRow(date(2026, 11, 3), "COFFEE", -500),
                StatementRow(date(2026, 11, 10), "COFFEE", -500)]
        found = {f.name: f for f in cplan.find_repeating(rows)}
        self.assertEqual(sorted(found), ["Car Wash", "Netflix Com"])
        netflix = found["Netflix Com"]
        self.assertEqual((netflix.billing, netflix.amount_cents, netflix.times, netflix.next_charge),
                         ("monthly", 1599, 3, date(2026, 12, 12)))
        self.assertEqual(found["Car Wash"].billing, "weekly")   # two weekly charges alone aren't enough
        self.assertEqual(cplan.match_existing(netflix, [cost(name="Railway"), cost(name="Netflix")]).name, "Netflix")
        self.assertIsNone(cplan.match_existing(netflix, [cost(name="Spotify")]))


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.costs = [
            cost(id=1, name="ALLDATA", category="data", amount_cents=28444, next_charge=date(2026, 9, 25)),
            cost(id=2, name="Canva", category="software", billing="yearly", amount_cents=12000,
                 created_at=datetime(2026, 11, 10, tzinfo=timezone.utc)),
            cost(id=3, name="Quo texts", category="phone", billing="per_use", unit_micros=7900,
                 unit_label="text", meter="texts_out"),
            cost(id=4, name="Cloud API", category="ai", billing="per_use", amount_cents=500, unit_micros=10_000,
                 units_typed=1000, confirmed=False, source="bank"),
            cost(id=5, name="Spotify", scope="personal", amount_cents=2072),
            cost(id=6, name="Old tool", amount_cents=5000, status="paused"),
            cost(id=7, name="Gone tool", amount_cents=3000, status="canceled"),
        ]
        self.bills = [
            bill(name="Shop rent", category="rent", amount_cents=187900, due_date=date(2026, 12, 1)),
            bill(name="Shop rent", category="rent", amount_cents=187900, due_date=date(2026, 11, 1), status="paid"),
            bill(name="alldata", amount_cents=28444, due_date=date(2026, 11, 25)),   # already a cost
            bill(name="Power", amount_cents=51485, due_date=date(2026, 11, 30), repeats="once"),
            bill(name="Gone tool", amount_cents=3000, due_date=date(2026, 11, 26)),  # canceled cost, bill still repeats
        ]

    def test_one_total_with_bills_counted_once(self):
        out = cplan.summarize(self.costs, self.bills, {"texts_out": 210}, TODAY)
        shop, home = out["business"], out["personal"]
        by_name = {l.name: l for l in shop.lines}
        self.assertEqual(sorted(by_name), ["ALLDATA", "Canva", "Cloud API", "Gone tool", "Quo texts", "Shop rent"])
        self.assertTrue(by_name["Shop rent"].from_bills)
        self.assertEqual(by_name["Shop rent"].next_charge, date(2026, 12, 1))
        self.assertEqual(by_name["Canva"].monthly_cents, 1000)
        texts = by_name["Quo texts"]
        self.assertTrue(texts.usage.live)
        self.assertEqual((texts.usage.units, texts.usage.month_end, texts.monthly_cents, texts.usage.so_far_cents),
                         (210, 300, 237, 166))
        api = by_name["Cloud API"]
        self.assertFalse(api.usage.live)
        self.assertEqual(api.monthly_cents, 500 + 1000)          # $5 base plus 1,000 calls at a penny
        self.assertEqual(shop.monthly, 28444 + 1000 + 237 + 1500 + 187900 + 3000)
        self.assertEqual(shop.yearly, shop.monthly * 12)
        self.assertEqual(shop.usage_so_far, 166 + 1000)
        self.assertEqual(shop.added_recently, 1000)               # Canva, added 11 days ago
        self.assertEqual(shop.unconfirmed, 1)
        self.assertEqual(shop.lines[0].name, "Shop rent")          # biggest first
        self.assertEqual([l.name for l in shop.stopped], ["Gone tool", "Old tool"])
        self.assertEqual(shop.saved, 5000 + 3000)
        self.assertEqual((home.monthly, [l.name for l in home.lines]), (2072, ["Spotify"]))
        self.assertEqual(shop.by_category()[0], ("rent", 187900))

    def test_charges_this_week(self):
        out = cplan.summarize(self.costs, self.bills, {}, TODAY)
        soon = cplan.charges_soon(out, TODAY)
        self.assertEqual([(l.name, l.next_charge) for l in soon],
                         [("ALLDATA", date(2026, 11, 25)), ("Gone tool", date(2026, 11, 26))])

    def test_price_change_flag(self):
        line = cplan.cost_line(cost(id=9, name="Railway", amount_cents=500, last_charged_cents=743,
                                    last_charged_on=date(2026, 11, 1)), {}, TODAY)
        self.assertTrue(line.price_changed)
        same = cplan.cost_line(cost(id=9, name="Railway", amount_cents=500, last_charged_cents=500), {}, TODAY)
        self.assertFalse(same.price_changed)

    def test_date_ranges(self):
        out = cplan.summarize(self.costs, self.bills, {}, TODAY)
        week = cplan.range_view(out, TODAY, "7d")
        self.assertEqual((week.key, week.phrase, week.days, week.last_day), ("7d", "next 7 days", 7, date(2026, 11, 27)))
        self.assertEqual([(c.name, c.day) for c in week.dated],
                         [("ALLDATA", date(2026, 11, 25)), ("Gone tool", date(2026, 11, 26))])
        self.assertEqual(week.dated_total["business"], 28444 + 3000)
        self.assertEqual(week.undated["business"], 2)               # Canva and Cloud API have no charge date
        self.assertEqual(week.spread["business"], round(out["business"].monthly * 7 / cplan.DAYS_PER_MONTH))
        quarter = cplan.range_view(out, TODAY, "3m")
        self.assertEqual(quarter.days, (date(2027, 2, 21) - TODAY).days)
        names = [c.name for c in quarter.dated]
        self.assertEqual((names.count("ALLDATA"), names.count("Shop rent"), names.count("Gone tool")), (3, 3, 3))
        self.assertNotIn("Quo texts", names)                          # usage only, no charge of its own
        self.assertEqual(quarter.dated_total["business"], 3 * (28444 + 187900 + 3000))
        self.assertEqual(quarter.undated["personal"], 1)
        self.assertEqual(cplan.range_view(out, TODAY, "1d").dated, [])
        self.assertEqual(cplan.range_view(out, TODAY, "forever").key, "30d")
        year = cplan.range_view(out, TODAY, "12m")
        self.assertEqual(year.days, 365)
        self.assertEqual([c.name for c in year.dated].count("ALLDATA"), 12)

    def test_cut_list(self):
        found = [
            cost(id=1, name="Cox", scope="personal", category="internet", amount_cents=15200),
            cost(id=2, name="Spectrum", scope="personal", category="internet", amount_cents=17900),
            cost(id=3, name="Old app", category="software", amount_cents=2000, to_cut=True),
            cost(id=4, name="Railway", category="hosting", amount_cents=500, last_charged_cents=931),
            cost(id=5, name="Groq", category="ai", billing="per_use", amount_cents=1000, unit_micros=2000,
                 meter="ai_calls"),
            cost(id=6, name="Paused dupe", scope="personal", category="internet", amount_cents=5000, status="paused"),
        ]
        out = cplan.summarize(found, [], {"ai_calls": 0}, TODAY)
        self.assertEqual(out["business"].to_cut, 2000)
        cuts = cplan.cut_list(out)
        self.assertEqual([(c.kind, c.title) for c in cuts], [
            ("marked", "Old app"),
            ("overlap", "2 internet costs (personal)"),
            ("price_up", "Railway went up"),
            ("unused", "Groq not used this month")])
        self.assertEqual(cuts[1].monthly_cents, 15200 + 17900)       # the paused one isn't counted
        self.assertIn("Cox $152.00", cuts[1].detail)
        self.assertEqual(cuts[2].monthly_cents, 431)
        self.assertEqual(cplan.cut_list(cplan.summarize([], [], {}, TODAY)), [])


class UsageMeterTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_ai_calls_are_counted_per_month(self):
        self.assertTrue(usage_meter.record("ai_calls", session_factory=self.Session))
        self.assertTrue(usage_meter.record("ai_calls", 2, session_factory=self.Session))
        self.assertFalse(usage_meter.record("texts_out", session_factory=self.Session))  # counted from the log
        self.assertFalse(usage_meter.record("made_up", session_factory=self.Session))
        now = datetime.now(PHOENIX).date()
        with self.Session() as db:
            self.assertEqual(db.query(UsageCount).count(), 1)
            self.assertEqual(usage_meter.counts(db, now)["ai_calls"], 3)

    def test_counting_never_breaks_the_call(self):
        bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        try:
            self.assertFalse(usage_meter.record("ai_calls", session_factory=sessionmaker(bind=bare)))
            with sessionmaker(bind=bare)() as db:
                self.assertEqual(usage_meter.counts(db, TODAY), {})
        finally:
            bare.dispose()

    def test_texts_come_from_the_shop_line_log_in_phoenix_months(self):
        with self.Session() as db:
            db.add_all([
                Communication(direction="outbound", channel="sms", body="a", created_at=datetime(2026, 11, 1, 7, 0)),
                Communication(direction="outbound", channel="sms", body="b", created_at=datetime(2026, 11, 20, 18, 0)),
                Communication(direction="inbound", channel="sms", body="c", created_at=datetime(2026, 11, 20, 19, 0)),
                Communication(direction="outbound", channel="email", body="d", created_at=datetime(2026, 11, 20, 19, 0)),
                # Oct 31 at 11 PM in Phoenix is Nov 1 06:00 UTC: still October
                Communication(direction="outbound", channel="sms", body="e", created_at=datetime(2026, 11, 1, 6, 0)),
            ])
            db.commit()
            found = usage_meter.counts(db, TODAY)
        self.assertEqual((found["texts_out"], found["texts_all"], found["ai_calls"]), (2, 3, 0))


class CostsPageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = override
        self.patches = [patch.object(store, "SessionLocal", self.Session),
                        patch.object(finance, "phoenix_today", return_value=TODAY),
                        patch.object(costs, "phoenix_today", return_value=TODAY)]
        for p in self.patches:
            p.start()
        store.clear_cache()
        self.read_only = app.state.read_only
        app.state.read_only = True  # production is read-only, and costs must still save
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="tech", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        store.clear_cache()
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def sign_in(self, name="owner"):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": name, "password": PASSWORD})
        return client

    def saved(self):
        with self.Session() as db:
            return {c.name: (c.amount_cents, c.billing, c.status, c.confirmed, c.source) for c in db.query(RecurringCost)}

    def test_signed_out_goes_to_login_and_staff_are_kept_out(self):
        self.assertEqual(TestClient(app, follow_redirects=False).get("/finance/costs").headers["location"], "/login")
        tech = self.sign_in("tech")
        self.assertEqual(tech.get("/finance/costs").status_code, 403)
        self.assertEqual(tech.post("/finance/costs/add", data={"name": "X", "amount": "5"}).status_code, 403)
        self.assertEqual(tech.post("/finance/costs/paste", data={"costs": "X | 5"}).status_code, 403)
        self.assertEqual(self.saved(), {})

    def test_empty_page_and_links(self):
        owner = self.sign_in()
        page = owner.get("/finance/costs")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Shop costs a month", page.text)
        self.assertIn("No costs yet", page.text)
        self.assertNotIn("isn't set up", page.text)
        self.assertIn('href="/finance/costs"', owner.get("/finance/").text)

    def test_add_update_and_total(self):
        owner = self.sign_in()
        added = owner.post("/finance/costs/add", data={
            "name": "ALLDATA", "amount": "284.44", "billing": "monthly", "scope": "business",
            "category": "data", "next_charge": "2026-11-25"})
        self.assertEqual(added.status_code, 303)
        self.assertIn("Added+ALLDATA", added.headers["location"])
        again = owner.post("/finance/costs/add", data={"name": "alldata", "amount": "299", "category": "data"})
        self.assertIn("Updated+ALLDATA", again.headers["location"])
        self.assertEqual(self.saved(), {"ALLDATA": (29900, "monthly", "active", True, "typed")})
        bad = owner.post("/finance/costs/add", data={"name": "Mystery", "amount": "lots"})
        self.assertIn("problem=", bad.headers["location"])
        with self.Session() as db:
            db.add(bill(name="Shop rent", amount_cents=187900, due_date=date(2026, 12, 1)))
            db.commit()
            self.assertEqual([c.action for c in db.query(FinanceChange).order_by(FinanceChange.id)],
                             ["cost_added", "cost_updated"])
        page = owner.get("/finance/costs").text
        self.assertIn("$2,178.00", page)          # $299 + $1,879 rent from the Money page
        self.assertIn("From bills", page)
        self.assertIn("Wed Nov 25", page)         # charges this week

    def test_pay_per_use_is_priced_live(self):
        owner = self.sign_in()
        owner.post("/finance/costs/paste", data={"costs": (
            "Quo texts | 0 | each 0.0079 text | texts_out | phone\n"
            "Spotify | 20.72 | personal\n"
            "Groq | 0 | each 0.002 call | ai_calls | ai\n")})
        with self.Session() as db:
            db.add_all([Communication(direction="outbound", channel="sms", body=str(i),
                                      created_at=datetime(2026, 11, 10, 18, 0)) for i in range(210)])
            db.commit()
        page = owner.get("/finance/costs").text
        self.assertIn("210 texts so far in November", page)
        self.assertIn("about 300 by month end", page)
        self.assertIn("$2.37", page)
        self.assertIn("Personal costs · $20.72 a month", page)
        self.assertIn("Live", page)

    def test_pause_cancel_confirm_edit_remove(self):
        owner = self.sign_in()
        owner.post("/finance/costs/paste", data={"costs": "Railway | 5 | hosting | unconfirmed\nCanva | 120 | yearly"})
        with self.Session() as db:
            ids = {c.name: c.id for c in db.query(RecurringCost)}
        self.assertIn("1 cost found automatically needs a look", owner.get("/finance/costs").text)
        owner.post(f"/finance/costs/{ids['Railway']}/confirm")
        paused = owner.post(f"/finance/costs/{ids['Canva']}/pause")
        self.assertIn("still+active+with+the+company", paused.headers["location"])
        page = owner.get("/finance/costs").text
        self.assertIn("Paused or canceled", page)
        self.assertIn("Saves $10.00 a month", page)
        bad = owner.post(f"/finance/costs/{ids['Railway']}/edit", data={"amount": "7", "next_charge": "someday"})
        self.assertIn("problem=", bad.headers["location"])
        self.assertEqual(self.saved()["Railway"][0], 500)     # a bad field saves nothing
        owner.post(f"/finance/costs/{ids['Railway']}/edit", data={"amount": "7.43", "billing": "monthly"})
        owner.post(f"/finance/costs/{ids['Canva']}/cancel")
        self.assertEqual(self.saved(), {"Railway": (743, "monthly", "active", True, "typed"),
                                        "Canva": (12000, "yearly", "canceled", True, "typed")})
        removed = owner.post(f"/finance/costs/{ids['Canva']}/delete")
        self.assertIn("Removed+Canva", removed.headers["location"])
        self.assertEqual(owner.post(f"/finance/costs/{ids['Railway']}/wipe").status_code, 404)
        self.assertIn("That+cost+is+gone", owner.post("/finance/costs/999/confirm").headers["location"])
        self.assertEqual(list(self.saved()), ["Railway"])

    def test_date_range_and_cut_list(self):
        owner = self.sign_in()
        owner.post("/finance/costs/paste", data={"costs": (
            "ALLDATA | 284.44 | 11/25 | data\nCox | 152 | personal | internet\nSpectrum | 179 | personal | internet")})
        with self.Session() as db:
            ids = {c.name: c.id for c in db.query(RecurringCost)}
        page = owner.get("/finance/costs").text
        self.assertIn('href="/finance/costs" aria-current="page">30 days', page)
        self.assertIn("Worth a look", page)
        self.assertIn("2 internet costs (personal)", page)
        week = owner.get("/finance/costs?range=7d").text
        self.assertIn('aria-current="page">1 week', week)
        self.assertIn("Shop costs, next 7 days", week)
        self.assertIn('name="range" value="7d"', week)
        self.assertIn("Wed Nov 25", week)
        today = owner.get("/finance/costs?range=1d").text
        self.assertNotIn("Wed Nov 25", today[today.index("Charges today"):today.index("Where it goes")])
        cut = owner.post(f"/finance/costs/{ids['Spectrum']}/cut", data={"range": "7d"})
        self.assertIn("range=7d", cut.headers["location"])
        self.assertIn("on+your+cut+list", cut.headers["location"])
        page = owner.get("/finance/costs").text
        self.assertIn("To cut", page)
        self.assertIn("saves $179.00 a month", page)
        self.assertEqual(self.saved()["Spectrum"][2], "active")       # a flag only; nothing is canceled
        kept = owner.post(f"/finance/costs/{ids['Spectrum']}/keep")
        self.assertNotIn("range=", kept.headers["location"])
        self.assertNotIn("saves $179.00", owner.get("/finance/costs").text)
        with self.Session() as db:
            self.assertEqual([c.action for c in db.query(FinanceChange).order_by(FinanceChange.id)][-2:],
                             ["cost_marked_to_cut", "cost_kept"])

    def test_bank_download_adds_new_and_updates_known(self):
        owner = self.sign_in()
        owner.post("/finance/costs/paste", data={"costs": "Railway | 5 | hosting"})
        with self.Session() as db:
            db.add(bill(name="Shop rent", amount_cents=187900, due_date=date(2026, 12, 1)))
            db.commit()
        csv_text = ("Date,Description,Amount,Balance\n"
                    "09/12/2026,NETFLIX.COM 09/12,-15.49,\n10/12/2026,NETFLIX.COM 10/12,-15.49,\n11/12/2026,NETFLIX.COM 11/12,-15.49,\n"
                    "09/29/2026,RAILWAY APP,-5.00,\n10/29/2026,RAILWAY APP,-6.12,\n"
                    "10/01/2026,SHOP RENT LLC,-1879.00,\n11/01/2026,SHOP RENT LLC,-1879.00,\n"
                    "10/05/2026,ZELLE TO PAT,-200.00,\n11/05/2026,ZELLE TO PAT,-200.00,\n")
        read = owner.post("/finance/costs/statement", files={"file": ("activity.csv", csv_text, "text/csv")})
        where = read.headers["location"]
        self.assertIn("Added+1+to+check%3A+Netflix+Com", where)
        self.assertIn("Updated+the+last+charge+on+1", where)
        self.assertIn("1+already+on+your+bills+list", where)
        self.assertIn("Price+changed%3A+Railway+was+%245.00%2C+last+charge+%246.12", where)
        saved = self.saved()
        self.assertEqual(saved["Netflix Com"], (1549, "monthly", "active", False, "bank"))
        self.assertEqual(len(saved), 2)
        with self.Session() as db:
            railway = db.query(RecurringCost).filter_by(name="Railway").one()
            self.assertEqual((railway.last_charged_cents, railway.last_charged_on), (612, date(2026, 10, 29)))
        again = owner.post("/finance/costs/statement", files={"file": ("activity.csv", csv_text, "text/csv")})
        self.assertNotIn("Added", again.headers["location"])
        self.assertEqual(len(self.saved()), 2)
        empty = owner.post("/finance/costs/statement", files={"file": ("x.csv", "nothing here", "text/csv")})
        self.assertIn("problem=", empty.headers["location"])

    def test_missing_tables_show_a_notice_instead_of_failing(self):
        for name in ("usage_counts", "recurring_costs"):
            Base.metadata.tables[name].drop(self.engine)
        owner = self.sign_in()
        page = owner.get("/finance/costs")
        self.assertEqual(page.status_code, 200)
        self.assertIn("isn't set up on this server yet", page.text)
        saved = owner.post("/finance/costs/add", data={"name": "X", "amount": "5"})
        self.assertIn("nothing+was+saved", saved.headers["location"])

    def test_preview_loads_pasted_costs_once_and_only_in_preview(self):
        from app import preview_seed
        text = "Quo phone line | 36.00 | monthly | 12/24 | phone\\nRailway | 9.31 | monthly | hosting"
        with patch.object(preview_seed, "SessionLocal", self.Session):
            with patch.object(preview_seed, "preview_mode", return_value=False):
                self.assertEqual(preview_seed.seed_costs(text), 0)
            with patch.object(preview_seed, "preview_mode", return_value=True):
                self.assertEqual(preview_seed.seed_costs(text), 2)
                self.assertEqual(preview_seed.seed_costs(text), 0)  # already has costs, so nothing doubles
        saved = self.saved()
        self.assertEqual(saved["Quo phone line"][:3], (3600, "monthly", "active"))
        self.assertEqual(saved["Railway"][:2], (931, "monthly"))


if __name__ == "__main__":
    unittest.main()
