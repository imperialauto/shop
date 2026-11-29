"""Live check of the shops test copy through its public address. Made-up data only.

Runs in the test copy's own container so its access code never leaves Railway.
It needs PREVIEW_RUN_SHOPS_CHECK=true and does nothing outside preview mode.
It signs up one made-up shop, sets its brake prices and approval terms, and opens its booking page,
then checks Imperial's own pages are unchanged. Nothing is texted or emailed: the test copy has no keys.
"""
import os
import random
import re
import secrets
import threading
import time

import httpx

from app.public_site import preview_code, preview_mode


def log(ok: bool, name: str, detail: str = ""):
    print(f"SHOPS_CHECK {'PASS' if ok else 'FAIL'} {name} {detail}"[:300], flush=True)


def run(base: str):
    tag = random.randint(1000, 9999)
    name = f"Check Brake Shop {tag}"
    slug = f"check-brake-shop-{tag}"
    password = secrets.token_urlsafe(18)
    client = httpx.Client(base_url=base, timeout=30)

    def gate():
        assert client.post("/preview-access", data={"code": preview_code()}).status_code == 303

    def signup_page():
        page = client.get("/start-shop")
        assert page.status_code == 200, page.status_code
        assert 'name="username"' in page.text

    def signup():
        form = {"name": name, "kind": "both", "phone": "6025550142", "timezone": "America/New_York",
                "owner_name": "Check Owner", "username": f"checkshop{tag}", "password": password,
                "password_again": password, "shop_rate": "120", "mobile_rate": "140", "tax_percent": "8.6",
                "track_arrivals": "on"}
        made = client.post("/start-shop", data=form)
        assert made.status_code == 303 and made.headers["location"] == "/shop/setup?welcome=1", made.headers.get("location")
        again = client.post("/start-shop", data=form)
        assert again.headers.get("location") == "/start-shop?error=taken", again.headers.get("location")

    def setup():
        page = client.get("/shop/setup")
        assert page.status_code == 200, page.status_code
        assert "Approval page terms" in page.text and 'name="brake_suv"' in page.text
        form = {"name": name, "kind": "both", "timezone": "America/New_York", "phone": "6025550142", "tax_percent": "8.6",
                "minutes_brake-pads-rotors": "120", "brake_sedan": "189", "brake_suv": "209", "brake_pickup": "239",
                "mobile_brake-pads-rotors": "on", "terms_on": "on",
                "terms_text": "Made-up terms: storage after 3 days.\n\nDeposits are not refundable once parts are ordered."}
        for day in range(6):
            form.update({f"open_{day}": "on", f"opens_{day}": "08:00", f"closes_{day}": "17:00"})
        from app.pricing import RATE_LABELS
        for key in RATE_LABELS:
            form[f"rate_{key}"] = "120"
        saved = client.post("/shop/setup", data=form)
        assert saved.headers.get("location") == "/shop/setup?saved=1", saved.headers.get("location")
        assert "Deposits are not refundable" in client.get("/shop/setup").text
        client.get("/logout")

    def shop_site():
        opened = client.get(f"/s/{slug}")
        assert opened.status_code == 303 and opened.headers["location"] == "/site/", opened.status_code
        home = client.get("/site/")
        assert home.status_code == 200 and name in home.text, home.status_code
        assert "Suite 508" not in home.text and "(480) 914-4144" not in home.text

    def shop_booking():
        page = client.get("/site/book?service=brake-pads-rotors")
        assert page.status_code == 200, page.status_code
        assert "Eastern time" in page.text, "time zone label"
        assert "189" in page.text and "209" in page.text and "239" in page.text, "brake prices"
        assert "Suite 508" not in page.text

    def seeded_shop():
        assert client.get("/s/test-mobile").status_code == 303
        assert "Test Mobile Mechanic" in client.get("/site/").text

    def imperial():
        back = client.get("/s/imperial")
        assert back.status_code == 303, f"/s/imperial {back.status_code}"
        home = client.get("/site/")
        assert home.status_code == 200, f"home {home.status_code}"
        assert "Suite 508" in home.text, "home has no Suite 508"
        assert name not in home.text, "home still shows the made-up shop"
        book = client.get("/site/book?service=brake-pads-rotors")
        assert book.status_code == 200, f"book {book.status_code} {book.headers.get('location')}"
        label = re.search(r"Times are ([A-Za-z ]+)\.", book.text)
        alert = re.search(r'class="alert[^"]*"[^>]*>(.*?)</p>', book.text, re.S)
        alert_text = re.sub(r"<[^>]+>", "", alert.group(1)).strip()[:120] if alert else "no alert"
        assert "Arizona time" in book.text, f"book label {label.group(1) if label else 'none'}; {alert_text}"

    for label, action in (("access code", gate), ("sign-up page", signup_page), ("sign-up", signup),
                          ("brake prices and terms", setup), ("shop's own site", shop_site),
                          ("shop's own booking page", shop_booking), ("seeded test shop", seeded_shop),
                          ("Imperial unchanged", imperial)):
        try:
            action()
            log(True, label)
        except Exception as error:  # noqa: BLE001
            log(False, label, f"{type(error).__name__} {str(error)[:160]}")
    print(f"SHOPS_CHECK DONE slug={slug}", flush=True)


def start():
    if not preview_mode() or os.getenv("PREVIEW_RUN_SHOPS_CHECK") != "true":
        return
    domain = os.environ["RAILWAY_PUBLIC_DOMAIN"]

    def later():
        time.sleep(20)
        run(f"https://{domain}")
    threading.Thread(target=later, daemon=True).start()
