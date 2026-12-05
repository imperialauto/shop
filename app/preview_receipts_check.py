"""Live check of AutoZone receipt upload on a disposable preview, through its public address. Made-up data only.

Runs in the preview's own container so its access code and owner password never leave Railway.
It needs PREVIEW_RUN_RECEIPTS_CHECK=true and does nothing outside preview mode. Each run adds one made-up job
("Receiptcheck") with part lines, then uploads made-up AutoZone-style PDFs against it.
"""
import os
import random
import secrets
import threading
import time

import httpx

from app.public_site import preview_code, preview_mode


def log(ok: bool, name: str, detail: str = ""):
    print(f"RECEIPTS_CHECK {'PASS' if ok else 'FAIL'} {name} {detail}"[:240], flush=True)


LINES = (("Rear shocks MS34-31422B", 38.49), ("Front shocks TS34-31351B", 45), ("Oil change 5W-30 dexos", 79.99),
         ("RTV gasket maker", 12.99), ("Timing chain kit 9-0738SWP", 640), ("Battery 78DT", 249.99))


def make_job() -> int:
    from app.database import SessionLocal
    from app.models import Customer, LineItem, RepairOrder, Vehicle
    with SessionLocal() as db:
        customer = Customer(first_name="Rory", last_name="Receiptcheck", phone=f"(602) 555-0{random.randint(100, 999)}",
                            email="rory@example.com")
        db.add(customer)
        db.flush()
        vehicle = Vehicle(customer_id=customer.id, year=2005, make="Cadillac", model="Escalade",
                          vin=f"TESTVINRECEIPT{random.randint(100, 999)}", mileage=150000)
        db.add(vehicle)
        db.flush()
        order = RepairOrder(customer_id=customer.id, vehicle_id=vehicle.id, status="in_progress",
                            concern="Made-up preview job for the receipts check.", public_token=secrets.token_urlsafe(32))
        db.add(order)
        db.flush()
        for desc, price in LINES:
            db.add(LineItem(repair_order_id=order.id, description=desc, item_type="part", quantity=1, unit_price=price,
                            approval="approved"))
        db.commit()
        return order.id


def run(base: str, client=None):
    from tests import autozone_fixture as az
    from app import po_numbers
    pdf = "application/pdf"
    client = client or httpx.Client(base_url=base, timeout=60, headers={"origin": base})
    stamp = str(random.randint(10**10, 10**11 - 1))
    state = {}

    def sign_in():
        assert client.post("/preview-access", data={"code": preview_code()}).status_code == 303
        login = client.post("/login", data={"username": "preview-owner", "password": os.environ["PREVIEW_OWNER_PASSWORD"]})
        assert login.status_code in (302, 303), login.status_code
        page = client.get("/ro/receipts")
        assert page.status_code == 200 and "Match parts receipts" in page.text, (page.status_code, login.headers.get("location"))
        state["job"] = make_job()
        state["po"] = po_numbers.for_job(state["job"])

    def one_pdf():
        r = client.post("/ro/receipts", files=[("files", ("inv.pdf", az.pdf(invoice=stamp, po=state["po"]), pdf))])
        assert r.status_code == 303 and r.headers["location"].startswith(f"/ro/{state['job']}?receipt=matched"), \
            r.headers.get("location")
        page = client.get(f"/ro/{state['job']}").text
        for text in ("2 parts to check against this job", "&#36;0.84 under cost each", "6 parts bought",
                     f"Invoice {stamp}", "Cores AutoZone says are still owed"):
            assert text in page, text

    def duplicate():
        r = client.post("/ro/receipts", files=[("files", ("again.pdf", az.pdf(invoice=stamp, po=state["po"]), pdf))])
        assert "already%20saved" in r.headers.get("location", ""), r.headers.get("location")

    def not_matched():
        r = client.post("/ro/receipts", files=[("files", ("x.pdf", az.pdf(invoice=stamp + "1", po="ZACK"), pdf))])
        assert r.headers.get("location", "").startswith("/ro/receipts?saved=unmatched"), r.headers.get("location")
        page = client.get("/ro/receipts").text
        assert "Not matched yet" in page and stamp + "1" in page
        import re
        waiting = re.findall(r'/ro/receipts/unmatched/(\d+)/assign', page)
        assert waiting
        moved = client.post(f"/ro/receipts/unmatched/{waiting[0]}/assign", data={"po": state["po"]})
        assert moved.status_code == 303
        assert f"Invoice {stamp}1" in client.get(f"/ro/{state['job']}").text

    def batch():
        files = [("files", (f"b{n}.pdf", az.pdf(invoice=stamp + str(n + 2), po=state["po"] if n else "NOPE"), pdf))
                 for n in range(3)] + [("files", ("note.txt", b"hello", "text/plain"))]
        r = client.post("/ro/receipts", files=files)
        assert r.status_code == 200 and "2 on jobs · 1 not matched yet · 1 not saved" in r.text, r.status_code

    for name, action in (("sign in", sign_in), ("one AutoZone PDF", one_pdf), ("duplicate refused", duplicate),
                         ("not matched yet", not_matched), ("batch of four", batch)):
        try:
            action()
            log(True, name)
        except Exception as error:  # noqa: BLE001
            log(False, name, f"{type(error).__name__} {str(error)[:120]}")
            if name == "sign in":
                break
    print("RECEIPTS_CHECK DONE", flush=True)


def start():
    if not preview_mode() or os.getenv("PREVIEW_RUN_RECEIPTS_CHECK") != "true":
        return
    domain = os.environ["RAILWAY_PUBLIC_DOMAIN"]

    def later():
        time.sleep(25)
        run(f"https://{domain}")
    threading.Thread(target=later, daemon=True).start()
