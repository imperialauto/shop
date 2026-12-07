"""Live check of scan reports on a disposable preview, through its public address. Made-up data only.

Runs in the preview's own container so its access code and owner password never leave Railway. It needs
PREVIEW_RUN_SCANS_CHECK=true and does nothing outside preview mode. It uses the made-up scan jobs that
preview_seed.seed_scans() made (Avery's BMW, Jordan's VW with two open jobs, Morgan's Audi with only a closed
job, Riley's Kia with no VIN on file) and prints one PASS or FAIL line per outcome.
"""
import os
import re
import secrets
import threading
import time

import httpx

from app.public_site import preview_code, preview_mode


def log(ok: bool, name: str, detail: str = ""):
    print(f"SCANS_CHECK {'PASS' if ok else 'FAIL'} {name} {detail}"[:300], flush=True)


def _db():
    from app.database import SessionLocal
    return SessionLocal()


def _job_for(vin: str | None, first: str, status: str | None = None) -> list[int]:
    from app.models import Customer, RepairOrder, Vehicle
    with _db() as db:
        q = (db.query(RepairOrder.id).join(Vehicle, RepairOrder.vehicle_id == Vehicle.id)
             .join(Customer, RepairOrder.customer_id == Customer.id)
             .filter(Customer.first_name == first, Customer.last_name == "Sample"))
        if vin:
            q = q.filter(Vehicle.vin == vin)
        if status:
            q = q.filter(RepairOrder.status == status)
        return [r[0] for r in q.order_by(RepairOrder.id).all()]


def _scan(vin: str):
    from app.scan_reports import ScanReport
    with _db() as db:
        s = db.query(ScanReport).filter(ScanReport.vin == vin).order_by(ScanReport.id).first()
        return None if s is None else {"id": s.id, "status": s.status, "ro": s.repair_order_id, "q": s.question_id}


def _options(question_id: int) -> list[str]:
    from app import owner_questions
    from app.imperial_task_model import ImperialTask
    with _db() as db:
        task = db.get(ImperialTask, question_id)
        return list(owner_questions.info(task).get("options") or []) if task else []


def run(base: str, new_client=None):
    from app import preview_seed
    new_client = new_client or (lambda: httpx.Client(base_url=base, timeout=60, headers={"origin": base},
                                                     follow_redirects=False))
    client = new_client()
    state: dict = {}

    def sign_in():
        assert client.post("/preview-access", data={"code": preview_code()}).status_code == 303
        login = client.post("/login", data={"username": "preview-owner", "password": os.environ["PREVIEW_OWNER_PASSWORD"]})
        assert login.status_code in (302, 303), login.status_code
        bmw = _job_for("5UXTEST0000000001", "Avery")
        assert bmw, "no made-up BMW job"
        state["bmw"] = bmw[0]

    def bmw_side_by_side():
        html = client.get(f"/ro/{state['bmw']}").text
        for text in ('id="scans"', 'data-kind="pre"', 'data-kind="post"', "Pre-scan · ", "Post-scan · ", "Cleared",
                     "grid-template-columns:1fr 1fr", "Hide from customer"):
            assert text in html, text
        pre = re.search(r'data-scan="(\d+)" data-kind="pre"', html)
        state["pre"] = int(pre.group(1))
        pdf = client.get(f"/ro/{state['bmw']}/scans/{state['pre']}")
        assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf", pdf.status_code

    def customer_link_plain_words():
        from app.models import RepairOrder
        with _db() as db:
            token = db.get(RepairOrder, state["bmw"]).public_token
        public = new_client()
        assert public.post("/preview-access", data={"code": preview_code()}).status_code == 303
        html = public.get(f"/status/{token}").text
        for text in ('id="scan"', "Before repair", "After repair", "Cleared", "Oxygen sensor", "See the full scan report"):
            assert text in html, text
        assert public.get(f"/status/{token}/scans/{state['pre']}").status_code == 200
        assert client.post(f"/ro/{state['bmw']}/scans/{state['pre']}/hide", data={"hidden": "1"}).status_code == 303
        html = public.get(f"/status/{token}").text
        assert "Before repair" not in html, "hidden pre-scan still on the customer's link"
        assert public.get(f"/status/{token}/scans/{state['pre']}").status_code == 404
        assert client.post(f"/ro/{state['bmw']}/scans/{state['pre']}/hide", data={"hidden": "0"}).status_code == 303
        assert "Before repair" in public.get(f"/status/{token}").text

    def asks_once():
        from app import scan_reports
        from app.scan_reports import ScanReport
        with _db() as db:
            asked = db.query(ScanReport).filter(ScanReport.status == "needs_job").count()
            qs = {s.question_id for s in db.query(ScanReport).filter(ScanReport.status == "needs_job")}
        assert asked == 3 and len(qs) == 3 and None not in qs, (asked, qs)
        with _db() as db:
            scan_reports.process_waiting(db)
            db.commit()
            again = {s.question_id for s in db.query(ScanReport).filter(ScanReport.status == "needs_job")}
        assert again == qs, "asked a second time"
        page = client.get("/questions")
        assert page.status_code == 200 and "Scan report" in page.text, page.status_code

    def vw_two_jobs():
        jobs = _job_for("3VVTEST0000000002", "Jordan")
        scan = _scan("3VVTEST0000000002")
        opts = _options(scan["q"])
        pick = next(o for o in opts if o.startswith(f"Job {jobs[-1]} "))
        r = client.post(f"/questions/{scan['q']}", data={"answer": pick})
        assert r.status_code == 303, r.status_code
        scan = _scan("3VVTEST0000000002")
        assert scan["status"] == "filed" and scan["ro"] == jobs[-1], scan
        assert 'data-kind="pre"' in client.get(f"/ro/{jobs[-1]}").text

    def audi_new_job():
        closed = _job_for("WA1TEST0000000004", "Morgan", "delivered")
        scan = _scan("WA1TEST0000000004")
        opts = _options(scan["q"])
        assert opts and opts[0].startswith("Start a new job for Morgan"), opts
        assert client.post(f"/questions/{scan['q']}", data={"answer": opts[0]}).status_code == 303
        scan = _scan("WA1TEST0000000004")
        assert scan["status"] == "filed" and scan["ro"] not in closed, scan
        assert _job_for("WA1TEST0000000004", "Morgan", "intake") == [scan["ro"]]

    def kia_saves_vin():
        job = _job_for(None, "Riley")[0]
        scan = _scan("KNDTEST0000000003")
        opts = _options(scan["q"])
        pick = next(o for o in opts if o.startswith(f"Job {job} "))
        assert client.post(f"/questions/{scan['q']}", data={"answer": pick}).status_code == 303
        scan = _scan("KNDTEST0000000003")
        assert scan["status"] == "filed" and scan["ro"] == job, scan
        assert _job_for("KNDTEST0000000003", "Riley") == [job], "VIN not saved on the Kia"

    def upload():
        pdf = preview_seed._scan_pdf("Post-Repair", "BMW", "X3 xDrive28i", 2016, "5UXTEST0000000001", 82830,
                                     time.strftime("%m/%d/%Y %H:%M"), [("DME (Digital Motor Electronics)", [])])
        r = client.post(f"/ro/{state['bmw']}/scans", files={"file": ("x3.pdf", pdf, "application/pdf")})
        assert r.status_code == 303 and "scan_saved" in r.headers.get("location", ""), r.headers.get("location")
        bad = client.post(f"/ro/{state['bmw']}/scans", files={"file": ("x.txt", b"hello", "text/plain")})
        assert "scan_error" in bad.headers.get("location", ""), bad.headers.get("location")

    def tech_limits():
        from app.auth import hash_password
        from app.models import User
        password = secrets.token_urlsafe(24)
        with _db() as db:
            user = db.query(User).filter(User.username == "scans-check-tech").first()
            if user is None:
                user = User(username="scans-check-tech", full_name="Scan Check Tech", role="tech")
                db.add(user)
            user.password_hash = hash_password(password)
            db.commit()
        tech = new_client()
        assert tech.post("/preview-access", data={"code": preview_code()}).status_code == 303
        assert tech.post("/login", data={"username": "scans-check-tech", "password": password}).status_code in (302, 303)
        html = tech.get(f"/ro/{state['bmw']}").text
        assert 'id="scans"' in html and "Hide from customer" not in html and "Move to another job" not in html
        assert tech.post(f"/ro/{state['bmw']}/scans/{state['pre']}/hide", data={"hidden": "1"}).status_code == 403
        assert tech.post(f"/ro/{state['bmw']}/scans/{state['pre']}/kind", data={"kind": "pre"}).status_code == 303
        assert tech.get(f"/ro/{state['bmw']}/scans/{state['pre']}").status_code == 200

    for name, action in (("sign in", sign_in), ("BMW pre and post side by side", bmw_side_by_side),
                         ("customer link plain words, hide removes", customer_link_plain_words),
                         ("asks once", asks_once), ("VW two open jobs: answer files it", vw_two_jobs),
                         ("Audi closed job: answer starts a new job", audi_new_job),
                         ("Kia no VIN: answer files it and saves the VIN", kia_saves_vin),
                         ("upload a scan", upload), ("tech can view and mark, not hide", tech_limits)):
        try:
            action()
            log(True, name)
        except Exception as error:  # noqa: BLE001
            log(False, name, f"{type(error).__name__} {str(error)[:200]}")
            if name == "sign in":
                break
    print("SCANS_CHECK DONE", flush=True)


def start():
    if not preview_mode() or os.getenv("PREVIEW_RUN_SCANS_CHECK") != "true":
        return
    domain = os.environ["RAILWAY_PUBLIC_DOMAIN"]

    def later():
        time.sleep(25)
        run(f"https://{domain}")
    threading.Thread(target=later, daemon=True).start()
