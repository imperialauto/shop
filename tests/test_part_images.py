"""Part pictures on part lines and the parts list. Made-up data only; never touches the network."""
import unittest
from unittest.mock import patch

import httpx

from test_agent_api import _Setup

from app import owner_sheet, part_images
from app.models import Customer, LineItem, PartsOrder, RepairOrder, RoAttachment, Vehicle
from app.routes.repair_orders import line_item_revision

PUBLIC_IP = "93.184.216.34"
PIC = "https://cdn.parts.example/img/water-pump.jpg"
PAGE = "https://parts.example/product/water-pump-aw5104"


def page(meta: str) -> bytes:
    return f"<html><head><title>Pump</title>{meta}</head><body>Water pump</body></html>".encode()


class _Net:
    """A fake network: DNS answers from a table, HTTP from a handler. Records every request."""

    def __init__(self, dns=None, handler=None):
        self.dns = dns or {}
        self.handler = handler or (lambda request: httpx.Response(404))
        self.requests = []

    def resolve(self, host):
        if host not in self.dns:
            raise OSError("no such host")
        return self.dns[host]

    def send(self, request):
        self.requests.append(request)
        return self.handler(request)

    def __enter__(self):
        self.patches = [patch.object(part_images, "_resolve", self.resolve),
                        patch.object(part_images, "_transport", httpx.MockTransport(self.send))]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


def html_net(meta='<meta property="og:image" content="/img/water-pump.jpg">'):
    return _Net({"parts.example": [PUBLIC_IP]},
                lambda r: httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=page(meta)))


class CleanUrlTests(unittest.TestCase):
    def test_plain_https_links_pass(self):
        self.assertEqual(part_images.clean_image_url(" " + PIC + " "), PIC)
        self.assertEqual(part_images.clean_image_url("https://parts.example/p?id=5&s=1"), "https://parts.example/p?id=5&s=1")

    def test_everything_else_is_refused(self):
        for bad in (None, "", "http://parts.example/a.jpg", "javascript:alert(1)", "data:image/png;base64,AAAA",
                    "https://user:pw@parts.example/a.jpg", "https://user@parts.example/a.jpg",
                    "https://parts.example/a b.jpg", "https://parts.example/a\x00.jpg", "https://parts.example/a\n.jpg",
                    "https:///a.jpg", "ftp://parts.example/a.jpg", "https://parts.example/" + "a" * 2000, 42):
            self.assertIsNone(part_images.clean_image_url(bad), bad)


class FetchGuardTests(unittest.TestCase):
    def test_a_picture_link_is_used_without_fetching(self):
        with _Net() as net:
            self.assertEqual(part_images.image_from_link(PIC), PIC)
        self.assertEqual(net.requests, [])

    def test_http_is_refused_without_fetching(self):
        with _Net({"parts.example": [PUBLIC_IP]}) as net:
            self.assertIsNone(part_images.image_from_link("http://parts.example/product/1"))
        self.assertEqual(net.requests, [])

    def test_hosts_on_private_addresses_are_refused(self):
        for addresses in (["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["192.168.1.20"], ["::1"],
                          ["fd00::1"], ["::ffff:127.0.0.1"], ["100.64.0.1"], [PUBLIC_IP, "10.0.0.5"]):
            with html_net() as net:
                net.dns["parts.example"] = addresses
                self.assertIsNone(part_images.image_from_link(PAGE), addresses)
            self.assertEqual(net.requests, [], addresses)

    def test_address_literals_and_odd_ports_are_refused(self):
        for url in ("https://127.0.0.1/p", "https://169.254.169.254/latest/meta-data", "https://[::1]/p",
                    "https://localhost/p", "https://parts.example:8443/p"):
            with html_net() as net:
                self.assertIsNone(part_images.image_from_link(url), url)
            self.assertEqual(net.requests, [], url)

    def test_redirect_to_a_private_host_is_refused(self):
        def handler(request):
            return httpx.Response(302, headers={"location": "https://inside.example/admin"})
        with _Net({"parts.example": [PUBLIC_IP], "inside.example": ["10.1.2.3"]}, handler) as net:
            self.assertIsNone(part_images.image_from_link(PAGE))
        self.assertEqual(len(net.requests), 1)

    def test_too_many_redirects_give_up(self):
        def handler(request):
            return httpx.Response(302, headers={"location": "/next" + str(len(net.requests))})
        with _Net({"parts.example": [PUBLIC_IP]}, handler) as net:
            self.assertIsNone(part_images.image_from_link(PAGE))
        self.assertEqual(len(net.requests), part_images.MAX_REDIRECTS + 1)

    def test_connection_is_pinned_to_the_checked_address(self):
        with html_net() as net:
            part_images.image_from_link(PAGE)
        request = net.requests[0]
        self.assertEqual(request.url.host, PUBLIC_IP)
        self.assertEqual(request.headers["host"], "parts.example")
        self.assertEqual(request.extensions.get("sni_hostname"), "parts.example")
        self.assertIn("Mozilla/5.0", request.headers["user-agent"])

    def test_errors_return_nothing(self):
        def boom(request):
            raise httpx.ConnectTimeout("slow")
        with _Net({"parts.example": [PUBLIC_IP]}, boom):
            self.assertIsNone(part_images.image_from_link(PAGE))
        with _Net({"parts.example": [PUBLIC_IP]}, lambda r: httpx.Response(500)):
            self.assertIsNone(part_images.image_from_link(PAGE))
        with _Net({}):  # host doesn't resolve
            self.assertIsNone(part_images.image_from_link(PAGE))


class PageImageTests(unittest.TestCase):
    def test_og_image_is_read_and_resolved(self):
        with html_net():
            self.assertEqual(part_images.image_from_link(PAGE), "https://parts.example/img/water-pump.jpg")

    def test_twitter_then_image_src_are_fallbacks(self):
        with html_net('<meta name="twitter:image" content="https://cdn.parts.example/t.png">'):
            self.assertEqual(part_images.image_from_link(PAGE), "https://cdn.parts.example/t.png")
        with html_net('<link rel="image_src" href="pics/p.webp">'):
            self.assertEqual(part_images.image_from_link(PAGE), "https://parts.example/product/pics/p.webp")
        with html_net('<meta property="og:image" content="http://insecure.example/p.jpg">'):
            self.assertIsNone(part_images.image_from_link(PAGE))
        with html_net(""):
            self.assertIsNone(part_images.image_from_link(PAGE))

    def test_a_link_that_serves_a_picture_is_used(self):
        net = _Net({"parts.example": [PUBLIC_IP]},
                   lambda r: httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8\xff"))
        with net:
            self.assertEqual(part_images.image_from_link("https://parts.example/pic?id=9"), "https://parts.example/pic?id=9")

    def test_redirect_to_a_public_page_is_followed(self):
        def handler(request):
            if request.url.path == "/p/1":
                return httpx.Response(301, headers={"location": "https://www.parts.example/item/1"})
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  content=page('<meta property="og:image" content="/i/1.jpg">'))
        with _Net({"parts.example": [PUBLIC_IP], "www.parts.example": [PUBLIC_IP]}, handler) as net:
            self.assertEqual(part_images.image_from_link("https://parts.example/p/1"), "https://www.parts.example/i/1.jpg")
        self.assertEqual(net.requests[1].headers["host"], "www.parts.example")


class _Job(_Setup):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            c = Customer(first_name="Pat", last_name="Example", phone="6025550100")
            db.add(c)
            db.flush()
            v = Vehicle(customer_id=c.id, year=2014, make="Mercedes", model="Sprinter")
            db.add(v)
            db.flush()
            ro = RepairOrder(customer_id=c.id, vehicle_id=v.id, status="approval_received", public_token="t" * 40)
            db.add(ro)
            db.flush()
            li = LineItem(repair_order_id=ro.id, description="Water pump", item_type="part", quantity=1,
                          unit_price=180, approval="approved")
            db.add(li)
            db.commit()
            self.ro_id, self.li_id = ro.id, li.id
        self.owner = self.sign_in("owner")

    def line(self, li_id=None):
        with self.Session() as db:
            li = db.get(LineItem, li_id or self.li_id)
            db.expunge(li)
            return li


class JobPageTests(_Job):
    def test_add_part_line_with_a_product_link_shows_its_picture(self):
        with html_net():
            response = self.owner.post(f"/ro/{self.ro_id}/add-line-item", data={
                "description": "Thermostat", "item_type": "part", "quantity": "1", "unit_price": "40",
                "part_link": PAGE})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("pic=", response.headers["location"])
        with self.Session() as db:
            li = db.query(LineItem).filter(LineItem.description == "Thermostat").one()
            self.assertEqual((li.part_link, li.part_image_url), (PAGE, "https://parts.example/img/water-pump.jpg"))
            self.assertIsNone(li.approval)
        html = self.owner.get(f"/ro/{self.ro_id}").text
        self.assertIn('src="https://parts.example/img/water-pump.jpg"', html)
        self.assertIn('referrerpolicy="no-referrer"', html)
        self.assertIn('loading="lazy"', html)
        self.assertIn('alt="Thermostat"', html)
        self.assertIn(f'href="{PAGE}"', html)

    def test_link_with_no_picture_is_kept_and_said_so(self):
        with html_net(""):
            response = self.owner.post(f"/ro/{self.ro_id}/add-line-item", data={
                "description": "Fan clutch", "item_type": "part", "quantity": "1", "unit_price": "90",
                "part_link": PAGE})
        self.assertIn("pic=none", response.headers["location"])
        response = self.owner.post(f"/ro/{self.ro_id}/add-line-item", data={
            "description": "Belt", "item_type": "part", "quantity": "1", "unit_price": "30",
            "part_link": "http://parts.example/belt"})
        self.assertIn("pic=bad", response.headers["location"])
        with self.Session() as db:
            belt = db.query(LineItem).filter(LineItem.description == "Belt").one()
            self.assertIsNone(belt.part_link)
        self.assertIn("no picture could be read", self.owner.get(f"/ro/{self.ro_id}?pic=none").text)

    def test_labor_lines_ignore_the_link_and_lines_without_pictures_add_nothing(self):
        before = self.owner.get(f"/ro/{self.ro_id}").text
        self.assertNotIn("part-thumb", before.split('id="line-items"')[1].split("</table>")[0])
        with _Net() as net:
            self.owner.post(f"/ro/{self.ro_id}/add-line-item", data={
                "description": "Labor", "item_type": "labor", "quantity": "1", "unit_price": "150", "part_link": PIC})
        self.assertEqual(net.requests, [])
        with self.Session() as db:
            self.assertIsNone(db.query(LineItem).filter(LineItem.description == "Labor").one().part_link)

    def test_editing_only_the_picture_keeps_the_customer_answer(self):
        revision = line_item_revision(self.line())
        page_html = self.owner.get(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}").text
        self.assertIn('name="part_link"', page_html)
        response = self.owner.post(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}", data={
            "description": "Water pump", "item_type": "part", "quantity": "1", "unit_price": "180",
            "revision": revision, "part_link": PIC, "part_link_shown": "1"})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn("line_changed", response.headers["location"])
        li = self.line()
        self.assertEqual((li.approval, li.changed_from, li.part_image_url, li.part_link), ("approved", None, PIC, PIC))
        self.assertEqual(line_item_revision(li), revision)  # picture is not part of the price/approval hash
        edit_html = self.owner.get(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}").text
        self.assertIn(f'src="{PIC}"', edit_html)
        self.assertIn('width="160"', edit_html)
        # Clearing it takes the picture off, still without asking the customer again.
        self.owner.post(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}", data={
            "description": "Water pump", "item_type": "part", "quantity": "1", "unit_price": "180",
            "revision": revision, "part_link": "", "part_link_shown": "1"})
        li = self.line()
        self.assertEqual((li.approval, li.part_image_url, li.part_link), ("approved", None, None))

    def test_bad_link_or_old_form_leaves_the_picture_alone(self):
        with self.Session() as db:
            db.get(LineItem, self.li_id).part_image_url = PIC
            db.commit()
        form = {"description": "Water pump", "item_type": "part", "quantity": "1", "unit_price": "180",
                "revision": line_item_revision(self.line())}
        response = self.owner.post(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}",
                                   data={**form, "part_link": "http://x.example/a.jpg", "part_link_shown": "1"})
        self.assertIn("pic=bad", response.headers["location"])
        self.owner.post(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}", data=form)
        self.assertEqual((self.line().part_image_url, self.line().approval), (PIC, "approved"))

    def test_price_change_with_picture_still_goes_back_to_customer(self):
        response = self.owner.post(f"/ro/{self.ro_id}/edit-line-item/{self.li_id}", data={
            "description": "Water pump", "item_type": "part", "quantity": "1", "unit_price": "200",
            "revision": line_item_revision(self.line()), "part_link": PIC, "part_link_shown": "1"})
        self.assertIn("line_changed=back", response.headers["location"])
        li = self.line()
        self.assertEqual((li.approval, li.part_image_url), ("pending", PIC))

    def test_a_photo_tied_to_the_line_is_its_picture(self):
        with self.Session() as db:
            att = RoAttachment(repair_order_id=self.ro_id, line_item_id=self.li_id, filename="pump.jpg",
                               content_type="image/jpeg", size=3, data=b"\xff\xd8\xff", visibility="internal",
                               uploaded_by="owner")
            db.add(att)
            db.commit()
            att_id = att.id
        html = self.owner.get(f"/ro/{self.ro_id}").text
        self.assertIn(f'src="/ro/{self.ro_id}/attachments/{att_id}"', html)
        with self.Session() as db:
            db.get(LineItem, self.li_id).part_image_url = PIC
            db.commit()
        html = self.owner.get(f"/ro/{self.ro_id}").text
        self.assertIn(f'src="{PIC}"', html)


class PartsListTests(_Job):
    def test_parts_card_shows_the_part_lines_picture_and_its_own(self):
        with self.Session() as db:
            db.get(LineItem, self.li_id).part_image_url = PIC
            db.add(PartsOrder(repair_order_id=self.ro_id, description="Water pump", status="ordered", vendor="AutoZone"))
            db.add(PartsOrder(repair_order_id=self.ro_id, description="Thermostat", status="ordered",
                              image_url="https://cdn.parts.example/t.png"))
            db.add(PartsOrder(repair_order_id=self.ro_id, description="Gasket", status="ordered"))
            db.commit()
        html = self.owner.get(f"/ro/{self.ro_id}").text
        card = html.split('id="parts"')[1].split('id="parts-sourcing"')[0]
        self.assertIn(f'src="{PIC}"', card)
        self.assertIn('src="https://cdn.parts.example/t.png"', card)
        self.assertIn('alt="Thermostat"', card)
        self.assertNotIn('alt="Gasket"', card)
        # A picture the store won't let the browser load turns into a "Part link"; the link is never lost.
        self.assertIn("a.textContent='Part link'", card)
        self.assertNotIn(".remove()", card)

    def test_parts_card_add_with_a_picture_link(self):
        with html_net():
            response = self.owner.post(f"/ro/{self.ro_id}/parts/add", data={
                "description": "Thermostat", "quantity": "1", "picture": PAGE})
        self.assertIn("parts=added", response.headers["location"])
        with self.Session() as db:
            self.assertEqual(db.query(PartsOrder).one().image_url, "https://parts.example/img/water-pump.jpg")
        response = self.owner.post(f"/ro/{self.ro_id}/parts/add", data={
            "description": "Belt", "quantity": "1", "picture": "http://parts.example/x.jpg"})
        self.assertIn("parts_error=", response.headers["location"])

    def test_parts_card_keeps_the_link_when_the_store_page_gives_no_picture(self):
        blocked = _Net({"parts.example": [PUBLIC_IP]}, lambda r: httpx.Response(403))
        with blocked:
            response = self.owner.post(f"/ro/{self.ro_id}/parts/add", data={
                "description": "Front brake rotor", "quantity": "2", "picture": PAGE})
        self.assertIn("parts=nopic", response.headers["location"])
        with self.Session() as db:
            part = db.query(PartsOrder).one()
            self.assertEqual((part.part_link, part.image_url), (PAGE, None))
            part_id = part.id
        html = self.owner.get(f"/ro/{self.ro_id}?parts=nopic").text
        card = html.split('id="parts"')[1].split('id="parts-sourcing"')[0]
        self.assertIn("didn't share a picture", card)
        self.assertIn(f'href="{PAGE}"', card)
        self.assertIn("Part link", card)
        self.assertIn(f'value="{PAGE}"', card)  # the edit box shows the kept link
        # Pasting the picture's own address later shows it, and tapping still opens the product page.
        form = {"description": "Front brake rotor", "quantity": "2", "cost": "58.99", "picture_shown": "1"}
        with _Net() as net:
            response = self.owner.post(f"/ro/{self.ro_id}/parts/{part_id}/edit", data={**form, "picture": PIC})
        self.assertEqual(net.requests, [])
        self.assertIn("parts=saved", response.headers["location"])
        with self.Session() as db:
            part = db.get(PartsOrder, part_id)
            self.assertEqual((part.part_link, part.image_url), (PIC, PIC))
        # Saving the same link again changes nothing and reads nothing.
        with _Net() as net:
            self.owner.post(f"/ro/{self.ro_id}/parts/{part_id}/edit", data={**form, "picture": PIC})
        self.assertEqual(net.requests, [])

    def test_parts_card_edit_keeps_or_clears_the_picture(self):
        with self.Session() as db:
            part = PartsOrder(repair_order_id=self.ro_id, description="Thermostat", status="ordered", image_url=PIC)
            db.add(part)
            db.commit()
            part_id = part.id
        form = {"description": "Thermostat", "quantity": "1", "cost": "10"}
        with _Net() as net:
            self.owner.post(f"/ro/{self.ro_id}/parts/{part_id}/edit", data=form)  # an old form with no box
            self.owner.post(f"/ro/{self.ro_id}/parts/{part_id}/edit", data={**form, "picture_shown": "1", "picture": PIC})
        self.assertEqual(net.requests, [])
        with self.Session() as db:
            self.assertEqual(db.get(PartsOrder, part_id).image_url, PIC)
        self.owner.post(f"/ro/{self.ro_id}/parts/{part_id}/edit", data={**form, "picture_shown": "1", "picture": ""})
        with self.Session() as db:
            self.assertIsNone(db.get(PartsOrder, part_id).image_url)

    def test_sourcing_record_from_a_part_line_carries_the_picture_to_the_parts_run(self):
        with self.Session() as db:
            li = db.get(LineItem, self.li_id)
            li.part_image_url, li.part_link = PIC, PAGE
            db.commit()
            ro = db.get(RepairOrder, self.ro_id)
            record = owner_sheet.save_source(db, ro, li, 84.99, "AW5104", "AutoZone")
            db.commit()
            self.assertEqual(record.image_url, PIC)
        sheet = self.owner.get(f"/finance/jobs/{self.ro_id}").text
        run = sheet.split("Parts run")[1]
        self.assertIn(f'src="{PIC}"', run)
        self.assertIn(f'href="{PAGE}"', run)


class AgentTests(_Job):
    def test_agent_adds_a_part_line_with_a_picture(self):
        _, headers = self.issue()
        with _Net() as net:
            response = self.client.post(f"/internal/agent/v1/jobs/{self.ro_id}/lines", headers=headers, json=[
                {"description": "Thermostat", "item_type": "part", "unit_price": 40, "image_url": PIC,
                 "part_link": PAGE},
                {"description": "Labor", "item_type": "labor", "unit_price": 150, "image_url": PIC}])
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(net.requests, [])  # a picture was sent, so the page is not read
        lines = {li["description"]: li for li in response.json()["lines"]}
        self.assertEqual((lines["Thermostat"]["image_url"], lines["Thermostat"]["part_link"]), (PIC, PAGE))
        self.assertIsNone(lines["Labor"]["image_url"])

    def test_agent_product_link_only_reads_the_page(self):
        _, headers = self.issue()
        with html_net():
            response = self.client.post(f"/internal/agent/v1/jobs/{self.ro_id}/lines", headers=headers, json=[
                {"description": "Thermostat", "item_type": "part", "unit_price": 40, "part_link": PAGE}])
        self.assertEqual(response.status_code, 201, response.text)
        line = next(li for li in response.json()["lines"] if li["description"] == "Thermostat")
        self.assertEqual(line["image_url"], "https://parts.example/img/water-pump.jpg")

    def test_agent_bad_links_are_refused(self):
        _, headers = self.issue()
        for bad in ({"image_url": "http://parts.example/a.jpg"}, {"part_link": "javascript:alert(1)"},
                    {"image_url": "https://u:p@parts.example/a.jpg"}):
            response = self.client.post(f"/internal/agent/v1/jobs/{self.ro_id}/lines", headers=headers, json=[
                {"description": "Thermostat", "item_type": "part", "unit_price": 40, **bad}])
            self.assertEqual(response.status_code, 422, bad)
        with self.Session() as db:
            self.assertEqual(db.query(LineItem).count(), 1)


class CustomerPagesTests(_Job):
    def test_customer_pages_never_show_the_part_picture(self):
        with self.Session() as db:
            li = db.get(LineItem, self.li_id)
            li.part_image_url, li.part_link, li.approval = PIC, PAGE, "pending"
            db.add(PartsOrder(repair_order_id=self.ro_id, description="Water pump", status="ordered", image_url=PIC))
            db.commit()
        customer = self.client
        approval = customer.get(f"/sign/ro/{'t' * 40}")
        self.assertEqual(approval.status_code, 200)
        self.assertIn("Water pump", approval.text)
        status = customer.get(f"/status/{'t' * 40}")
        self.assertEqual(status.status_code, 200)
        for html in (approval.text, status.text):
            self.assertNotIn("cdn.parts.example", html)
            self.assertNotIn("parts.example/product", html)
            self.assertNotIn("part-thumb", html)


if __name__ == "__main__":
    unittest.main()
