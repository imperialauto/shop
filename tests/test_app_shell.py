"""The phone-app shell: service worker, offline screen, install files, in-place page loads.
Made-up data, private database."""
import glob
import json
import os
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
from app.models import User

PASSWORD = "fixture-password-1"
ROOT = os.path.join(os.path.dirname(__file__), "..", "app")


class AppShellTests(unittest.TestCase):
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
            db.add(User(id=1, username="owner", password_hash=hash_password(PASSWORD), role="owner"))
            db.add(User(id=2, username="tech", password_hash=hash_password(PASSWORD), role="tech"))
            db.commit()

    def tearDown(self):
        app.state.read_only = self.read_only
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    def login(self, name):
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"username": name, "password": PASSWORD})
        return client

    def test_service_worker_served_from_root_without_sign_in(self):
        res = TestClient(app).get("/sw.js")
        self.assertEqual(res.status_code, 200)
        self.assertIn("javascript", res.headers["content-type"])
        self.assertEqual(res.headers.get("service-worker-allowed"), "/")
        self.assertIn("no-cache", res.headers.get("cache-control", ""))
        self.assertIn('addEventListener("push"', res.text)

    def test_service_worker_never_caches_pages(self):
        sw = open(os.path.join(ROOT, "static", "sw.js")).read()
        # Pages go to the network; only /static/ files are kept.
        navigate = sw.split('if (req.mode === "navigate")', 1)[1].split("if (isStatic(url))", 1)[0]
        self.assertNotIn("cache.put", navigate)
        self.assertIn('url.pathname.indexOf("/static/") === 0', sw)

    def test_offline_page_is_public_and_private_free(self):
        res = TestClient(app).get("/offline")
        self.assertEqual(res.status_code, 200)
        self.assertIn("No connection", res.text)
        # A signed-in tech can open it too.
        self.assertEqual(self.login("tech").get("/offline").status_code, 200)

    def test_manifest_and_icons(self):
        manifest = json.load(open(os.path.join(ROOT, "static", "manifest.webmanifest")))
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["scope"], "/")
        client = TestClient(app)
        for icon in manifest["icons"]:
            self.assertEqual(client.get(icon["src"]).status_code, 200, icon["src"])
        self.assertTrue(any("maskable" in i.get("purpose", "") for i in manifest["icons"]))

    def test_signed_in_pages_load_in_place(self):
        html = self.login("owner").get("/dashboard").text
        self.assertIn('hx-boost="true"', html)
        self.assertIn('id="app-main"', html)
        self.assertIn("data-app-shell", html)
        self.assertIn('rel="manifest"', html)
        self.assertIn("/static/app-shell.js", html)
        # Shared scripts load once in <head>, never again with each page.
        head, body = html.split("</head>", 1)
        for script in ("app-shell.js", "imperial-ui.js", "reply-desk.js"):
            self.assertIn(script, head)
            self.assertNotIn(script + '"', body)
        self.assertIn("data-problem-open", body)

    def test_in_place_post_keeps_the_page_anchor(self):
        """A redirect to /page#spot reaches the app shell as X-App-Location; plain posts still redirect."""
        from fastapi import APIRouter
        from fastapi.responses import RedirectResponse
        router = APIRouter()

        @router.post("/settings/_shell_anchor_probe")
        def probe(anchor: int = 1):
            return RedirectResponse("/settings#team" if anchor else "/settings", status_code=303)

        app.include_router(router)
        try:
            client = self.login("owner")
            boosted = client.post("/settings/_shell_anchor_probe", headers={"HX-Request": "true", "HX-Boosted": "true"})
            self.assertEqual(boosted.status_code, 200)
            self.assertEqual(boosted.headers.get("x-app-location"), "/settings#team")
            plain = client.post("/settings/_shell_anchor_probe")
            self.assertEqual(plain.status_code, 303)
            self.assertEqual(plain.headers["location"], "/settings#team")
            no_anchor = client.post("/settings/_shell_anchor_probe?anchor=0", headers={"HX-Boosted": "true"})
            self.assertEqual(no_anchor.status_code, 303)
        finally:
            app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/settings/_shell_anchor_probe"]

    def test_sign_in_page_is_not_part_of_the_shell(self):
        html = TestClient(app).get("/login").text
        self.assertNotIn("data-app-shell", html)
        self.assertNotIn('hx-boost="true"', html)

    def test_page_scripts_are_safe_to_run_twice(self):
        """A page opened twice in place runs its scripts twice: no top-level const/let/class,
        no untracked timers, and confirms use data-confirm so Cancel stops the post."""
        problems = []
        for path in glob.glob(os.path.join(ROOT, "templates", "**", "*.html"), recursive=True):
            text = open(path).read()
            name = os.path.relpath(path, ROOT)
            if '{% extends "base.html" %}' not in text and "extends 'base.html'" not in text and not os.path.basename(path).startswith("_"):
                continue
            if 'onsubmit="return confirm' in text:
                problems.append(f"{name}: inline onsubmit confirm")
            for m in re.finditer(r"<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>", text, re.S):
                if "json" in m.group(1) or "module" in m.group(1):
                    continue
                body = m.group(2)
                code = [l for l in body.split("\n") if l.strip() and not l.strip().startswith("//")]
                if not code:
                    continue
                if code[0].strip().startswith(("(function", "(() =>", "(async", "{")):
                    code = []  # its own scope
                lines = code
                indent = min((len(l) - len(l.lstrip()) for l in lines), default=0)
                for line in lines:
                    if len(line) - len(line.lstrip()) == indent and re.match(r"(const|let|class)\s", line.strip()):
                        problems.append(f"{name}: top-level {line.strip()[:40]}")
                if "setInterval(" in body.replace("(window.appInterval || setInterval)(", ""):
                    problems.append(f"{name}: setInterval without appInterval")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
