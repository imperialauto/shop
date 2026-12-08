"""Clicks through the app like a user on a phone and a computer. Made-up data only."""
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = "http://127.0.0.1:8099"
OUT = Path("walkthrough-output")
OUT.mkdir(exist_ok=True)
results = []
# A real 1x1 PNG for photo uploads.
ITEM_PNG = __import__("base64").b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
PAGES = [("dashboard", "/dashboard"), ("dashboard-urgent", "/dashboard?view=urgent"), ("repair-orders", "/ro/"), ("board", "/ro/board"),
         ("ro-new", "/ro/new"), ("ro-detail", "/ro/1"), ("estimates", "/estimates/"), ("invoices", "/invoices/"), ("invoice-detail", "/invoices/1"),
         ("finance", "/finance/"), ("customers", "/customers/"), ("fleet", "/customers/?type_filter=fleet"), ("missing-page", "/ro/99999"), ("customer-new", "/customers/new"),
         ("customer-detail", "/customers/1"), ("vehicle-new", "/vehicles/new?customer_id=1"), ("vehicle-detail", "/vehicles/1"),
         ("calendar", "/appointments/calendar"), ("settings", "/settings"), ("business-settings", "/settings/business"), ("alert-center", "/alerts"), ("reply-sheet", "/dashboard/inbox?reply=1"), ("my-day", "/my-day"), ("live-control", "/live/control"),
         ("site-home", "/site/"), ("site-services", "/site/services"), ("site-diesel", "/site/services/diesel"),
         ("site-heavy-duty", "/site/services/heavy-duty"), ("site-contact", "/site/contact"), ("site-book", "/site/book"),
         ("site-book-times", "/site/book?service=diagnostic"), ("site-estimate", "/site/estimate"),
         ("site-mobile", "/site/book?service=battery-charging&where=mobile&zip=85000"), ("site-pricing", "/site/pricing"),
         ("site-roadside-service", "/site/services/mobile-roadside"), ("security-privacy", "/settings/security-privacy"), ("site-faq", "/site/faq"), ("site-status", "/site/status"), ("offline", "/offline"),
         # Added Nov 30: every staff page and public page, on a phone and a computer.
         ("shop-tv", "/board"), ("board-manage", "/board/manage"), ("changes", "/changes"), ("customer-import", "/customers/import"),
         ("finance-costs", "/finance/costs"), ("job-profit", "/finance/jobs"), ("job-profit-detail", "/finance/jobs/6"), ("money-owed", "/invoices/owed"),
         ("email", "/mail"), ("email-new", "/mail/compose"), ("email-settings", "/mail/settings"), ("messages", "/messages"),
         ("notifications", "/notifications"), ("questions", "/questions"), ("suggestions", "/suggestions"), ("fix-list", "/problems"),
         ("developer-health", "/developer/health"), ("developer-access", "/developer/access"), ("whats-new", "/whats-new"), ("needs-you", "/dashboard/inbox"),
         ("parts-receipts", "/ro/receipts"), ("scan-waiting", "/scans/1"), ("packages", "/settings/canned-jobs"), ("inspection-checklists", "/settings/inspection-checklists"),
         ("phone-times", "/settings/phone-times"), ("tags", "/tags/"), ("uhaul", "/uhaul"),
         ("store", "/store"), ("home", "/home"), ("our-work", "/ourwork"), ("rentals", "/rentals"), ("shop-transport", "/shop-transport"),
         ("dps6-page", "/ford-dps6-clutch-replacement-phoenix"), ("security", "/settings/security"),
         ("store-product", "/store/p/mobile-auto-heavy-duty-diesel-roadside"),
         ("site-diesel-mobile", "/site/book?service=battery-charging&where=mobile&zip=85000&diesel=yes"),
         ("site-terms", "/site/terms"), ("site-privacy", "/site/privacy"), ("site-our-work", "/site/our-work"), ("site-roadside", "/site/roadside"), ("shops", "/settings/shops"),
         ("site-quote", "/site/quote"), ("instant-price-book", "/settings/instant-quotes")]
# Every customer service page, on phone and computer.
PAGES += [(f"site-service-{slug}", f"/site/services/{slug}") for slug in (
    "auto-repair", "european-sprinter", "dps6-transmission", "fleet", "towing", "window-tint-wraps", "detailing", "paint-correction-ceramic")]


def measure(page, label, device, status, errors):
    metrics = page.evaluate("""() => {
      // checkVisibility() also skips what sits inside a closed <details>, which Chrome lays out but does not show.
      const visible = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && (!el.checkVisibility || el.checkVisibility()); };
      const inView = (el) => { const r = el.getBoundingClientRect(); return r.right > 0 && r.left < innerWidth; };
      const targets = [...document.querySelectorAll('a,button,select,input:not([type=hidden]),textarea')].filter(visible).filter(inView);
      const small = targets.filter(el => el.getBoundingClientRect().height < 40).map(el => (el.innerText || el.name || el.tagName).trim().slice(0, 30));
      const unreadable = [...document.querySelectorAll('input,select,textarea')].filter(visible).filter(el => parseFloat(getComputedStyle(el).fontSize) < 16).length;
      // A button the user can't reach: past the right edge of the screen (often inside a wide table) or left of it.
      const offscreen = [...document.querySelectorAll('button,input[type=submit],a.btn-primary,a.btn-danger,a.btn-gold,a.btn')].filter(visible)
        .filter(el => !el.closest('[aria-hidden=true],dialog:not([open]),.hidden'))
        .filter(el => { const r = el.getBoundingClientRect(); return r.right > innerWidth + 2 || r.left < -2; })
        .map(el => (el.innerText || el.value || el.name || el.tagName).trim().slice(0, 30));
      return { overflow: document.documentElement.scrollWidth - innerWidth, title: document.title, h1: (document.querySelector('.page-title,h1') || {}).innerText || '',
               smallTargets: small.length, smallSample: [...new Set(small)].slice(0, 8), zoomingInputs: unreadable, height: document.documentElement.scrollHeight,
               offscreenButtons: [...new Set(offscreen)].slice(0, 8) };
    }""")
    results.append({"device": device, "page": label, "status": status, "errors": errors[:6], **metrics})
    page.screenshot(path=str(OUT / f"{device}-{label}.png"), full_page=True)


def visit(page, device, label, path):
    errors = []
    listener = lambda m: errors.append(m.text[:160]) if m.type == "error" else None
    page.on("console", listener)
    page.on("pageerror", lambda e: errors.append(str(e)[:160]))
    response = page.goto(BASE + path, wait_until="networkidle")
    measure(page, label, device, response.status if response else 0, errors)
    page.remove_listener("console", listener)


def step(name, device, action):
    try:
        action()
        results.append({"device": device, "flow": name, "ok": True})
    except Exception as error:  # keep going so one failure does not hide the rest
        results.append({"device": device, "flow": name, "ok": False, "error": str(error)[:400]})


def flows(page, device):
    page_options = DEVICE_OPTIONS[device]
    context = {}

    def settle(p=None):
        """An in-place (htmx) post returns from click() before the new page is in; wait for it."""
        p = p or page
        p.wait_for_function("() => !document.querySelector('.htmx-request')", timeout=15000)
        p.wait_for_load_state("networkidle")

    def login():
        page.goto(BASE + "/login")
        page.fill("[name=username]", "walkthrough")
        page.fill("[name=password]", "walkthrough-only-pass")
        page.click("button[type=submit]")
        page.wait_for_url("**/dashboard")

    def in_place():
        # The app shell: a tap loads the next page in place (no full reload), the URL and title follow,
        # and the Back button still works.
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:160]))
        page.goto(BASE + "/dashboard")
        page.evaluate("window.__stayed = 1")
        link = ".bottom-nav a[href='/ro/']" if device == "phone" else ".sidebar a.nav-item[href='/ro/']"
        page.click(link)
        page.wait_for_url("**/ro/")
        page.wait_for_load_state("networkidle")
        assert page.evaluate("window.__stayed") == 1, "the page reloaded instead of loading in place"
        assert page.locator("#app-main[data-app-shell]").count() == 1
        if device == "phone":
            assert "active" in page.get_attribute(".bottom-nav a[href='/ro/']", "class")
        page.go_back()
        page.wait_for_url("**/dashboard")
        page.wait_for_load_state("networkidle")
        assert not errors, errors

    def master_tasks():
        title = "Synthetic SMS task for " + device + " " + ("long title " * 12).strip()
        captured = page.request.post(
            BASE + "/internal/imperial/tasks/capture",
            headers={"X-Internal-Key": "walkthrough-task-fixture-key"},
            data={"messageId": f"walkthrough-{device}", "title": title,
                  "dueAt": "2027-01-08T11:00:00-07:00"},
        )
        assert captured.ok, captured.text()
        task_id = captured.json()["id"]
        page.goto(BASE + "/dashboard")
        page.get_by_role("link", name="Master Tasks", exact=True).click()
        page.wait_for_url("**/dashboard/tasks")
        page.goto(BASE + "/dashboard/tasks?tab=later&scope=review")  # SMS capture stays in Unsorted
        task = page.locator("article").filter(has_text=title)
        expect(task).to_have_count(1)
        expect(task).to_contain_text("11:00 AM")
        task.get_by_text("Pick a time", exact=True).click()
        task.get_by_label("Remind me (Phoenix time)").fill("2027-01-08T14:00")
        task.get_by_role("button", name="Save").click()
        settle()
        expect(task).to_contain_text("2:00 PM")
        measure(page, "master-tasks", device, 200, [])
        task.get_by_role("button", name="✓ Done").click()
        settle()
        expect(task).to_have_count(0)
        page.goto(BASE + "/dashboard/tasks?tab=done&scope=review")
        expect(task).to_be_visible()
        task.get_by_role("button", name="Reopen").click()
        settle()
        page.goto(BASE + "/dashboard/tasks?tab=later&scope=review")
        expect(task).to_be_visible()

        created_title = "Dashboard task for " + device
        page.get_by_label("New task", exact=True).fill(created_title)
        page.get_by_role("form", name="Add a shop task").get_by_label("RO number", exact=True).fill("1")
        page.get_by_role("button", name="Add", exact=True).click()
        settle()
        expect(page.locator("article").filter(has_text=created_title)).to_be_visible()
        stored = page.request.get(
            BASE + f"/internal/imperial/tasks/{task_id}",
            headers={"X-Internal-Key": "walkthrough-task-fixture-key"},
        )
        assert stored.ok, stored.text()
        assert stored.json()["status"] == "open", stored.json()
        assert stored.json()["dueAt"] == "2027-01-08T21:00:00+00:00", stored.json()

        page.get_by_role("link", name="My To-do", exact=True).click()
        settle()
        expect(page.get_by_text(created_title, exact=True)).to_have_count(0)
        todo_title = f"Call the fixture vendor on {device}"
        page.get_by_label("New to-do").fill(todo_title)
        page.get_by_role("form", name="Add a personal to-do").get_by_role("button", name="Add", exact=True).click()
        settle()
        todo = page.locator("article").filter(has_text=todo_title)
        expect(todo).to_be_visible()
        todo.get_by_role("button", name="Backburner").click()
        settle()
        expect(todo).to_be_hidden()
        page.get_by_text("Backburner (", exact=False).click()
        todo.get_by_role("button", name="Do now").click()
        settle()
        expect(todo).to_be_visible()

    def customer():
        page.goto(BASE + "/customers/new")
        page.fill("[name=first_name]", "Flow" + device)
        page.fill("[name=last_name]", "Check")
        page.fill("[name=phone]", "60255501" + str(10 + len(device)))  # one number per device, so no duplicate match
        page.click("form button[value=customer]")
        page.wait_for_load_state("networkidle")
        context["customer"] = int(re.search(r"/customers/(\d+)", page.url).group(1))

    def vehicle():
        page.goto(f"{BASE}/vehicles/new?customer_id={context['customer']}")
        page.select_option("[name=customer_id]", str(context["customer"]))
        page.select_option("[name=year]", "2018")
        # Signed-in vehicle forms use the year -> make -> model dropdowns;
        # "Other (type it)" works without the NHTSA model list (offline CI).
        page.select_option("select[aria-label=Make]", "Honda")
        page.select_option("select[aria-label=Model]", "__other__")
        page.fill("[name=model]", "Accord")
        page.click("form button[type=submit]")
        page.wait_for_load_state("networkidle")
        context["after_vehicle"] = page.url

    def repair_order():
        page.goto(f"{BASE}/ro/new?customer_id={context['customer']}")
        page.select_option("[name=customer_id]", str(context["customer"]))
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(600)
        options = page.eval_on_selector_all("[name=vehicle_id] option", "o => o.map(x => x.value).filter(Boolean)")
        page.select_option("[name=vehicle_id]", options[0])
        page.fill("[name=concern]", "Check engine light")
        page.click("form[action='/ro/new'] button[type=submit]")
        page.wait_for_url(re.compile(r"/ro/\d+$"))
        context["ro"] = int(page.url.rsplit("/", 1)[1])

    def line_item():
        page.fill("#li-description", "Diagnostic")
        page.fill("[name=quantity]", "1")
        page.fill("[name=unit_price]", "150")
        page.click(f"form[action='/ro/{context['ro']}/add-line-item'] button[type=submit]")
        page.wait_for_load_state("networkidle")
        assert "Diagnostic" in page.content()


    def edit_line_item():
        page.get_by_role("link", name="Edit Diagnostic", exact=True).click()
        page.wait_for_url(re.compile(r"/ro/\d+/edit-line-item/\d+$"))
        assert page.input_value("#edit-description") == "Diagnostic"
        measure(page, "edit-line-item", device, 200, [])
        page.fill("#edit-description", "Diagnostic inspection")
        page.fill("#edit-quantity", "0.5")
        page.fill("#edit-price", "300")
        page.get_by_role("button", name="Save changes", exact=True).click()
        page.wait_for_url(re.compile(r"/ro/\d+#line-items$"))
        assert "Diagnostic inspection" in page.inner_text("body")
        assert "$150.00" in page.inner_text("body")
        page.get_by_role("link", name="Edit Diagnostic inspection", exact=True).click()
        assert page.input_value("#edit-quantity") == "0.5"
        assert page.input_value("#edit-price") == "300.0"
        page.get_by_role("link", name="Cancel", exact=True).click()
        page.wait_for_url(re.compile(r"/ro/\d+#line-items$"))

    def part_item():
        page.fill("#li-description", "Oil filter")
        page.select_option("[name=item_type]", "part")
        page.fill("[name=quantity]", "1")
        page.fill("[name=unit_price]", "100")
        page.click(f"form[action='/ro/{context['ro']}/add-line-item'] button[type=submit]")
        page.wait_for_load_state("networkidle")

    def status():
        # Customer approval must already have been recorded by the signature
        # flow. Work starts before it can be marked complete; do not jump
        # directly from intake/approval_received to complete.
        for next_status in ("in_progress", "complete"):
            with page.expect_navigation():
                page.select_option("select[name=status]", next_status)
            page.wait_for_load_state("networkidle")
            actual = page.input_value("select[name=status]")
            assert actual == next_status, (
                f"expected {next_status}, got {actual!r}; url={page.url}; "
                f"available={page.locator('select[name=status] option').evaluate_all('(opts) => opts.map(o => o.value)')}"
            )

    def invoice():
        page.click(f"form[action='/invoices/create/{context['ro']}'] button[type=submit]")
        page.wait_for_url(re.compile(r"/invoices/\d+$"))
        context["invoice"] = int(page.url.rsplit("/", 1)[1])
        text = page.inner_text("body")
        assert "$9.20" in text and "$259.20" in text, "tax should be 9.2% of the $100 part only"

    def duplicate_invoice():
        page.goto(f"{BASE}/ro/{context['ro']}")
        assert page.locator(f"form[action='/invoices/create/{context['ro']}']").count() == 0, "RO still offers a second invoice"
        assert page.locator(f"a[href='/invoices/{context['invoice']}']").count() >= 1, "no link to the invoice"

    def payment():
        page.goto(f"{BASE}/invoices/{context['invoice']}")
        send = page.locator(f"form[action='/invoices/{context['invoice']}/mark-sent'] button")
        if send.count():
            send.click()
            page.wait_for_load_state("networkidle")
        page.select_option("[name=method]", index=0)
        page.locator(f"form[action='/invoices/{context['invoice']}/add-payment'] button[type=submit]").click()
        page.wait_for_load_state("networkidle")
        assert "Paid" in page.inner_text("body")

    def public_status():
        page.goto(f"{BASE}/ro/1")
        link = page.locator("a[href*='/status/']")
        assert link.count(), "no customer status link on the RO"
        page.goto(link.first.get_attribute("href") if link.first.get_attribute("href").startswith("http") else BASE + link.first.get_attribute("href"))
        assert page.locator("nav.status-navigation a[href='/site/']").count() == 1, "no home link from status"
        assert page.locator("nav.status-navigation a[href='/site/status']").count() == 1, "no other-status lookup link"
        # The shared findings PDF has its own card with View and Download, big enough to tap.
        assert "Sample Findings and Options" in page.inner_text("#shop-documents"), "shared report missing"
        for button in ("a.doc-open", "a.doc-download"):
            box = page.locator(f"#shop-documents {button}").first.bounding_box()
            assert box and box["height"] >= 44 and box["width"] >= 44, f"{button} too small to tap: {box}"
        opened = page.request.get(BASE + page.locator("#shop-documents a.doc-open").first.get_attribute("href"))
        assert opened.status == 200 and opened.headers["content-type"] == "application/pdf", "report doesn't open"
        measure(page, "public-status", device, 200, [])

    def tech_job_link():
        # Add a tech with a cell (no login), pick them on a job, text the job link, then open it as the tech.
        job = 2 if device == "phone" else 4
        name = "Walk Tech " + device.title()
        page.goto(BASE + "/settings")
        form = page.locator("form[action='/settings/users/add-tech']")
        form.locator("[name=full_name]").fill(name)
        form.locator("[name=phone]").fill("602-555-019" + ("1" if device == "phone" else "2"))
        form.locator("[name=company]").fill("Sample Mobile")
        with page.expect_navigation():
            form.locator("button[type=submit]").click()
        page.wait_for_load_state("networkidle")
        assert name in page.inner_text("#team"), "added tech not in Team"
        page.goto(f"{BASE}/ro/{job}")
        option = page.locator("#assign-tech option", has_text=name)
        assert option.count() == 1, "added tech not in the dropdown"
        assert "Sample Mobile" in option.inner_text(), "company missing from the dropdown"
        with page.expect_navigation():
            page.select_option("#assign-tech", option.get_attribute("value"))
        page.wait_for_load_state("networkidle")
        with page.expect_navigation():
            page.locator(f"form[action='/ro/{job}/text-tech-link'] button").click()
        page.wait_for_load_state("networkidle")
        box = page.locator("[data-tech-link]")
        assert "queued to text Walk" in box.inner_text(), box.inner_text()
        url = page.locator("[data-tech-url]").inner_text().strip()
        assert "/t/" in url, url
        measure(page, "ro-tech-link-sent", device, 200, [])
        tech = page.context.browser.new_context(**page_options).new_page()  # the tech is not signed in
        errors = []
        tech.on("pageerror", lambda e: errors.append(str(e)[:160]))
        opened = tech.goto(BASE + "/t/" + url.split("/t/", 1)[1])
        assert opened.status == 200, opened.status
        body = tech.inner_text("body")
        assert f"job #{job} for walk" in body.lower(), "wrong job or tech on the link"  # the label is shown in capitals
        assert "Ford Fusion" in body and f"Sample concern number {job}" in body, "vehicle or concern missing"
        assert "$" not in body and "Sample part" not in body, "prices or lines shown to the tech"
        measure(tech, "tech-link", device, 200, errors)
        # A shop job (not a mobile visit) shows the shop address and no trip buttons.
        assert "at the shop" in body.lower() and "Glen Harbor" in body, "shop address missing on a shop job"
        assert tech.locator("form[action$='/step']").count() == 0, "trip buttons on a shop job"
        tech.fill("#note", "Sample reading 12.4V")
        with tech.expect_navigation():
            tech.locator("#found button[type=submit]").click()
        tech.wait_for_load_state("networkidle")
        assert "Sample reading 12.4V" in tech.inner_text("body"), "note not saved"
        tech.context.close()
        page.goto(f"{BASE}/ro/{job}")
        assert "Sample reading 12.4V" in page.locator("textarea[name=tech_notes]").input_value(), "tech note not on the job"

    def wrong_password():
        page.goto(BASE + "/login")
        page.fill("[name=username]", "walkthrough")
        page.fill("[name=password]", "wrong-password")
        page.click("button[type=submit]")
        page.wait_for_load_state("networkidle")
        assert "Invalid" in page.inner_text("body")

    def logged_out_redirect():
        fresh = page.context.browser.new_context().new_page()
        fresh.goto(BASE + "/ro/")
        assert "/login" in fresh.url, fresh.url
        fresh.context.close()

    def tech_blocked_from_finance():
        tech = page.context.browser.new_context().new_page()
        tech.goto(BASE + "/login")
        tech.fill("[name=username]", "tech")
        tech.fill("[name=password]", "walkthrough-only-pass")
        tech.click("button[type=submit]")
        tech.wait_for_url("**/my-day")
        assert tech.locator("a[href='/finance/']").count() == 0
        assert tech.goto(BASE + "/finance/").status == 403
        assert tech.goto(BASE + "/invoices/").status == 403
        assert tech.goto(BASE + "/customers/").status == 403
        assert tech.goto(BASE + "/ro/1").status == 200
        assert tech.goto(BASE + "/appointments/calendar").status == 200
        tech.context.close()

    def sign_in(name, password="walkthrough-only-pass"):
        staff = page.context.browser.new_context().new_page()
        staff.goto(BASE + "/login")
        staff.fill("[name=username]", name)
        staff.fill("[name=password]", password)
        staff.click("button[type=submit]")
        staff.wait_for_load_state()
        return staff

    def admin_limits():
        admin = sign_in("manager")
        assert admin.goto(BASE + "/invoices/").status == 200
        assert admin.goto(BASE + "/finance/").status == 403
        assert "Add a Team Member" not in admin.goto(BASE + "/settings").text()
        admin.context.close()

    def office_limits():
        office = sign_in("office")
        assert office.goto(BASE + "/dashboard").status == 200
        assert office.goto(BASE + "/customers/").status == 200
        assert office.goto(BASE + "/finance/").status == 403
        assert office.goto(BASE + "/live/control").status == 403
        office.context.close()

    def office_guide():
        """Julie's guided tips: pill, panel, a ringed control per page, real actions tick lessons off, off switch."""
        # The owner turns her tips (back) on from Settings, Team, so both screen sizes start with tips on.
        r = page.request.post(BASE + "/settings/users/3/guide", form={"on": "1"}, max_redirects=0)
        assert r.status == 303 and "user_saved=tips_on" in r.headers["location"], (r.status, r.headers.get("location"))
        ctx = page.context.browser.new_context(viewport=page.viewport_size)
        office = ctx.new_page()
        errors = []
        office.on("pageerror", lambda e: errors.append(str(e)[:160]))
        office.goto(BASE + "/login")
        office.fill("[name=username]", "office")
        office.fill("[name=password]", "walkthrough-only-pass")
        office.click("button[type=submit]")
        office.wait_for_load_state()

        def guide_state():
            return json.loads(office.locator("#sg-state").text_content())

        office.goto(BASE + "/dashboard", wait_until="networkidle")
        before = guide_state()
        pill = office.locator("[data-guide-open]:visible").first
        expect(pill).to_be_visible()
        assert f"{before['count']}" in pill.inner_text(), pill.inner_text()
        tip = office.locator("#sg-tip")
        expect(tip).to_be_visible()
        page_w = office.viewport_size["width"]
        box = tip.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= page_w + 1, box
        office.screenshot(path=str(OUT / f"{device}-guide-tip.png"))
        pill.click()
        panel = office.locator("#sg-panel")
        expect(panel).to_be_visible()
        assert office.locator("#sg-list li").count() == 5
        office.screenshot(path=str(OUT / f"{device}-guide-panel.png"))

        # Pick "Look up a customer": Customers rings the search box; opening a file ticks it off.
        office.locator("[data-lesson=lookup]").click()
        office.goto(BASE + "/customers/", wait_until="networkidle")
        if "lookup" not in before["done"]:
            expect(office.locator("input[name=search].sg-ring")).to_be_visible()
            assert "step 1 of 4" in office.locator("#sg-tip-head").inner_text()
            office.screenshot(path=str(OUT / f"{device}-guide-customers.png"))
        office.goto(BASE + "/customers/1", wait_until="networkidle")
        office.goto(BASE + "/invoices/", wait_until="networkidle")
        after = guide_state()
        assert "lookup" in after["done"] and "payment" in after["done"], after
        assert after["count"] == len(set(before["done"]) | {"lookup", "payment"}), (before, after)

        # Pick "Send a quote for approval" on a job: the line items get the ring, and nothing is ticked by browsing.
        office.goto(BASE + "/ro/1", wait_until="networkidle")
        office.locator("[data-guide-open]:visible").first.click()
        office.locator("[data-lesson=quote]").click()
        if "quote" not in after["done"]:
            expect(office.locator("#line-items.sg-ring")).to_be_visible()
            office.locator("#sg-next").click()
            assert "step 2 of 4" in office.locator("#sg-tip-head").inner_text()
            office.screenshot(path=str(OUT / f"{device}-guide-job.png"))
        assert guide_state()["count"] == after["count"]

        # "Hide tips for now" hides the card; she turns tips off and the Guide goes away.
        office.locator("#sg-hide").click()
        expect(tip).to_be_hidden()
        office.locator("[data-guide-open]:visible").first.click()
        office.locator("#sg-panel .sg-switch").click()
        office.wait_for_load_state("networkidle")
        expect(office.locator("#sg-panel")).to_have_count(0)
        expect(office.locator("[data-guide-open]")).to_have_count(0)
        assert not errors, errors
        ctx.close()

    def office_asks_owner():
        # Julie's login asks from a job, the owner answers on Questions, the answer comes back to her.
        office = sign_in("office")
        words = f"Walkthrough question from the {device}: can Pat pick up at 5?"
        office.goto(f"{BASE}/ro/{context['ro']}")
        office.locator("#ask-owner summary").click()
        office.fill("#ask-owner textarea[name=question]", words)
        office.check("#ask-owner input[name=customer_waiting]")
        office.click("#ask-owner button[type=submit]")
        settle(office)
        assert "Sent to Test." in office.inner_text("#ask-owner"), office.inner_text("#ask-owner")
        page.goto(BASE + "/questions")
        item = page.locator(".q-item", has_text=words)
        assert "From Test" in item.inner_text() and "Customer waiting" in item.inner_text(), item.inner_text()
        item.locator("input[name=answer]").fill(f"Yes, 5 works ({device})")
        item.locator("form.q-own button").click()
        settle()
        office.goto(BASE + "/questions")
        mine = office.locator(".q-item", has_text=words)
        assert f"Yes, 5 works ({device})" in mine.inner_text(), mine.inner_text()
        mine.locator("button", has_text="Got it, clear").click()
        settle(office)
        assert words not in office.inner_text("body")
        office.context.close()

    def new_login_must_change_password():
        name = "newhire" + device[0]
        temporary, chosen = "temporary-pass-only", "my-own-new-password"
        page.goto(BASE + "/settings")
        page.fill("form[action='/settings/users/create'] [name=full_name]", "New Hire")
        page.fill("form[action='/settings/users/create'] [name=username]", name)
        page.fill("form[action='/settings/users/create'] [name=password]", temporary)
        page.click("form[action='/settings/users/create'] button[type=submit]")
        settle()
        assert "Login created" in page.inner_text("body")
        hire = sign_in(name, temporary)
        assert "/settings" in hire.url, hire.url
        hire.goto(BASE + "/ro/")
        assert "/settings" in hire.url, hire.url
        hire.fill("[name=current_password]", temporary)
        hire.fill("[name=new_password]", chosen)
        hire.click("form[action='/settings/change-password'] button[type=submit]")
        settle(hire)
        assert "Password updated" in hire.inner_text("body")
        assert hire.goto(BASE + "/ro/").status == 200
        hire.context.close()
        row = page.locator("tr", has_text=name)
        page.goto(BASE + "/settings")
        row.locator("button", has_text="Turn off").click()
        settle()
        assert "turned off" in page.inner_text("body")
        off = sign_in(name, chosen)
        assert "/login" in off.url, off.url
        off.context.close()

    def search():
        page.goto(BASE + "/customers/?search=Testcase")
        assert "Lee" in page.inner_text("body") and "Pat Sample" not in page.inner_text("body")

    def queue_reply():
        page.goto(BASE + "/dashboard?view=urgent")
        before = page.locator("button[value=approve]").count()
        name = "Sample Contact 1" if device == "phone" else "Sample Contact 2"
        if device == "desktop":
            # Home shows only the top few; the full queue lives on the Needs you page.
            page.goto(BASE + "/dashboard/inbox")
            before = page.locator("button[value=approve]").count()
        row = page.locator("details[data-queue-item]", has=page.locator("summary", has_text=name)).first
        item_id = row.get_attribute("data-queue-item")
        row.locator("summary").first.click()
        # Type and send inside this customer's own row. A safety text opens by itself, so the first open
        # row on the page can be someone else's (this test used to send Sample Contact 3's reply on phone).
        row.locator("textarea[name=reply_text]").first.fill("Edited test reply")
        # Let the send finish before leaving the page (the form posts in place, so wait on its reply).
        with page.expect_response(lambda r: f"/dispatch/{item_id}/decide" in r.url and r.request.method == "POST") as sent_reply:
            row.locator("button[value=approve]").first.click()
        assert sent_reply.value.status < 400, f"send refused: {sent_reply.value.status}"
        page.wait_for_load_state("networkidle")
        page.goto(BASE + ("/dashboard?view=urgent" if device == "phone" else "/dashboard/inbox"))
        # The queue shows at most 25 rows, so once more than 25 wait, sending one lets the next one in and the
        # button count stays the same. Check the thing that matters: this customer's message no longer waits on
        # us. Its row may stay as "You replied · waiting on them", but it no longer has a Send button.
        sent = page.locator(f"details[data-queue-item='{item_id}'] button[value=approve]").count()
        assert sent == 0, f"item {item_id} ({name}) still waiting after sending"
        assert page.locator("button[value=approve]").count() <= before, "sending added a waiting item"

    def signature():
        page.goto(f"{BASE}/ro/{context['ro']}")
        # Status-first approvals: the customer can only approve lines the shop has sent for approval.
        # This marks them waiting on the customer; any approval text is only queued for the owner's YES.
        ask = page.locator(f"form[action='/ro/{context['ro']}/request-approval'] button[type=submit]")
        if ask.count():
            with page.expect_navigation():
                ask.first.click()
            page.wait_for_load_state("networkidle")
        link = page.locator("a[href*='/sign/ro/']")
        assert link.count(), "no signature link"
        href = link.first.get_attribute("href")
        page.goto(href if href.startswith("http") else BASE + href)
        choices = page.locator("input[type=radio][value=approved]")
        assert choices.count(), "no lines waiting for the customer's decision"
        for i in range(choices.count()):
            choices.nth(i).check()
        page.fill("[name=approved_by]", "Flow Check")
        box = page.locator("#sig-canvas").bounding_box()
        page.mouse.move(box["x"] + 20, box["y"] + 40)
        page.mouse.down()
        page.mouse.move(box["x"] + 150, box["y"] + 90, steps=6)
        page.mouse.up()
        page.click("button[type=submit]")
        page.wait_for_load_state("networkidle")
        measure(page, "signed", device, 200, [])
        assert "estimate response received" in page.inner_text("body").lower(), "no confirmation after signing"
        page.goto(f"{BASE}/ro/{context['ro']}")
        assert "Approved" in page.inner_text("body"), "customer's approval not shown on the job"

    def booking():
        day = "2027-01-05" if device == "phone" else "2027-01-06"
        page.goto(f"{BASE}/ro/{context['ro']}")
        page.click("a[href*='/appointments/calendar?ro=']")
        page.wait_for_load_state("networkidle")
        assert page.input_value("[name=repair_order_id]") == str(context["ro"])
        page.fill("[name=starts_at]", f"{day}T11:00")
        page.fill("[name=ends_at]", f"{day}T12:00")
        page.click("#appointment-form button[type=submit]")
        page.locator("#booking-message", has_text="saved").wait_for()
        page.locator("#calendar-rows tr", has_text=f"#{context['ro']}").first.wait_for(timeout=8000)
        page.fill("[name=starts_at]", f"{day}T12:30")
        page.fill("[name=ends_at]", f"{day}T13:30")
        page.click("#appointment-form button[type=submit]")
        page.locator("#booking-message", has_text="already").wait_for()
        page.screenshot(path=str(OUT / f"{device}-booked.png"), full_page=True)

    def site_booking():
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/")
        visitor.click(".hero a[href='/site/book']")
        visitor.click("a[href='/site/book?service=diagnostic']")
        more = visitor.locator("#booking-show-later-dates")
        assert more.is_visible(), "long booking list should start compact"
        assert visitor.locator("#booking-time-choices details.day[hidden]").count() >= 1, "later dates not collapsed"
        more.click()
        assert visitor.locator("#booking-time-choices details.day[hidden]").count() == 0, "later dates not revealed"
        assert more.is_hidden(), "later-dates action should disappear after expanding"
        # Progressive hiding must not prevent booking without JavaScript.
        no_js_context = visitor.context.browser.new_context(**{**page_options, "java_script_enabled": False})
        try:
            no_js = no_js_context.new_page()
            no_js.goto(BASE + "/site/book?service=diagnostic")
            assert no_js.locator("#booking-time-choices details.day[hidden]").count() == 0, "no-JS dates hidden"
            assert no_js.locator("details.day").count() > 5, "no-JS availability incomplete"
        finally:
            no_js_context.close()
        visitor.locator("label.choice", has=visitor.locator("input[name=slot_id]")).first.click()
        assert visitor.locator("#booking-time-choices").is_hidden(), "times stayed expanded"
        assert visitor.locator("#booking-time-summary").is_visible(), "no selected-time summary"
        assert visitor.locator("#booking-next-step").is_visible(), "customer details did not advance"
        visitor.locator("#booking-change-time").click()
        assert visitor.locator("#booking-time-choices").is_visible(), "cannot change time"
        assert visitor.locator("#booking-next-step").is_hidden(), "details visible while changing time"
        visitor.locator("label.choice", has=visitor.locator("input[name=slot_id]:checked")).first.click()
        assert visitor.locator("#booking-next-step").is_visible(), "reselecting the same time did not advance"
        visitor.fill("[name=year]", "2016")
        visitor.fill("[name=make]", "Ford")
        visitor.fill("[name=model]", "Focus")
        visitor.fill("[name=first_name]", "Web" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550123")
        visitor.fill("[name=notes]", "Made-up walkthrough booking")
        visitor.click("form[action='/site/book'] button[type=submit]")
        visitor.wait_for_url("**/site/book/received")
        body = visitor.inner_text("body")
        assert "WEB-" in body and "$10" in body and "confirmed" in body.lower(), body[:300]
        assert "Add to my calendar" in body, body[:300]
        measure(visitor, "site-booked", device, 200, [])
        reference = visitor.inner_text("#ref").strip()
        visitor.reload()  # a refresh keeps the reference on screen
        assert reference in visitor.inner_text("#ref")
        visitor.click("a:has-text('Open my status page')")
        assert "/status/" in visitor.url
        status_body = visitor.inner_text("body")
        assert reference in status_body and "Arizona time" in status_body, status_body[:300]  # labels are styled in capitals
        assert "Confirm before contacting" not in status_body
        measure(visitor, "site-status-result", device, 200, [])
        # The booking and an authorized status-link visit are remembered only in
        # this signed browser session; the unrelated fresh browser sees nothing.
        visitor.goto(BASE + "/site/status")
        assert visitor.locator("a:has-text('Open my saved status')").count() == 1
        assert reference in visitor.locator("[aria-label='Your recently opened vehicle status']").inner_text()
        visitor.click("a:has-text('Open my saved status')")
        assert "/status/" in visitor.url
        fresh = page.context.browser.new_context(**page_options).new_page()
        fresh.goto(BASE + "/site/status")
        assert fresh.locator("a:has-text('Open my saved status')").count() == 0
        fresh.goto(visitor.url)
        assert fresh.locator("a:has-text('Look up another vehicle')").count() == 1
        fresh.click("a:has-text('Look up another vehicle')")
        assert fresh.locator("a:has-text('Open my saved status')").count() == 1
        fresh.context.close()
        visitor.goto(BASE + "/site/status")
        visitor.fill("[name=reference]", reference)
        visitor.fill("[name=phone]", "6025550123")
        visitor.click("form[action='/site/status'] button[type=submit]")
        visitor.wait_for_url("**/status/*")
        visitor.goto(BASE + "/site/status")
        visitor.fill("[name=reference]", reference)
        visitor.fill("[name=phone]", "6025550100")
        visitor.click("form[action='/site/status'] button[type=submit]")
        assert "could not match" in visitor.inner_text("body")
        visitor.fill("#lost-phone", "6025550123")  # phone only since PR 130; same reply either way
        visitor.click("form[action='/site/status/lost'] button[type=submit]")
        assert "If that matches a booking or request" in visitor.inner_text("body")
        measure(visitor, "site-lost-reference", device, 200, [])
        visitor.context.close()
        page.goto(BASE + "/appointments/")
        assert "confirmed" in page.inner_text("body"), "online booking not on the staff list"

    def site_mobile_booking():
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/book?service=battery-charging")
        visitor.locator("label.choice", has=visitor.locator("input[value=mobile]")).click()
        visitor.fill("[name=zip]", "85000")
        visitor.click("button:has-text('Update times')")
        assert "$5.00" in visitor.inner_text("body") and "$45.00" in visitor.inner_text("body")
        visitor.locator("details[open] label.choice", has=visitor.locator("input[name=slot_id]")).last.click()
        visitor.fill("[name=street]", "100 Test St")
        visitor.fill("[name=year]", "2016")
        visitor.fill("[name=make]", "Ford")
        visitor.fill("[name=model]", "Focus")
        visitor.fill("[name=first_name]", "Mobile" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550125")
        visitor.click("button:has-text('Book this time')")
        visitor.wait_for_url("**/site/book/received")
        assert "mobile fee" in visitor.inner_text("body")
        measure(visitor, "site-mobile-booked", device, 200, [])
        visitor.context.close()

    def site_diesel_booking():
        # A diesel visit pays the $175 diesel service call, not the distance fee (owner's rate, Nov 30, 2026).
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/book?service=battery-charging")
        visitor.locator("label.choice", has=visitor.locator("input[value=mobile]")).click()
        visitor.fill("[name=zip]", "85000")
        visitor.locator("label.choice", has=visitor.locator("input[name=diesel]")).click()
        visitor.click("button:has-text('Update times')")
        body = visitor.inner_text("body")
        assert "Diesel service call" in body and "$175.00" in body and "$215.00" in body, "diesel service call not shown"
        visitor.locator("details[open] label.choice", has=visitor.locator("input[name=slot_id]")).last.click()
        visitor.fill("[name=street]", "200 Test St")
        visitor.fill("[name=year]", "2017")
        visitor.fill("[name=make]", "Ford")
        visitor.fill("[name=model]", "F-250")
        visitor.fill("[name=first_name]", "Diesel" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550128")
        visitor.click("button:has-text('Book this time')")
        visitor.wait_for_url("**/site/book/received")
        assert "$175.00" in visitor.inner_text("body"), "diesel service call missing after booking"
        measure(visitor, "site-diesel-booked", device, 200, [])
        visitor.context.close()

    def site_terms_deposit():
        visitor = page.context.browser.new_context(**page_options).new_page()
        response = visitor.goto(BASE + "/site/terms")
        assert response and response.status == 200, "terms page did not open"
        assert "Every job needs a 50% deposit before parts are ordered." in visitor.inner_text("body"), "deposit line missing"
        visitor.context.close()

    def site_contact_map():
        # The Contact page shows the shop on a Google map; only that page may load one.
        visitor = page.context.browser.new_context(**page_options).new_page()
        response = visitor.goto(BASE + "/site/contact")
        assert response and response.status == 200, "contact page did not open"
        policy = response.headers.get("content-security-policy", "")
        assert "frame-src https://www.google.com" in policy, "map blocked by the page's security header"
        shop_map = visitor.locator("iframe#shop-map")
        assert shop_map.is_visible(), "no map on the contact page"
        src = shop_map.get_attribute("src") or ""
        assert src.startswith("https://www.google.com/maps?q=") and "output=embed" in src, src
        assert "Glen" in src or "Glendale" in src, "map does not point at the shop: " + src
        box = shop_map.bounding_box()
        width = visitor.viewport_size["width"]
        assert box and box["width"] > 200 and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, "map does not fit the screen"
        home = visitor.request.get(BASE + "/site/")
        assert "frame-src" not in home.headers.get("content-security-policy", ""), "other pages may load frames"
        visitor.context.close()

    def site_referral_question():
        # One question: "How did you find us?". The friend's name only shows after "Friend or family",
        # and both answers land on the repair order.
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/book?service=diagnostic")
        visitor.locator("label.choice", has=visitor.locator("input[name=slot_id]")).first.click()
        body = visitor.inner_text("#booking-next-step")
        assert body.count("How did you find us?") == 1, "the question shows more than once"
        assert "Referred by a friend?" not in body, "old separate referral question still there"
        assert visitor.locator("#friend-referral").is_hidden(), "friend name shows before Friend or family is picked"
        visitor.select_option("#found_us", "Google search")
        assert visitor.locator("#friend-referral").is_hidden(), "friend name shows for Google search"
        visitor.select_option("#found_us", "Friend or family")
        assert visitor.locator("#referred_by").is_visible(), "friend name box did not open"
        visitor.fill("[name=referred_by]", "Pat Walkthrough")
        visitor.fill("[name=year]", "2015")
        visitor.fill("[name=make]", "Honda")
        visitor.fill("[name=model]", "Civic")
        visitor.fill("[name=first_name]", "Referral" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550129" if device == "phone" else "6025550130")
        visitor.click("form[action='/site/book'] button[type=submit]")
        visitor.wait_for_url("**/site/book/received")
        visitor.context.close()
        booked = page.request.get(BASE + "/appointments/").json()
        orders = sorted({a["repair_order_id"] for a in booked if a.get("repair_order_id")})
        found = False
        for ro_id in reversed(orders[-6:]):
            page.goto(BASE + f"/ro/{ro_id}")
            text = page.inner_text("body")
            if "Referral" + device in text:
                assert "Found us: Friend or family." in text, "found-us answer not on the repair order"
                assert "Referred by: Pat Walkthrough." in text, "friend's name not on the repair order"
                found = True
                break
        assert found, "booking with a referral not found on a repair order"

    def site_taken_time():
        one = page.context.browser.new_context(**page_options).new_page()
        one.goto(BASE + "/site/book?service=pre-purchase")
        choice = one.locator("input[name=slot_id]").first
        slot = choice.get_attribute("value")
        form = {"service": "pre-purchase", "slot_id": slot, "first_name": "Clash", "last_name": "Visitor", "phone": "6025550126",
                "contact_method": "text", "make": "Ford", "model": "Focus", "where": "shop", "zip": ""}
        first = one.request.post(BASE + "/site/book", form=form, max_redirects=0)
        assert first.status == 303, first.status
        second = one.request.post(BASE + "/site/book", form={**form, "phone": "6025550127"}, max_redirects=0)
        assert second.status == 409, second.status
        one.goto(BASE + "/site/book?service=pre-purchase")
        assert one.locator(f"input[name=slot_id][value='{slot}']").count() == 0
        one.context.close()

    def site_estimate():
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/services/diesel")
        visitor.click("a[href='/site/estimate?service=diesel']")
        assert visitor.input_value("[name=service_line]") == "diesel"
        visitor.fill("textarea[name=description]", "Made-up walkthrough: hard start when cold")
        visitor.fill("[name=vin]", "1FTFW1ET5DFC10312")
        visitor.fill("[name=first_name]", "Est" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550124")
        visitor.click("form[action='/site/estimate'] button[type=submit]")
        visitor.wait_for_url("**/site/estimate/received")
        measure(visitor, "site-estimate-received", device, 200, [])
        visitor.context.close()

    def site_brake_package():
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/book")
        visitor.click("a[href='/site/book?service=brake-pads-rotors']")
        body = visitor.inner_text("body")
        assert "From $300 per axle" in body and "Final price confirmed before work" in body, body[:400]
        # The progressive form reveals vehicle package choices after selecting a time.
        visitor.locator("details[open] label.choice", has=visitor.locator("input[name=slot_id]")).last.click()
        assert visitor.locator("#booking-next-step").is_visible(), "package step did not advance"
        visitor.locator("label.choice", has=visitor.locator("input[value=pickup]")).click()
        visitor.select_option("#axles", "2")
        visitor.fill("[name=year]", "2019")
        visitor.fill("[name=make]", "Ram")
        visitor.fill("[name=model]", "1500")
        visitor.fill("[name=first_name]", "Brake" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550131" if device == "phone" else "6025550132")
        measure(visitor, "site-brake-package", device, 200, [])
        visitor.click("button:has-text('Book this time')")
        visitor.wait_for_url("**/site/book/received")
        body = visitor.inner_text("body")
        assert "From $800 for 2 axles" in body and "Final price is confirmed" in body, body[:400]
        measure(visitor, "site-brake-booked", device, 200, [])
        visitor.context.close()

    def site_request_unpriced():
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/book")
        assert "call or text" not in visitor.inner_text("main").lower()
        visitor.click("a[href='/site/estimate?about=ac-check']")
        assert "A/C performance check" in visitor.input_value("textarea[name=description]")
        measure(visitor, "site-request-unpriced", device, 200, [])
        visitor.context.close()

    def site_roadside():
        visitor = page.context.browser.new_context(**page_options).new_page()
        visitor.goto(BASE + "/site/services/towing")
        visitor.click("a.btn-gold[href='/site/roadside']")
        visitor.locator("label.choice", has=visitor.locator("input[value=tow]")).click()
        visitor.fill("#location", "Made-up: 59th Ave and Northern")
        visitor.fill("[name=make]", "Ford")
        visitor.fill("[name=model]", "Focus")
        visitor.fill("[name=first_name]", "Road" + device)
        visitor.fill("[name=last_name]", "Visitor")
        visitor.check("input[name=contact_method][value=text]")
        visitor.fill("[name=phone]", "6025550141" if device == "phone" else "6025550142")
        measure(visitor, "site-roadside", device, 200, [])
        visitor.click("form[action='/site/roadside'] button[type=submit]")
        visitor.wait_for_url("**/site/estimate/received")
        assert "Nothing is dispatched until we call you" in visitor.inner_text("body")
        measure(visitor, "site-roadside-received", device, 200, [])
        visitor.context.close()


    def second_shop():
        name = "testshop" + device[0]
        page.goto(BASE + "/settings")
        page.click("a[href='/settings/shops']")
        page.wait_for_url("**/settings/shops")
        form = page.get_by_role("form", name="Add a test shop")
        form.get_by_label("Shop name").fill("Walkthrough Mobile " + device)
        form.get_by_label("Kind").select_option("mobile")
        form.get_by_label("Username").fill(name)
        form.get_by_label("Temporary password").fill("temporary-pass-only")
        form.get_by_role("button", name="Add shop").click()
        # Pages load in place now, so wait for the result rather than reading the page straight after the tap.
        expect(page.locator("body")).to_contain_text("Shop added", timeout=15000)
        expect(page.locator("body")).to_contain_text("Walkthrough Mobile " + device)
        other = sign_in(name, "temporary-pass-only")
        other.fill("[name=current_password]", "temporary-pass-only")
        other.fill("[name=new_password]", "second-shop-password")
        other.click("form[action='/settings/change-password'] button[type=submit]")
        expect(other.locator("body")).to_contain_text("Password updated", timeout=15000)
        other.goto(BASE + "/customers/")
        assert "Pat Sample" not in other.inner_text("body") and "Testcase" not in other.inner_text("body"), "second shop sees Imperial customers"
        assert other.goto(BASE + "/ro/1").status == 404, "second shop opened Imperial's job"
        assert other.goto(BASE + "/settings/shops").status == 403
        other.context.close()
        page.goto(BASE + "/customers/")
        assert "Pat Sample" in page.inner_text("body"), "Imperial lost its own customers"
    def quote_visitor():
        return page.context.browser.new_context(**page_options).new_page()

    def pick_job(visitor, job, year="2016", make="Ford", model="Focus", where="shop", zip_code=""):
        visitor.goto(BASE + "/site/quote")
        visitor.select_option("#job", job)
        visitor.locator("label.choice", has=visitor.locator(f"input[name=where][value={where}]")).click()
        visitor.fill("#zip", zip_code)
        visitor.fill("#year", year)
        visitor.fill("#make", make)
        visitor.fill("#model", model)
        visitor.click("form[action='/site/quote'] button[type=submit]")
        visitor.wait_for_load_state("networkidle")

    def site_instant_price():
        visitor = quote_visitor()
        visitor.goto(BASE + "/site/")
        visitor.click(".hero a[href='/site/quote']")
        assert visitor.url.endswith("/site/quote"), visitor.url
        measure(visitor, "site-quote-form", device, 200, [])
        pick_job(visitor, "oil-change")
        price = visitor.inner_text("#price")
        assert "$86.24" in price and "Tax (parts only)" in price, price[:400]
        measure(visitor, "site-quote-price", device, 200, [])
        visitor.fill("#first_name", "Quote" + device)
        visitor.fill("#last_name", "Visitor")
        visitor.fill("#phone", "6025550151" if device == "phone" else "6025550152")
        visitor.fill("#when", "Saturday morning")
        visitor.check("input[name=contact_method][value=text]")
        visitor.click("form[action='/site/quote/hold'] button[type=submit]")
        visitor.wait_for_url("**/site/estimate/received")
        body = visitor.inner_text("body")
        assert "Price held: $86.24" in body, body[:400]
        measure(visitor, "site-quote-held", device, 200, [])
        reference = visitor.inner_text("#ref").strip()
        assert reference.startswith("WEB-"), reference
        context["quote_ro"] = int(reference.split("-", 1)[1])
        pick_job(visitor, "oil-change")  # holding the same price again must not make a second job
        visitor.fill("#first_name", "Quote" + device)
        visitor.fill("#last_name", "Visitor")
        visitor.fill("#phone", "6025550151" if device == "phone" else "6025550152")
        visitor.check("input[name=contact_method][value=text]")
        visitor.click("form[action='/site/quote/hold'] button[type=submit]")
        visitor.wait_for_url("**/site/estimate/received")
        assert visitor.inner_text("#ref").strip() == reference, "held the same price twice"
        visitor.context.close()

    def instant_price_on_dashboard():
        ro = context["quote_ro"]
        page.goto(f"{BASE}/ro/{ro}")
        body = page.inner_text("body")
        assert "Instant price from the website" in body and "Saturday morning" in body, body[:600]
        assert "$86.24" in body, "job total does not match the price the customer saw"
        measure(page, "instant-price-job", device, 200, [])
        page.goto(BASE + "/dashboard/inbox")
        assert "Instant price $86.24" in page.inner_text("body"), "no owner queue item for the held price"

    def site_instant_price_problems():
        visitor = quote_visitor()
        pick_job(visitor, "oil-change", year="19")
        assert visitor.locator("[role=alert]").count() == 1, "bad year accepted"
        assert visitor.input_value("#make") == "Ford", "form lost what the customer typed"
        pick_job(visitor, "oil-change", where="onsite", zip_code="85000")
        alert = visitor.locator("[role=alert]")
        assert alert.count() == 1 and alert.locator("a[href='/site/estimate']").count() == 1, "shop-only job priced on site"
        measure(visitor, "site-quote-no-price", device, 200, [])
        visitor.goto(BASE + "/site/estimate")
        visitor.click("a[href='/site/quote']")
        assert visitor.url.endswith("/site/quote"), visitor.url
        visitor.context.close()

    def instant_price_book():
        page.goto(BASE + "/settings")
        page.click("a[href='/settings/instant-quotes']")
        page.wait_for_url("**/settings/instant-quotes")
        card = page.locator("section.card", has_text="Add a job")
        card.locator("[name^=name_]").fill("Battery install (walkthrough)")
        card.locator("[name^=hours_]").fill("0.5")
        card.locator("[name^=parts_]").fill("150")
        card.locator("[name^=supplies_]").check()
        card.locator("[name^=mobile_]").check()
        page.click("button:has-text('Save price book')")
        # Pages load in place, so wait for the result to show rather than reading the page straight after the tap.
        expect(page.locator("body")).to_contain_text("Saved.", timeout=15000)
        expect(page.locator("[name^=name_][value='Battery install (walkthrough)']")).to_have_count(1)
        measure(page, "instant-price-book-saved", device, 200, [])
        bad = page.locator("section.card", has_text="Add a job")
        bad.locator("[name^=name_]").fill("Broken job")
        bad.locator("[name^=hours_]").fill("lots")
        page.click("button:has-text('Save price book')")
        expect(page.locator("body")).to_contain_text("Nothing was saved", timeout=15000)
        visitor = quote_visitor()
        visitor.goto(BASE + "/site/quote")
        key = visitor.eval_on_selector("#job", "s => [...s.options].find(o => o.text.startsWith('Battery install')).value")
        assert "Broken job" not in visitor.inner_text("#job")
        pick_job(visitor, key)
        # No shop supplies line: this fresh shop has its supplies rule off, and the price follows the rule.
        assert "$238.80" in visitor.inner_text("#price"), visitor.inner_text("#price")[:400]
        pick_job(visitor, key, where="onsite", zip_code="85000")
        price = visitor.inner_text("#price")
        assert "$326.30" in price and "Mobile service call" in price, price[:400]
        pick_job(visitor, key, where="onsite", zip_code="99999")
        assert visitor.locator("[role=alert] a[href='/site/estimate']").count() == 1, "unpriced ZIP got a price"
        visitor.context.close()
        page.goto(BASE + "/settings/instant-quotes")
        page.once("dialog", lambda dialog: dialog.accept())
        page.click("button:has-text('Back to defaults')")
        page.wait_for_load_state("networkidle")
        expect(page.locator("[name^=name_][value='Battery install (walkthrough)']")).to_have_count(0, timeout=15000)

    def shop_signup():
        # A new shop signs itself up, then lands on its own setup page.
        visitor = page.context.browser.new_context(**page_options).new_page()
        response = visitor.goto(BASE + "/start-shop")
        assert response.status == 200, response.status
        measure(visitor, "start-shop", device, 200, [])
        visitor.fill("#name", "Walkthrough Signup " + device)
        visitor.select_option("#kind", "mobile")
        visitor.fill("#shop_rate", "120")
        visitor.fill("#tax_percent", "8.6")
        visitor.fill("#username", "signup" + device[0])
        visitor.fill("#password", "signup-walkthrough-pass")
        visitor.fill("#password_again", "signup-walkthrough-pass")
        visitor.click("form[action='/start-shop'] button[type=submit]")
        visitor.wait_for_url("**/shop/setup?welcome=1")
        measure(visitor, "shop-setup", device, 200, [])
        assert "Pat Sample" not in visitor.goto(BASE + "/customers/").text(), "new shop sees Imperial customers"
        visitor.context.close()
        # Its own booking page: /s/<its name> opens the website as that shop.
        customer = page.context.browser.new_context(**page_options).new_page()
        customer.goto(BASE + "/s/walkthrough-signup-" + device)
        assert customer.url.rstrip("/").endswith("/site"), customer.url
        assert "Walkthrough Signup " + device in customer.inner_text("body"), customer.inner_text("body")[:300]
        measure(customer, "shop-own-site", device, 200, [])
        customer.context.close()

    for name, action in [("wrong password", wrong_password), ("login", login), ("pages load in place", in_place), ("Master Tasks create, reschedule, complete and reopen", master_tasks), ("public site booking", site_booking), ("public mobile booking", site_mobile_booking), ("public diesel booking", site_diesel_booking), ("terms deposit line", site_terms_deposit), ("contact page map", site_contact_map), ("one how-did-you-find-us question", site_referral_question), ("public time conflict", site_taken_time), ("public site estimate", site_estimate),
                         ("public brake package", site_brake_package), ("public unpriced request", site_request_unpriced), ("public roadside", site_roadside), ("instant price and hold", site_instant_price), ("held price on the dashboard", instant_price_on_dashboard), ("instant price errors", site_instant_price_problems), ("instant price book", instant_price_book), ("new customer", customer), ("new vehicle", vehicle), ("new repair order", repair_order),
                         ("add line item", line_item), ("edit line item", edit_line_item), ("add part", part_item), ("customer status link", public_status), ("tech job link", tech_job_link),
                         ("customer signature", signature), ("change status", status), ("create invoice", invoice),
                         ("no duplicate invoice", duplicate_invoice), ("record payment", payment),
                         ("book appointment", booking), ("search customers", search),
                         ("send reply from dashboard", queue_reply), ("logged out redirect", logged_out_redirect),
                         ("tech limits", tech_blocked_from_finance),
                         ("admin limits", admin_limits), ("second shop sees only its own records", second_shop), ("new shop sign-up", shop_signup), ("office limits", office_limits), ("office guided tips", office_guide), ("office asks the owner", office_asks_owner), ("new login", new_login_must_change_password)]:
        step(name, device, action)
    results.append({"device": device, "flow": "where new vehicle lands", "ok": True, "url": context.get("after_vehicle", "")})

    def menu():
        if device == "phone":
            page.goto(BASE + "/dashboard")
            page.click(".hamburger")
            page.wait_for_timeout(400)
            page.screenshot(path=str(OUT / "phone-menu.png"))
    step("open menu", device, menu)

    def report_keeps_form():
        # Fix list #130: a report sent from a half-filled form must not wipe it.
        page.goto(BASE + "/customers/new")
        page.fill("input[name='first_name']", "Halfway")
        if device == "phone":
            # On a phone "Report a problem" lives in the menu, out of the way of the bottom bar.
            page.click(".hamburger")
            page.click(".sidebar [data-problem-open]")
        else:
            page.click("#problem-fab")
        page.fill("#problem-dialog textarea", "Walkthrough: report from the new customer form")
        page.click("#problem-dialog button:not([type='button'])")
        page.wait_for_selector("text=Saved to the Fix list as #")
        assert page.url.endswith("/customers/new"), page.url
        assert page.input_value("input[name='first_name']") == "Halfway"
    step("report keeps the form", device, report_keeps_form)

    def item_photo_shows_in_photos_card():
        # Dec 5 live check: a photo added with + Photo on an inspection item didn't show in
        # Photos & files until the page was reloaded. It should show there at once, with its controls.
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:160]))
        page.goto(f"{BASE}/ro/{context['ro']}", wait_until="networkidle")
        page.evaluate("window.__stayed = 1")
        button = page.locator("[data-area-photo]").first
        area = button.get_attribute("data-area-photo")
        button.scroll_into_view_if_needed()
        box = button.bounding_box()
        assert box and box["x"] + box["width"] <= page.viewport_size["width"], "+ Photo is off the screen"
        shown = page.locator("#evidence li[id^='file-']", has_text=area)
        before = shown.count()
        with page.expect_file_chooser() as chooser:
            button.click()
        chooser.value.set_files({"name": "walkthrough-item.png", "mimeType": "image/png", "buffer": ITEM_PNG})
        expect(shown).to_have_count(before + 1, timeout=15000)
        assert page.evaluate("window.__stayed") == 1, "the page reloaded instead of updating in place"
        assert "No photos on this job yet" not in page.inner_text("#evidence")
        latest = shown.last
        assert latest.locator("select[name=place]").count() == 1, "new photo has no Move control"
        assert "Hide from customer" in latest.inner_text(), "new photo has no Hide from customer button"
        assert page.locator(f"[data-area-photos='{area}'] img").count() >= 1, "photo missing from its item row"
        # The redrawn card's own upload script runs again: picking a file there still submits.
        assert page.evaluate("document.getElementById('photo-form') !== null")
        assert not errors, errors
    step("item photo shows in Photos & files at once", device, item_photo_shows_in_photos_card)

    def assistant_key_boxes():
        # Nov 30: on a phone the boxes and Save were hidden behind a tap, so the owner made an extra key instead.
        # Dec 8: the keys moved to Developer > Logs & access.
        page.goto(BASE + "/developer/access")
        card = page.locator("#assistant-key-list > div", has_text="Claude connector")
        box = card.locator("input[name=scopes][value='settings:prices']")
        box.scroll_into_view_if_needed()
        assert box.is_visible(), "price box hidden"
        # Dec 5: flipping a switch saves it on its own (Jae ticked two and they never saved).
        assert not card.get_by_role("button", name="Save changes").is_visible(), "Save button still shown"
        box.check()
        expect(card.locator("[data-autosave-note]")).to_have_text("Saved.", timeout=10000)
        page.reload()  # the real outcome: still on after coming back
        card = page.locator("#assistant-key-list > div", has_text="Claude connector")
        assert card.locator("input[value='settings:prices']").is_checked(), "switch didn't stay on"
        box = card.locator("input[name=scopes][value='settings:prices']")
        box.scroll_into_view_if_needed()
        box.uncheck()
        expect(card.locator("[data-autosave-note]")).to_have_text("Saved.", timeout=10000)
        page.reload()
        card = page.locator("#assistant-key-list > div", has_text="Claude connector")
        assert not card.locator("input[value='settings:prices']").is_checked(), "switch didn't stay off"
        measure(page, "developer-key-saved", device, 200, [])
        extra = page.locator("#assistant-key-list > div", has_text=f"Extra {device}")
        revoke = extra.get_by_role("button", name="Revoke")
        revoke.scroll_into_view_if_needed()
        assert revoke.is_visible(), "Revoke hidden"
        revoke.click()
        page.wait_for_selector("text=Key revoked.")
        assert page.locator("#assistant-key-list > div", has_text=f"Extra {device}").count() == 0
    step("assistant key: tick a box, save, revoke", device, assistant_key_boxes)

    def email_compose_fields():
        page.goto(BASE + "/mail/compose")
        body = page.inner_text("body")
        if "Send" not in body:  # no mailbox connected on the test copy: the page must say so plainly
            assert "connect" in body.lower(), body[:300]
            return
        for name in ("to", "subject", "body"):
            field = page.locator(f"[name={name}]").first
            field.scroll_into_view_if_needed()
            assert field.is_visible(), f"{name} hidden"
        send = page.get_by_role("button", name="Send").first
        send.scroll_into_view_if_needed()
        assert send.bounding_box()["x"] + send.bounding_box()["width"] <= page.viewport_size["width"], "Send is off the screen"
    step("email: new email form fits", device, email_compose_fields)

    def uhaul_email_intake():
        # Dec 4: a U-Haul email in the dashboard inbox lands on the U-Haul page by itself, and older ones come in
        # with one tap. Made-up mailbox; nothing is sent or done at U-Haul.
        page.goto(BASE + "/uhaul")
        live = page.get_by_role("link", name=re.compile("Jordan Sample"))
        assert live.count() >= 1, "the new U-Haul email is not on the U-Haul page"
        button = page.get_by_role("button", name="Bring in U-Haul emails")
        button.scroll_into_view_if_needed()
        box = button.bounding_box()
        assert box["x"] + box["width"] <= page.viewport_size["width"], "Bring in U-Haul emails is off the screen"
        assert box["height"] >= 40, "Bring in U-Haul emails is too small to tap"
        button.click()
        page.wait_for_selector("text=Checked 4 U-Haul emails from the last 30 days")
        body = page.inner_text("body")
        # the phone runs first and adds the two older requests; the computer finds them already there
        assert ("2 new requests added, 1 already here." in body) or ("0 new requests added, 3 already here." in body), body[:600]
        assert "478-00555CC" in body, "the older repair PO email did not come in"
        html = page.content()  # the two-day-old roadside offer reads as missed, under the closed Missed list
        assert "Casey Example" in html, "the older roadside email did not come in"
        assert "Please upload COI" not in html, "a non-request email was filed"
        measure(page, "uhaul-after-import", device, 200, [])
        page.locator("a[href^='/uhaul/']", has_text="Jordan Sample").first.click()
        page.wait_for_url(re.compile(r"/uhaul/\d+"))
        settle()  # the app shell loads the request in place
        email = page.get_by_role("link", name="Open the email")
        email.wait_for(timeout=15000)
        assert email.count() == 1, "the owner has no link to the email"
        measure(page, "uhaul-emailed-request", device, 200, [])
        email.click()
        page.wait_for_url("**/mail/t/*")
        assert "Jordan Sample" in page.inner_text("body"), "the email did not open"
    step("U-Haul: emails land on the U-Haul page", device, uhaul_email_intake)

    def customer_link_shows_work():
        """The customer's own link, opened with no dashboard sign-in: items, prices, totals, the approve button
        before the photos, never "(null)"; then invoice 1030 for $1,100.00 signed on the website; then a receipt."""
        visitor_context = page.context.browser.new_context(**page_options)
        try:
            v = visitor_context.new_page()
            v.goto(BASE + "/status/walkthrough-rv-estimate-token", wait_until="networkidle")
            assert "/login" not in v.url, "customer link asked for a sign-in"
            body = v.inner_text("body")
            assert "(null)" not in body and "None" not in body.split(), body[:300]
            assert "3 items to approve or decline" in body, body[:600]
            assert "$1,046.35" in body, "approved total missing"
            assert body.count("No charge") == 2, "no-charge lines missing"
            assert "push button switch" in body and "$15.43" in body, "waiting item or price missing"
            button = v.locator("#review-approve")
            assert button.is_visible(), "approve button hidden"
            photo = v.locator("img[alt='Photo from your repair']").first
            assert button.bounding_box()["y"] < photo.bounding_box()["y"], "approve button is below the photos"
            measure(v, "customer-link-estimate", device, 200, [])

            token = "walkthrough-rv-invoice-phone" if device == "phone" else "walkthrough-rv-invoice-desktop"
            v.goto(BASE + f"/status/{token}", wait_until="networkidle")
            assert "Invoice 1030" in v.inner_text("#invoice-summary")
            assert v.inner_text("#status-invoice-total").strip() == "$1,100.00"
            v.click("#status-sign-invoice")
            v.wait_for_load_state("networkidle")
            assert "/login" not in v.url, "invoice link asked for a sign-in"
            assert v.inner_text("#inv-total").strip() == "$1,100.00"
            assert v.inner_text("#inv-subtotal").strip() == "$1,052.39"
            assert v.inner_text("#inv-tax").strip() == "$47.61"
            assert v.locator(".invoice-line").count() == 10, v.locator(".invoice-line").count()
            assert "push button switch" not in v.inner_text("#invoice-lines"), "declined option on the bill"
            assert "no warranty" in v.inner_text("#signoff-statements").lower()
            measure(v, "customer-invoice-to-sign", device, 200, [])
            v.check("#agree")
            v.fill("[name=approved_by]", "Rory Sample")
            box = v.locator("#sig-canvas").bounding_box()
            v.mouse.move(box["x"] + 20, box["y"] + 40)
            v.mouse.down()
            v.mouse.move(box["x"] + 150, box["y"] + 90, steps=6)
            v.mouse.up()
            v.click("#sign-submit")
            v.wait_for_load_state("networkidle")
            assert "Signed by Rory Sample" in v.inner_text("#signed-badge")
            pdf = v.request.get(BASE + v.get_attribute("#signed-pdf", "href"))
            assert pdf.status == 200 and pdf.body()[:4] == b"%PDF", pdf.status
            measure(v, "customer-invoice-signed", device, 200, [])

            v.goto(BASE + "/status/walkthrough-rv-receipt-token", wait_until="networkidle")
            receipt = v.locator("#status-receipt")
            assert receipt.is_visible(), "receipt button missing"
            got = v.request.get(BASE + receipt.get_attribute("href"))
            assert got.status == 200 and got.body()[:4] == b"%PDF", got.status
            v.goto(BASE + "/sign/invoice/10?token=walkthrough-rv-receipt-token", wait_until="networkidle")
            assert v.inner_text("#inv-balance").strip() == "$0.00"
            measure(v, "customer-receipt", device, 200, [])
        finally:
            visitor_context.close()
    step("customer link: items, prices, sign invoice 1030, receipt", device, customer_link_shows_work)

    def fleet_customer_link():
        """Dec 7, Jae: fleet customers see every vehicle's history from their link and book new service from there.
        Opened with no sign-in: both vehicles, each visit's total matching its bill, the unpaid finished visit as the
        balance; then Book service for the X3 lands the visit on this fleet customer and the X3, not a new customer."""
        visitor_context = page.context.browser.new_context(**page_options)
        try:
            v = visitor_context.new_page()
            v.goto(BASE + "/status/walkthrough-fleet-x3", wait_until="networkidle")
            assert "/login" not in v.url, "fleet link asked for a sign-in"
            v.click("#fleet-jump")
            fleet = v.locator("#fleet")
            assert fleet.is_visible(), "no fleet section"
            assert fleet.locator(".fleet-vehicle").count() == 2, fleet.locator(".fleet-vehicle").count()
            assert fleet.locator(".fleet-vehicle").first.get_attribute("data-vehicle-id") == "31", "this visit's vehicle not first"
            text = fleet.inner_text()
            assert "2020 volkswagen tiguan" in text.lower() and "2016 bmw x3" in text.lower(), text[:400]
            assert "(null)" not in text and "None" not in text.split(), text[:400]
            tiguan = fleet.locator("li.fleet-visit[data-ro='30'] .fleet-amt")
            assert tiguan.get_attribute("data-total") == "372.06", tiguan.get_attribute("data-total")
            balance = fleet.locator("#fleet-balance").get_attribute("data-balance")
            assert balance == "372.06", f"fleet balance {balance}"
            x3_visit = fleet.locator("li.fleet-visit[data-ro='31']").inner_text()
            assert "estimate $75.00" in x3_visit.lower(), x3_visit
            book = fleet.locator(".fleet-vehicle[data-vehicle-id='31'] a:has-text('Book service')")
            box = book.bounding_box()
            assert box and box["x"] + box["width"] <= v.viewport_size["width"], "Book service is off the screen"
            measure(v, "fleet-customer-link", device, 200, [])
            book.click()
            v.wait_for_load_state("networkidle")
            panel = v.inner_text("#fleet-booking")
            assert "booking for fleetcase rentals" in panel.lower() and "2016 bmw x3" in panel.lower(), panel
            v.click("a[href^='/site/book?service=diagnostic']")
            v.locator("label.choice", has=v.locator("input[name=slot_id]")).first.click()
            assert v.locator("[name=first_name]").count() == 0, "fleet booking asked for their name again"
            v.check("input[name=contact_method][value=text]")
            v.fill("[name=notes]", f"Made-up fleet booking ({device})")
            measure(v, "fleet-booking-form", device, 200, [])
            v.click("form[action='/site/book'] button[type=submit]")
            v.wait_for_url("**/site/book/received")
            assert v.locator("#fleet-back").is_visible(), "no way back to their vehicles"
            reference = v.inner_text("#ref").strip()
            measure(v, "fleet-booked", device, 200, [])
        finally:
            visitor_context.close()
        job = re.search(r"WEB-(\d+)", reference).group(1)
        page.goto(f"{BASE}/ro/{job}")
        if "/login" in page.url:
            login()
            page.goto(f"{BASE}/ro/{job}")
        body = page.inner_text("body")
        low = body.lower()
        assert "fleetcase" in low and "x3" in low, "fleet booking did not land on the fleet customer's X3: " + body[:400]
        assert "booked by fleet customer fleetcase rentals" in low, body[:400]
    step("fleet customer link: all vehicles, right totals, booking lands on the fleet", device, fleet_customer_link)


    def job_photos_and_videos():
        """Dec 6, Jae: no place to upload photos and videos so the customer sees what she's approving. Upload a video
        and a photo to one estimate job and its why note, then open her link and approval page with no sign-in: they
        sit inside that job, and the video loads and plays in place."""
        root = Path(__file__).resolve().parents[2]
        webm = (root / "tests" / "fixtures" / "sample-clip.webm").read_bytes()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:160]))
        page.goto(f"{BASE}/ro/11", wait_until="networkidle")
        block = page.locator("[data-job-block='Front air struts']")
        block.scroll_into_view_if_needed()
        files = block.locator("[data-job-files='Front air struts'] li")
        before = files.count()
        add = block.get_by_text("+ Photo or video")
        box = add.bounding_box()
        assert box and box["x"] + box["width"] <= page.viewport_size["width"], "+ Photo or video is off the screen"
        block.locator("input[type=file]").set_input_files([
            {"name": f"strut-{device}.webm", "mimeType": "video/webm", "buffer": webm},
            {"name": f"strut-{device}.png", "mimeType": "image/png", "buffer": ITEM_PNG}])
        expect(block.locator("[data-job-note='Front air struts']")).to_contain_text("Saved 2 files", timeout=20000)
        expect(files).to_have_count(before + 2)
        block.locator("textarea[name=why]").fill("Both front air struts leak, so the truck sits low overnight.")
        block.get_by_role("button", name="Save why").click()
        expect(block.locator("[data-job-why-note='Front air struts']")).to_contain_text("Saved", timeout=10000)
        assert not errors, errors
        measure(page, "job-media-staff", device, 200, [])

        visitor_context = page.context.browser.new_context(**page_options)
        try:
            v = visitor_context.new_page()
            for path, inside, label in (("/status/walkthrough-job-media-token", "[data-job-why='Front air struts']", "customer-link-job-media"),
                                        ("/sign/ro/walkthrough-job-media-token", ".job-group[data-job='Front air struts']", "approval-job-media")):
                v.goto(BASE + path, wait_until="networkidle")
                assert "/login" not in v.url, "customer page asked for a sign-in"
                job = v.locator(inside)
                assert "truck sits low overnight" in job.inner_text(), "why note missing under the job"
                video = job.locator("video").last
                video.scroll_into_view_if_needed()
                assert video.get_attribute("playsinline") is not None, "video would leave the page on an iPhone"
                v.wait_for_function("(el) => el.readyState >= 1", arg=video.element_handle(), timeout=15000)
                vbox = video.bounding_box()
                assert vbox and vbox["width"] >= 200 and vbox["x"] + vbox["width"] <= v.viewport_size["width"] + 1, vbox
                video.evaluate("(el) => { el.muted = true; return el.play(); }")
                v.wait_for_function("(el) => el.currentTime > 0", arg=video.element_handle(), timeout=15000)
                assert job.locator("img").count() >= 1, "photo missing under the job"
                measure(v, label, device, 200, [])
        finally:
            visitor_context.close()
    step("photos and videos on each job, on her link and approval page", device, job_photos_and_videos)

    def reply_sheet():
        # The screen a text alert opens: right customer and job, money that adds up, the job link goes into the
        # reply, Send answers once, and the sheet locks when someone else answers while it's open.
        answer, other = (20, 22) if device == "phone" else (21, 23)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:160]))
        page.goto(f"{BASE}/dashboard/inbox?reply={answer}", wait_until="networkidle")
        sheet = page.locator("section.rs[data-sheet]")
        expect(sheet).to_be_visible()
        text = sheet.inner_text()
        assert "Robin" in text and "2016 BMW X3" in text, text[:300]
        assert f"(sheet {answer})" in text, "the sheet shows another text"
        money = sheet.locator(".rs-money").inner_text().replace("\n", " ")
        assert "$300.00" in money and "$100.00" in money and "$200.00" in money, money
        box, width = sheet.bounding_box(), page.viewport_size["width"]
        assert box["x"] >= -1 and box["x"] + box["width"] <= width + 1, box
        if device == "desktop":
            assert box["width"] <= 540, "the sheet should be a centred card on a computer"
        measure(page, "reply-sheet-open", device, 200, [])
        reply = sheet.locator("textarea[name=reply_text]")
        assert "ready after 4" in reply.input_value(), "suggested reply missing"
        sheet.get_by_role("button", name="Job link").click()
        assert "/status/walkthrough-reply-sheet-token" in reply.input_value(), reply.input_value()
        reply.fill("Walkthrough reply: ready after 4.")
        sheet.get_by_role("button", name="Send to Robin").click()
        expect(page.locator(".rs-done")).to_contain_text("answered", timeout=15000)
        expect(page.locator("section.rs button.rs-send")).to_be_disabled()
        again = page.request.post(f"{BASE}/dispatch/{answer}/decide", headers={"Accept": "application/json"},
                                  form={"decision": "approve", "expected_message_id": f"MSGsheet{answer}",
                                        "reply_text": "second tap", "next": "/dashboard/inbox"}, max_redirects=0)
        assert again.status == 409, f"a second send was not refused: {again.status}"
        measure(page, "reply-sheet-sent", device, 200, [])

        page.goto(f"{BASE}/dashboard/inbox?reply={other}", wait_until="networkidle")
        sheet = page.locator("section.rs[data-sheet]")
        sheet.locator("textarea[name=reply_text]").fill("This should never go out.")
        closed = page.request.post(f"{BASE}/dispatch/{other}/decide", headers={"Accept": "application/json"},
                                   form={"decision": "decline", "expected_message_id": f"MSGsheet{other}",
                                         "next": "/dashboard/inbox"}, max_redirects=0)
        assert closed.status in (200, 303), closed.status
        page.evaluate("document.dispatchEvent(new Event('app:changed'))")
        expect(page.locator("[data-sheet-live]")).to_contain_text("already answered", timeout=10000)
        expect(sheet.get_by_role("button", name="Send to Robin")).to_be_disabled()
        measure(page, "reply-sheet-locked", device, 200, [])
        page.locator("[data-sheet-close]").last.click()
        expect(page.locator("section.rs")).to_have_count(0)
        assert "reply=" not in page.url, page.url
        assert not errors, errors
    step("text alert reply sheet: right job, money, send once, locks", device, reply_sheet)
    def phone_alerts():
        # A customer text reaches the owner's device: the dashboard tries the alert right away and Settings shows
        # how it went. The device is made up, so Apple turns it away; a real phone shows "Working" instead.
        import base64, time as _time, uuid
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        page.goto(BASE + "/settings")
        if "/login" in page.url:
            login()
        made = page.request.post(BASE + "/app/push/setup", max_redirects=0)
        assert made.status in (303, 200), made.status
        point = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        endpoint = f"https://web.push.apple.com/walkthrough-{device}-{uuid.uuid4().hex}"
        sub = page.request.post(BASE + "/app/push/subscribe", data={"endpoint": endpoint,
                                "keys": {"p256dh": b64(point), "auth": b64(uuid.uuid4().bytes)}})
        assert sub.ok, sub.text()
        page.goto(BASE + "/settings")
        devices = page.locator("[data-push-devices] [data-push-device]")
        assert devices.count() >= 1, "Settings doesn't list this device"
        assert "No alert sent yet" in devices.first.inner_text(), devices.first.inner_text()
        words = f"Is my truck ready yet? ({device} alert check)"
        sent = page.request.post(BASE + "/internal/dispatch/intake",
                                 headers={"X-Internal-Key": "walkthrough-task-fixture-key"},
                                 data={"conversationId": f"walk-alerts-{device}", "messageId": uuid.uuid4().hex,
                                       "phone": "+16025550142", "body": words, "contactName": "Alert Check"})
        assert sent.ok, sent.text()
        state = ""
        for _ in range(30):  # the alert goes out from the background, a moment after the text is saved
            page.goto(BASE + "/settings")
            state = page.locator("[data-push-devices] [data-push-device]").first.inner_text()
            if "No alert sent yet" not in state:
                break
            _time.sleep(1)
        assert "No alert sent yet" not in state, "no alert was tried for the customer text: " + state
        assert "iPhone or iPad" in state, state
        measure(page, "settings-alert-devices", device, 200, [])
        page.goto(BASE + "/dashboard/inbox")  # where the alert opens
        assert "Alert Check" in page.inner_text("body") or words in page.inner_text("body"), "the text isn't where the alert opens"
        measure(page, "alert-opens-inbox", device, 200, [])
    step("a customer text alerts the owner's device and shows in Settings", device, phone_alerts)


    def repair_report():
        """Dec 7, Jae: every job's final invoice shows the tech notes (with a switch for shop-only ones), test results
        with their reading, what's next, and before and after photos. Add a note, a test, a next step and a shop-only
        note on the job page, then open the customer's link with no sign-in: the report shows exactly the shown
        ones, the shop's own notes never show, the bill doesn't move, and the before and after pair fits the screen."""
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)[:160]))
        page.goto(f"{BASE}/ro/12", wait_until="networkidle")
        card = page.locator("#job-report")
        card.scroll_into_view_if_needed()
        for kind, body, reading in (("note", f"Cleaned the cable ends ({device})", ""),
                                    ("test", f"Battery load test ({device})", "12.6 V, 700 of 720 CCA"),
                                    ("next", f"Recheck the battery in six months ({device})", ""),
                                    ("note", f"Battery cost us $142 ({device})", "")):
            form = page.locator("form[data-report-add]")
            form.locator("[name=kind]").select_option(kind)
            form.locator("[name=body]").fill(body)
            if reading:
                form.locator("[name=reading]").fill(reading)
                form.locator("[name=result]").select_option("pass")
            box = form.get_by_role("button", name="Add to the report").bounding_box()
            assert box and box["height"] >= 43 and box["x"] + box["width"] <= page.viewport_size["width"] + 1, box
            with page.expect_navigation():
                form.get_by_role("button", name="Add to the report").click()
            page.wait_for_load_state("networkidle")
        hidden = page.locator("[data-report-item]", has_text=f"Battery cost us $142 ({device})")
        expect(hidden).to_contain_text("Shop only: it has a price in it")
        expect(hidden.get_by_role("button", name="Show the customer")).to_be_visible()
        assert not errors, errors
        measure(page, "repair-report-staff", device, 200, [])

        visitor_context = page.context.browser.new_context(**page_options)
        try:
            v = visitor_context.new_page()
            v.goto(BASE + "/status/walkthrough-report-token", wait_until="networkidle")
            assert "/login" not in v.url, "customer page asked for a sign-in"
            report = v.locator("#report")
            text = report.inner_text()
            for want in (f"Cleaned the cable ends ({device})", f"Battery load test ({device})", "12.6 V, 700 of 720 CCA",
                         "Passed", f"Recheck the battery in six months ({device})", "Old battery, corroded posts",
                         "New battery installed", "Before", "After"):
                assert want in text, f"{want!r} missing from the report"
            body = v.inner_text("body")
            for never in ("$142", "AutoZone", "gas cap"):
                assert never not in body, f"shop-only {never!r} reached the customer"
            assert v.locator("[data-total]").first.get_attribute("data-total") == "75.00", "the bill moved"
            pics = report.locator(".report-pair img")
            assert pics.count() == 2, pics.count()
            for i in range(2):
                b = pics.nth(i).bounding_box()
                assert b and b["width"] >= 80 and b["x"] + b["width"] <= v.viewport_size["width"] + 1, b
            measure(v, "customer-repair-report", device, 200, [])
        finally:
            visitor_context.close()
    step("repair report on the job and the customer's link", device, repair_report)


DEVICE_OPTIONS = {"phone": {"viewport": {"width": 390, "height": 844}, "has_touch": True, "is_mobile": True, "device_scale_factor": 2},
                  "desktop": {"viewport": {"width": 1440, "height": 900}}}

with sync_playwright() as p:
    browser = p.chromium.launch()
    for device, options in [("phone", {"viewport": {"width": 390, "height": 844}, "has_touch": True, "is_mobile": True, "device_scale_factor": 2}),
                            ("desktop", {"viewport": {"width": 1440, "height": 900}})]:
        context = browser.new_context(**options)
        page = context.new_page()
        page.goto(BASE + "/login")
        measure(page, "login", device, 200, [])
        flows(page, device)
        for label, path in PAGES:
            try:
                visit(page, device, label, path)
            except Exception as error:
                results.append({"device": device, "page": label, "status": 0, "errors": [str(error)[:200]]})
        context.close()
    browser.close()
(OUT / "report.json").write_text(json.dumps(results, indent=1))
# A nonexistent repair order is deliberately probed on each device. A 404 is
# the expected security/error-handling result, not a failed acceptance check.
# Fail the walkthrough if that page unexpectedly succeeds or gives a 5xx.
unexpected = []
expected_not_found = []
for result in results:
    if result.get("page") == "missing-page":
        if result.get("status") == 404:
            expected_not_found.append(result)
        else:
            unexpected.append(result)
    elif (result.get("ok") is False or result.get("status", 200) >= 400 or result.get("overflow", 0) > 2
          or result.get("offscreenButtons") or result.get("errors")):
        unexpected.append(result)
print(json.dumps(unexpected, indent=1))
print(f"{len(results)} checks, {len(unexpected)} failures, {len(expected_not_found)} expected 404 probes")
sys.exit(1 if unexpected else 0)
