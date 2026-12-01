"""Fast page loads: local Tailwind/htmx, cached /static files with ?v= cache-busting, gzip,
and the security headers still on. Made-up records only."""
import hashlib
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import fixture_environment  # noqa: F401
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import StreamingResponse
from starlette.routing import Route

from app import business_settings, calendar_feed
from app.auth import hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Customer, RepairOrder, User, Vehicle
from app.static_assets import UNVERSIONED_CACHE, VERSIONED_CACHE, static_v

PASSWORD = "fixture-password-1"
STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


class StaticDelivery(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        business_settings.clear_cache()
        with self.Session() as db:
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(Customer(id=1, first_name="Avery", last_name="Sample", phone="+16025550100"))
            db.flush()
            db.add(Vehicle(id=1, customer_id=1, year=2009, make="Chevrolet", model="Impala"))
            db.flush()
            db.add(RepairOrder(id=1, customer_id=1, vehicle_id=1, status="diagnosing", public_token="t1"))
            db.commit()

        def override():
            with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = override
        self.read_only, app.state.read_only = app.state.read_only, False
        self.calendar = patch.object(calendar_feed, "upcoming", return_value=[])
        self.calendar.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.calendar.stop()
        app.dependency_overrides.pop(get_db, None)
        app.state.read_only = self.read_only
        business_settings.clear_cache()
        self.engine.dispose()

    def signed_in(self):
        client = TestClient(app)
        client.post("/login", data={"username": "owner", "password": PASSWORD})
        return client

    def test_pages_use_local_tailwind_and_htmx(self):
        client = self.signed_in()
        tw_v = hashlib.sha256((STATIC / "tw.css").read_bytes()).hexdigest()[:10]
        for path in ("/dashboard", "/ro/", "/ro/1"):
            with self.subTest(path=path):
                page = client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn(f'href="/static/tw.css?v={tw_v}"', page.text)
                self.assertRegex(page.text, r'src="/static/vendor/htmx\.min\.js\?v=[0-9a-f]{10}"')
                self.assertNotIn("cdn.tailwindcss.com", page.text)
                self.assertNotIn("unpkg.com", page.text)
                # tw.css comes last in <head>, where the Play CDN injected its styles
                head = page.text.split("</head>")[0]
                self.assertTrue(head.rstrip().endswith(f'<link rel="stylesheet" href="/static/tw.css?v={tw_v}">'))
        login = self.client.get("/login")
        self.assertNotIn("cdn.tailwindcss.com", login.text)
        self.assertNotIn("unpkg.com", login.text)

    def test_versioned_static_is_cached_for_a_week_and_unversioned_revalidates(self):
        res = self.client.get(f"/static/tw.css?v={static_v('tw.css')}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["cache-control"], VERSIONED_CACHE)
        self.assertIn("max-age=604800", VERSIONED_CACHE)
        plain = self.client.get("/static/imperial.css")
        self.assertEqual(plain.headers["cache-control"], UNVERSIONED_CACHE)
        self.assertIn("etag", plain.headers)
        again = self.client.get("/static/imperial.css", headers={"If-None-Match": plain.headers["etag"]})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(self.client.get("/static/nope.css").status_code, 404)

    def test_static_v_follows_file_contents_and_stays_inside_static(self):
        self.assertEqual(static_v("vendor/htmx.min.js"),
                         hashlib.sha256((STATIC / "vendor" / "htmx.min.js").read_bytes()).hexdigest()[:10])
        self.assertEqual(static_v("../main.py"), "")
        self.assertEqual(static_v("missing.css"), "")

    def test_gzip_on_html_css_js(self):
        for path in ("/login", "/static/tw.css", "/static/vendor/htmx.min.js"):
            with self.subTest(path=path):
                res = self.client.get(path, headers={"Accept-Encoding": "gzip"})
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.headers.get("content-encoding"), "gzip")
        plain = self.client.get("/static/tw.css", headers={"Accept-Encoding": "identity"})
        self.assertNotIn("content-encoding", plain.headers)

    def test_security_headers_still_set(self):
        res = self.client.get("/login", headers={"Accept-Encoding": "gzip"})
        self.assertIn("default-src 'self'", res.headers["content-security-policy"])
        self.assertEqual(res.headers["x-content-type-options"], "nosniff")
        self.assertEqual(res.headers["referrer-policy"], "same-origin")
        css = self.client.get("/static/tw.css")
        self.assertEqual(css.headers["x-content-type-options"], "nosniff")
        self.assertIn("content-security-policy", css.headers)

    def test_event_streams_are_not_gzipped(self):
        """Server-sent events must reach the browser as they're sent, not buffered for gzip."""
        gzip = [m for m in app.user_middleware if m.cls is GZipMiddleware]
        self.assertEqual(len(gzip), 1)
        self.assertEqual(gzip[0].kwargs.get("minimum_size"), 1000)

        async def events(request):
            async def gen():
                for i in range(3):
                    yield f"data: {'x' * 600} {i}\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")

        mini = Starlette(routes=[Route("/events", events)])
        mini.add_middleware(GZipMiddleware, *gzip[0].args, **gzip[0].kwargs)
        res = TestClient(mini).get("/events", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("content-encoding", res.headers)
        self.assertEqual(len(re.findall(r"^data: ", res.text, re.M)), 3)


if __name__ == "__main__":
    unittest.main()
