"""Scan tool reports land on the right job by VIN. Made-up jobs, a pretend mailbox and a pretend download only;
nothing is texted, emailed or fetched from the internet."""
import io
import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import mail_fake
from test_mail_inbox import _Setup

from app import owner_questions, scan_reports
from app.models import Customer, RepairOrder, Vehicle
from app.scan_reports import ScanReport

SENDER = "diagnostic_report@cnlaunch.com"
VW_VIN = "3VVTEST0000000002"
BMW_VIN = "5UXTEST0000000001"
VW_URL = "https://reports.dbscar.com/file/vw-report.pdf"
BMW_URL = "https://reports.dbscar.com/file/bmw-report.pdf"


VW_LINES = ["Vehicle Diagnostic Report", "The Report is created by", "Pre-Repair", "Vehicle Information", "Year:2020",
            "Make:VOLKSWAGEN", "Model:Tiguan SE, SEL", "VIN:{vin}", "Odometer:102227 miles", "Repair Shop",
            "Shop Name:Example Auto", "Test Time:2026-12-05 13:07:03", "Technician Name:T", "DTC", "【Pre-Repair】",
            "DTC", "Description", "State", "B1802F1", "NV-Energy Management - Alarm Triggered", "Passive/Sporadic",
            "Disclaimer", "This test report is made up for a test."]


def launch_pdf(lines) -> bytes:
    """A made-up one-page report drawn the way the LAUNCH tool draws its PDFs: a two-byte (Identity-H) font
    whose glyph numbers only mean something through its ToUnicode map, one text block per line."""
    import zlib
    chars = sorted({ch for line in lines for ch in line})
    code = {ch: 3 + i * 7 for i, ch in enumerate(chars)}  # glyph numbers unrelated to the characters
    ops, y = [], 800
    for line in lines:
        hexs = "".join(f"{code[ch]:04X}" for ch in line)
        ops.append(f"BT /F1 9 Tf 1 0 0 1 40 {y} Tm <{hexs}> Tj ET")
        y -= 12
    content = zlib.compress("\n".join(ops).encode())
    pairs = "\n".join(f"<{code[ch]:04X}> <{ord(ch):04X}>" for ch in chars)
    cmap = zlib.compress((
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n1 begincodespacerange\n<0000> <FFFF>\n"
        f"endcodespacerange\n{len(chars)} beginbfchar\n{pairs}\nendbfchar\nendcmap end end").encode())
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R /F2 7 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /DroidSansFallback /Encoding /Identity-H /ToUnicode 6 0 R >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(cmap) + cmap + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    for i, o in enumerate(objs, 1):
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    return out + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"


def vw_pdf() -> bytes:
    return launch_pdf([line.format(vin=VW_VIN) for line in VW_LINES])


def text_pdf(lines) -> bytes:
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 800
    for line in lines:
        c.drawString(40, y, line)
        y -= 14
    c.showPage()
    c.save()
    return buf.getvalue()


def bmw_lines(kind="Pre-Repair", second=True, when="2026-12-07 09:41:10"):
    lines = ["Diagnostic Report", kind, "Make: BMW", "Model: X3 xDrive28i", "Year: 2016", f"VIN: {BMW_VIN}",
             "Odometer: 82815 mi", f"Test Time: {when}", "The following systems is abnormal:",
             "DME (Digital Motor Electronics)", "DTC (2)" if second else "DTC (1)",
             "1.130308 Oxygen sensor before catalytic converter, signal implausible", "Active/Static"]
    if second:
        lines += ["2.2A2D00 Intake camshaft position sensor", "short circuit to ground", "Passive/Sporadic"]
    lines += ["ACSM (Crash Safety Module)", "DTC (1)", "1.930B0A Seat occupancy detection, open circuit", "Permanent",
              "The following systems are OK:", "1.EGS (Transmission)", "2.DSC (Dynamic Stability Control)",
              "Disclaimer: made-up report for a test"]
    return lines


def bmw_pdf(**kw) -> bytes:
    return text_pdf(bmw_lines(**kw))


class ParseTests(unittest.TestCase):
    def test_launch_codes_report_reads_vin_car_and_its_one_code(self):
        p = scan_reports.parse_pdf(vw_pdf())
        self.assertEqual((p["vin"], p["make"], p["year"], p["odometer"], p["kind"], p["report_type"]),
                         (VW_VIN, "VOLKSWAGEN", 2020, 102227, "pre", "codes"))
        self.assertEqual(p["tested_at"], datetime(2026, 12, 5, 13, 7, 3))
        self.assertEqual([(c["code"], c["text"], c["state"]) for c in p["codes"]],
                         [("B1802F1", "NV-Energy Management - Alarm Triggered", "Passive/Sporadic")])

    def test_all_system_report_reads_each_module_its_codes_and_ok_systems(self):
        p = scan_reports.parse_pdf(bmw_pdf())
        self.assertEqual((p["vin"], p["make"], p["year"], p["odometer"], p["kind"], p["report_type"]),
                         (BMW_VIN, "BMW", 2016, 82815, "pre", "all-system"))
        self.assertEqual([(c["system"], c["code"], c["state"]) for c in p["codes"]], [
            ("DME (Digital Motor Electronics)", "130308", "Active/Static"),
            ("DME (Digital Motor Electronics)", "2A2D00", "Passive/Sporadic"),
            ("ACSM (Crash Safety Module)", "930B0A", "Permanent")])
        self.assertEqual(p["codes"][1]["text"], "Intake camshaft position sensor short circuit to ground")
        self.assertEqual(p["ok_systems"], ["EGS (Transmission)", "DSC (Dynamic Stability Control)"])
        self.assertEqual(scan_reports.parse_pdf(bmw_pdf(kind="Post-Repair"))["kind"], "post")

    def test_year_with_month_reads_as_the_year(self):
        lines = [ln.replace("Year: 2016", "Year: 2015.07") for ln in bmw_lines()]
        self.assertEqual(scan_reports.parse_lines(lines)["year"], 2015)
        self.assertIsNone(scan_reports.parse_lines([ln.replace("Year: 2016", "Year: n/a") for ln in bmw_lines()])["year"])

    def test_not_a_pdf_reads_as_nothing(self):
        self.assertEqual(scan_reports.pdf_lines(b"<html>not found</html>"), [])
        self.assertEqual(scan_reports.parse_pdf(b"")["codes"], [])

    def test_subject_link_and_sender(self):
        info = scan_reports.parse_subject(f"BMW_{BMW_VIN}_AllSystem_20261207094110.pdf")
        self.assertEqual((info["vin"], info["make"], info["tested_at"]), (BMW_VIN, "BMW", datetime(2026, 12, 7, 9, 41, 10)))
        self.assertEqual(scan_reports.report_link(f"Your report: {BMW_URL} thanks"), BMW_URL)
        self.assertEqual(scan_reports.report_link("https://evil.example.test/x.pdf"), "")
        self.assertEqual(scan_reports.report_link("https://dbscar.com.evil.test/x.pdf"), "")
        self.assertTrue(scan_reports.from_scan_tool(SENDER))
        self.assertFalse(scan_reports.from_scan_tool("diagnostic_report@cnlaunch.com.evil.test"))

    def test_download_only_from_the_scan_tools_own_site(self):
        with self.assertRaises(ValueError):
            scan_reports._download("https://evil.example.test/a.pdf", fetch=lambda u: b"%PDF-")
        with self.assertRaises(ValueError):
            scan_reports._download("http://reports.dbscar.com/a.pdf", fetch=lambda u: b"%PDF-")

    def test_plain_words(self):
        rows = scan_reports.customer_rows(ScanReport(codes=json.dumps(scan_reports.parse_pdf(bmw_pdf())["codes"])))
        self.assertEqual([(r["module"], r["text"], r["state"]) for r in rows], [
            ("Engine", "Oxygen sensor before catalytic converter, reading doesn't make sense", "Happening now"),
            ("Engine", "Intake camshaft position sensor wire shorted to ground", "Logged earlier"),
            ("Airbags", "Seat occupancy detection, open wire or loose connection", "Happening now")])


    def test_plain_words_read_as_sentences_from_real_scans(self):
        t = scan_reports.plain_text
        self.assertEqual(t("Databus Implausible Message"), "Databus invalid message")
        self.assertEqual(t("Fresh Air Blower, Front - Current Implausible"), "Fresh Air Blower, Front - Current reading doesn't make sense")
        self.assertEqual(t("Right Rear Side Marker Lamp Bulb - Open Circuit/Short Circuit To B+"),
                         "Right Rear Side Marker Lamp Bulb - open wire or wire shorted to power")
        self.assertEqual(t("Driver's Door Contact: Short Circuit To Plus Or Open Circuit"),
                         "Driver's Door Contact: wire shorted to power or open wire or loose connection")
        self.assertEqual(t("Headlight Driver Module, Left (Over-/Undervoltage, Overtemperature)"),
                         "Headlight Driver Module, Left (voltage too high or too low, Overtemperature)")
        self.assertEqual(t("Steering Angle Sensor - No Initialization"), "Steering Angle Sensor - No Initialization")
        self.assertEqual(t("DTC Button, Continuous Operation"), "DTC Button, Continuous Operation")  # nothing to translate, left alone

    def test_system_names_from_real_scans(self):
        m = scan_reports.plain_module
        self.assertEqual(m("LMV/VTG (Transfer Case)"), "Drivetrain")  # "case" is not CAS
        self.assertEqual(m("ICM (Integrated Chassis Management)/RLM_2L (Tail Light Module, Inner Left)"), "Brakes and stability control")
        self.assertEqual(m("FRM (Footwell Module)/TSGFA (Driver Door Control Unit)"), "Lights and doors")
        self.assertEqual(m("AMP (Amplifier)"), "Radio and screen")
        self.assertEqual(m("13 Distance Regulation"), "Driver assist and parking")
        self.assertEqual(m("5F Information Electronics 1"), "Radio and screen")
        self.assertEqual(m("CAS (Car Access System - CAS/FEM/BDC)"), "Keys and locks")
        self.assertEqual(m("09 Electronic Central Electric"), "Body electrics")

    def test_a_code_listed_twice_for_one_system_shows_once(self):
        code = {"code": "U112300", "system": "13 Distance Regulation", "text": "Databus Error Value Received", "state": "Active/Static"}
        other = dict(code, system="A5 Front Sensors Driver Assistance")
        rows = scan_reports.customer_rows(ScanReport(codes=json.dumps([code, dict(code), other])))
        self.assertEqual([r["module"] for r in rows], ["Driver assist and parking", "Driver assist and parking"])
        self.assertEqual(len(rows), 2)  # same code, same words, same system: once; another system keeps its row


class _Scans(_Setup):
    def setUp(self):
        super().setUp()
        scan_reports._ready.clear()
        self.menv = patch.dict(os.environ, {"MAIL_SYNC_ENABLED": "true"})
        self.menv.start()
        self.files = {VW_URL: vw_pdf(), BMW_URL: bmw_pdf()}
        self.fetched = []
        self.sync()  # first connect: an empty mailbox, so later mail arrives as live mail

    def tearDown(self):
        self.menv.stop()
        scan_reports._ready.clear()
        super().tearDown()

    def fetch(self, url):
        self.fetched.append(url)
        return self.files[url]

    def job(self, vin, status="intake", make="BMW", model="X3", first="Dwight", token=True):
        with self.Session() as db:
            c = Customer(first_name=first, last_name="Example", phone="6025550199")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2016, make=make, model=model, vin=vin)
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status=status,
                             public_token=secrets.token_urlsafe(32) if token else None)
            db.add(ro)
            db.commit()
            return ro.id

    def email(self, mid, url=BMW_URL, vin=BMW_VIN, make="BMW", stamp="20261207094110"):
        subject = f"{make}_{vin}_AllSystem_{stamp}.pdf"
        self.fake.add(mail_fake.raw_message(mid, f"t{mid}", f"LAUNCH <{SENDER}>", subject,
                                            f"Your diagnostic report is ready: {url}",
                                            when=datetime.now(timezone.utc) - timedelta(minutes=1)))

    def run_mail(self):
        self.sync()
        with self.Session() as db:
            out = scan_reports.process_waiting(db, fetch=self.fetch)
            db.commit()
            return out

    def scans(self):
        with self.Session() as db:
            rows = db.query(ScanReport).order_by(ScanReport.id).all()
            for r in rows:
                db.expunge(r)
            return rows

    def question(self, scan_id):
        with self.Session() as db:
            task = owner_questions.find(db, task_key=f"scan:{scan_id}")
            if task is None:
                return None, {}
            db.expunge(task)
            return task, owner_questions.info(task)


class MailIntakeTests(_Scans):
    def test_one_open_job_on_the_vin_gets_it_by_itself(self):
        ro = self.job(BMW_VIN)
        self.email("m1")
        out = self.run_mail()
        self.assertEqual(out["filed"], 1)
        [scan] = self.scans()
        self.assertEqual((scan.repair_order_id, scan.status, scan.kind, scan.kind_from, scan.source),
                         (ro, "filed", "pre", "report", "email"))
        self.assertEqual(len(scan.code_list()), 3)
        self.assertEqual(self.fetched, [BMW_URL])
        self.assertIsNone(self.question(scan.id)[0])
        with self.Session() as db:
            self.assertEqual(db.get(RepairOrder, ro).mileage_in, 82815)
        self.assertEqual(self.fake.sent, [])

    def test_same_report_twice_is_kept_once(self):
        ro = self.job(BMW_VIN)
        self.email("m1")
        self.run_mail()
        self.email("m2")
        out = self.run_mail()
        self.assertEqual(out["duplicate"], 1)
        rows = self.scans()
        self.assertEqual([(r.status, r.repair_order_id) for r in rows], [("filed", ro), ("kept_out", None)])

    def test_two_open_jobs_and_neither_car_here_asks_once_then_the_answer_files_it(self):
        a = self.job(BMW_VIN)
        b = self.job(BMW_VIN)
        self.email("m1")
        out = self.run_mail()
        self.assertEqual(out["asked"], 1)
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("needs_job", None))
        task, data = self.question(scan.id)
        self.assertIn("Which job is this scan for?", json.dumps(data) + (task.title or "") + (getattr(task, "notes", "") or ""))
        labels = data["options"]
        self.assertEqual(len(labels), 3)
        self.assertEqual(labels[-1], scan_reports.KEEP_OUT)
        self.assertTrue(labels[0].startswith(f"Job {b} "))
        # Asked once: the next mailbox check doesn't ask again.
        self.run_mail()
        with self.Session() as db:
            self.assertEqual(db.query(type(task)).filter_by(project_key=f"scan:{scan.id}").count(), 1)
        with self.Session() as db:
            owner_questions.answer(db, task.id, f"Job {a} · Dwight · BMW X3"[:40], "owner")
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("filed", a))
        task, _ = self.question(scan.id)
        self.assertEqual(task.status, owner_questions.PICKED_UP)
        self.assertEqual(self.fake.sent, [])

    def test_two_open_jobs_goes_to_the_one_whose_car_is_here(self):
        self.job(BMW_VIN, status="intake")
        here = self.job(BMW_VIN, status="in_progress")
        self.email("m1")
        self.run_mail()
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("filed", here))

    def test_vin_on_no_vehicle_asks_and_picking_a_job_saves_the_vin(self):
        self.email("m1")
        self.run_mail()
        [scan] = self.scans()
        task, data = self.question(scan.id)
        # Job 9 (made-up Ford with no VIN) is offered.
        self.assertTrue(any(o.startswith("Job 9 ") for o in data["options"]))
        with self.Session() as db:
            owner_questions.answer(db, task.id, "job 9", "owner")
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("filed", 9))
        with self.Session() as db:
            self.assertEqual(db.get(Vehicle, 7).vin, BMW_VIN)

    def test_closed_job_only_offers_a_new_job_for_that_customer(self):
        old = self.job(BMW_VIN, status="delivered")
        self.email("m1")
        self.run_mail()
        [scan] = self.scans()
        task, data = self.question(scan.id)
        self.assertTrue(data["options"][0].startswith(scan_reports.NEW_JOB))
        with self.Session() as db:
            owner_questions.answer(db, task.id, data["options"][0], "owner")
        [scan] = self.scans()
        with self.Session() as db:
            new = db.get(RepairOrder, scan.repair_order_id)
            oldro = db.get(RepairOrder, old)
            self.assertNotEqual(new.id, old)
            self.assertEqual((new.status, new.customer_id, new.vehicle_id), ("intake", oldro.customer_id, oldro.vehicle_id))

    def test_not_a_customer_car_keeps_it_out(self):
        self.email("m1")
        self.run_mail()
        [scan] = self.scans()
        task, _ = self.question(scan.id)
        with self.Session() as db:
            owner_questions.answer(db, task.id, scan_reports.KEEP_OUT, "owner")
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("kept_out", None))

    def test_asked_scan_files_itself_once_its_vin_is_on_one_job(self):
        self.email("m1")
        self.run_mail()
        [scan] = self.scans()
        self.assertEqual(scan.status, "needs_job")
        ro = self.job(BMW_VIN)
        out = self.run_mail()
        self.assertEqual(out["synced"], 1)
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("filed", ro))
        task, _ = self.question(scan.id)
        self.assertNotEqual(task.status, owner_questions.WAITING)

    def test_report_it_cant_read_fails_alone_and_the_next_one_still_files(self):
        from unittest.mock import patch
        self.job(BMW_VIN)
        self.email("m1", url=BMW_URL)
        self.email("m2", url=BMW_URL.replace("bmw-report", "bmw-report-2"), stamp="20261207094111")
        self.files[BMW_URL.replace("bmw-report", "bmw-report-2")] = bmw_pdf(kind="Post-Repair")
        real = scan_reports.parse_pdf
        calls = []

        def flaky(data):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("made-up unreadable report")
            return real(data)
        with patch.object(scan_reports, "parse_pdf", flaky):
            out = self.run_mail()
        self.assertEqual((out["failed"], out["filed"]), (1, 1), (out, [(s.status, s.source_url, s.last_error) for s in self.scans()]))
        self.assertEqual(sorted(s.status for s in self.scans()), ["failed", "filed"])

    def test_download_failure_retries_then_gives_up(self):
        self.job(BMW_VIN)
        self.email("m1")
        self.files[BMW_URL] = b"<html>Not found</html>"
        self.run_mail()
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.tries), ("waiting", 1))
        with self.Session() as db:
            row = db.get(ScanReport, scan.id)
            row.tries = scan_reports.MAX_TRIES - 1
            row.next_try_at = None
            db.commit()
        self.run_mail()
        [scan] = self.scans()
        self.assertEqual(scan.status, "failed")

    def test_pre_then_post_by_order_and_codes_compared(self):
        ro = self.job(BMW_VIN)
        self.files[BMW_URL] = text_pdf([l for l in bmw_lines() if l != "Pre-Repair"])
        self.email("m1")
        self.run_mail()
        post_url = "https://reports.dbscar.com/file/bmw-after.pdf"
        self.files[post_url] = text_pdf([l for l in bmw_lines(second=False, when="2026-12-07 15:02:00") if l != "Pre-Repair"])
        self.email("m2", url=post_url, stamp="20261207150200")
        self.run_mail()
        rows = self.scans()
        self.assertEqual([(r.kind, r.kind_from, r.repair_order_id) for r in rows], [("pre", "order", ro), ("post", "order", ro)])
        with self.Session() as db:
            p = scan_reports.pair(scan_reports.for_job(db, ro))
            self.assertEqual((p["pre"].id, p["post"].id), (rows[0].id, rows[1].id))
            self.assertEqual(p["compare"]["pre"], {"130308": "Still there", "2A2D00": "Cleared", "930B0A": "Still there"})

    def test_history_import_files_old_emails_and_is_safe_to_run_twice(self):
        ro = self.job(VW_VIN, make="Volkswagen", model="Tiguan")
        old = datetime.now(timezone.utc) - timedelta(days=2)
        self.fake.add(mail_fake.raw_message("h1", "th1", f"LAUNCH <{SENDER}>", f"VOLKSWAGEN_{VW_VIN}_Codes_20261205130703.pdf",
                                            f"Report: {VW_URL}", when=old), record=False)
        with self.Session() as db:
            first = scan_reports.import_mail(db, fetch=self.fetch)
            db.commit()
        self.assertEqual((first["new"], first["filed"]), (1, 1))
        with self.Session() as db:
            again = scan_reports.import_mail(db, fetch=self.fetch)
            db.commit()
        self.assertEqual((again["new"], again["already"], again["filed"]), (0, 1, 0))
        [scan] = self.scans()
        self.assertEqual((scan.repair_order_id, scan.source, scan.vin), (ro, "import", VW_VIN))
        self.assertEqual(self.fake.sent, [])


class PageTests(_Scans):
    def filed_scan(self, ro, pdf=None, kind=None):
        with self.Session() as db:
            scan = ScanReport(status="waiting", source="upload")
            db.add(scan)
            db.flush()
            scan_reports.read_file(db, scan, pdf or bmw_pdf(), "scan.pdf", "application/pdf")
            if kind:
                scan.kind, scan.kind_from = kind, "staff"
            scan_reports.file_to(db, scan, db.get(RepairOrder, ro), "test")
            db.commit()
            return scan.id

    def test_job_card_shows_pre_and_post_side_by_side(self):
        ro = self.job(BMW_VIN)
        pre = self.filed_scan(ro)
        post = self.filed_scan(ro, bmw_pdf(kind="Post-Repair", second=False, when="2026-12-07 15:00:00"))
        client = self.sign_in("owner")
        page = client.get(f"/ro/{ro}")
        self.assertEqual(page.status_code, 200)
        html = page.text
        self.assertIn('id="scans"', html)
        self.assertIn("Pre-scan", html)
        self.assertIn("Post-scan", html)
        self.assertIn("2A2D00", html)
        self.assertIn("Cleared", html)
        self.assertIn(f"/ro/{ro}/scans/{pre}", html)
        self.assertIn(f"/ro/{ro}/scans/{post}", html)
        pdf = client.get(f"/ro/{ro}/scans/{pre}")
        self.assertEqual((pdf.status_code, pdf.headers["content-type"]), (200, "application/pdf"))

    def test_customer_link_shows_plain_words_and_leaves_hidden_scans_out(self):
        ro = self.job(BMW_VIN)
        pre = self.filed_scan(ro)
        with self.Session() as db:
            token = db.get(RepairOrder, ro).public_token
        public = self.sign_in("owner")
        public.cookies.clear()
        html = public.get(f"/status/{token}").text
        self.assertIn('id="scan"', html)
        self.assertIn("Before repair", html)
        self.assertIn("Airbags", html)
        self.assertIn("reading doesn&#39;t make sense", html)
        self.assertIn("Coming once the work is done", html)
        self.assertEqual(public.get(f"/status/{token}/scans/{pre}").status_code, 200)
        self.assertEqual(public.get(f"/status/wrong-token/scans/{pre}").status_code, 404)
        # Hide it: gone from the customer's page and its file.
        staff = self.sign_in("owner")
        self.assertEqual(staff.post(f"/ro/{ro}/scans/{pre}/hide", data={"hidden": "1"}).status_code, 303)
        html = public.get(f"/status/{token}").text
        self.assertNotIn('id="scan"', html)
        self.assertEqual(public.get(f"/status/{token}/scans/{pre}").status_code, 404)

    def test_customer_link_folds_a_long_list_and_says_when_no_after_scan_came(self):
        ro = self.job(BMW_VIN, status="complete")
        pre = self.filed_scan(ro)
        codes = [{"code": f"80{n:04X}", "system": "FRM (Footwell Module)", "text": f"Door Contact {n}: Undervoltage", "state": ""}
                 for n in range(12)]
        with self.Session() as db:
            db.get(ScanReport, pre).codes = json.dumps(codes)
            token = db.get(RepairOrder, ro).public_token
            db.commit()
        public = self.sign_in("owner")
        public.cookies.clear()
        html = public.get(f"/status/{token}").text
        self.assertIn("12 codes", html)
        self.assertIn("Show all 12 codes", html)
        first, rest = html.split("Show all 12 codes", 1)
        self.assertEqual(first.count('data-code="'), 10)  # ten show, the other two wait behind Show all
        self.assertEqual(rest.split("</details>")[0].count('data-code="'), 2)
        self.assertIn("No after-repair scan on file.", html)  # the job is done, so nothing is "coming"
        self.assertNotIn("Coming once the work is done", html)

    def test_swap_move_and_upload(self):
        ro = self.job(BMW_VIN)
        other = self.job(VW_VIN, make="Volkswagen", model="Tiguan")
        client = self.sign_in("office")
        x3 = bmw_pdf()
        r = client.post(f"/ro/{ro}/scans", files={"file": ("x3.pdf", x3, "application/pdf")})
        self.assertEqual(r.status_code, 303)
        [scan] = self.scans()
        self.assertEqual((scan.repair_order_id, scan.source, scan.kind), (ro, "upload", "pre"))
        r = client.post(f"/ro/{ro}/scans", files={"file": ("x3.pdf", x3, "application/pdf")})
        self.assertIn("scan_error", r.headers["location"])
        self.assertEqual(len(self.scans()), 1)
        client.post(f"/ro/{ro}/scans/{scan.id}/kind", data={"kind": "post"})
        self.assertEqual(self.scans()[0].kind, "post")
        r = client.post(f"/ro/{ro}/scans/{scan.id}/move", data={"job": str(other)})
        self.assertTrue(r.headers["location"].startswith(f"/ro/{other}"))
        self.assertEqual(self.scans()[0].repair_order_id, other)
        # A VW report uploaded on the BMW job warns about the VIN.
        r = client.post(f"/ro/{ro}/scans", files={"file": ("vw.pdf", vw_pdf(), "application/pdf")})
        self.assertIn("scan_note", r.headers["location"])
        r = client.post(f"/ro/{ro}/scans", files={"file": ("x.txt", b"hello", "text/plain")})
        self.assertIn("scan_error", r.headers["location"])

    def test_waiting_page_files_a_scan_and_signed_out_people_get_nothing(self):
        self.email("m1")
        self.run_mail()
        [scan] = self.scans()
        anon = self.sign_in("owner")
        anon.cookies.clear()
        self.assertIn(anon.get(f"/scans/{scan.id}").status_code, (303, 401))
        client = self.sign_in("office")
        page = client.get(f"/scans/{scan.id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(scan_reports.KEEP_OUT, page.text)
        r = client.post(f"/scans/{scan.id}/file", data={"job": "9"})
        self.assertEqual(r.status_code, 303)
        [scan] = self.scans()
        self.assertEqual((scan.status, scan.repair_order_id), ("filed", 9))
        task, _ = self.question(scan.id)
        self.assertNotEqual(task.status, owner_questions.WAITING)

    def test_tech_can_upload_view_and_mark_but_not_hide_or_move(self):
        ro = self.job(BMW_VIN, status="in_progress")
        with self.Session() as db:
            from app.models import User
            from test_mail_inbox import PASSWORD, hash_password
            db.add(User(id=3, username="tech", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()
        tech = self.sign_in("tech")
        r = tech.post(f"/ro/{ro}/scans", files={"file": ("x3.pdf", bmw_pdf(), "application/pdf")})
        self.assertEqual(r.status_code, 303, r.text)
        [scan] = self.scans()
        self.assertEqual(tech.get(f"/ro/{ro}/scans/{scan.id}").status_code, 200)
        self.assertEqual(tech.post(f"/ro/{ro}/scans/{scan.id}/kind", data={"kind": "post"}).status_code, 303)
        self.assertEqual(tech.post(f"/ro/{ro}/scans/{scan.id}/hide", data={"hidden": "1"}).status_code, 403)
        self.assertEqual(tech.post(f"/ro/{ro}/scans/{scan.id}/move", data={"job": "9"}).status_code, 403)
        page = tech.get(f"/ro/{ro}").text
        self.assertIn('id="scans"', page)
        self.assertNotIn("Hide from customer", page)
        self.assertEqual(self.scans()[0].kind, "post")

    def test_card_left_out_until_the_table_exists(self):
        ro = self.job(BMW_VIN)
        ScanReport.__table__.drop(self.engine)
        scan_reports._ready.clear()
        page = self.sign_in("owner").get(f"/ro/{ro}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('id="scans"', page.text)
        self.sync()  # mail still works


if __name__ == "__main__":
    unittest.main()
