"""Claude's shop prices tool: labor rates, shop supplies and booking prices. Made-up data only."""
import json
import unittest

import fixture_environment  # noqa: F401

from app import agent_connector, agent_keys, business_settings as store, pricing, shop_supplies
from app.public_site import approved_bookable_services
from test_agent_api import PASSWORD, _Setup

PRICES = "/internal/agent/v1/settings/prices"
READER = ["customers:read", "estimates:read"]


class PricesTool(_Setup):
    def test_reading_prices_needs_only_estimates_read(self):
        _, headers = self.issue(scopes=READER)
        r = self.client.get(PRICES, headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["labor_rates"]["shop"]["amount"], pricing.DEFAULT_RATES["shop"])
        self.assertIn("oil-change", {b["service"] for b in body["booking_prices"]})

    def test_changing_prices_is_refused_without_the_new_permission(self):
        _, headers = self.issue(scopes=READER + ["estimates:write"])
        r = self.client.post(PRICES, headers=headers, json={"labor_rates": {"shop": 160}})
        self.assertEqual(r.status_code, 403, r.text)
        self.assertEqual(pricing.rates()["shop"], 150.0)

    def test_labor_rate_change_is_saved_logged_and_kept_in_history(self):
        key_id, headers = self.issue(scopes=READER + ["settings:prices"])
        r = self.client.post(PRICES, headers=headers, json={"labor_rates": {"shop": 160, "diesel": 185}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["changed"])
        self.assertEqual(pricing.rates()["shop"], 160.0)
        self.assertEqual(pricing.rates()["diesel"], 185.0)
        self.assertEqual(pricing.rates()["mobile"], 165.0)  # not sent, unchanged
        with self.Session() as db:
            history = db.query(store.BusinessSettingChange).filter_by(key="labor_rates").all()
            actions = db.query(agent_keys.AgentAction).filter_by(agent_key_id=key_id).all()
        self.assertEqual(len(history), 1)
        self.assertTrue(history[0].changed_by.startswith("assistant:iak_"))
        self.assertEqual([a.action for a in actions], ["settings.prices"])
        self.assertIn("$150.00 -> $160.00", actions[0].summary)

    def test_same_value_changes_nothing(self):
        _, headers = self.issue(scopes=READER + ["settings:prices"])
        r = self.client.post(PRICES, headers=headers, json={"labor_rates": {"shop": 150}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["changed"])

    def test_bad_values_save_nothing_at_all(self):
        _, headers = self.issue(scopes=READER + ["settings:prices"])
        r = self.client.post(PRICES, headers=headers, json={
            "labor_rates": {"shop": 170}, "booking_prices": [{"service": "no-such-thing", "price": 10}]})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(pricing.rates()["shop"], 150.0)
        for bad in ({"labor_rates": {"shop": 5000}}, {"labor_rates": {"tow": 95}},
                    {"shop_supplies_percent": 80}, {"shop_supplies_cap": 20, "shop_supplies_no_cap": True},
                    {"booking_prices": [{"service": "brake-pads-rotors", "price": 400}]},
                    {"booking_prices": [{"service": "oil-change", "tiers": {"sedan": 80}}]}):
            r = self.client.post(PRICES, headers=headers, json=bad)
            self.assertEqual(r.status_code, 422, (bad, r.text))

    def test_shop_supplies_no_cap(self):
        _, headers = self.issue(scopes=READER + ["settings:prices"])
        r = self.client.post(PRICES, headers=headers, json={"shop_supplies_on": True, "shop_supplies_percent": 8,
                                                            "shop_supplies_no_cap": True})
        self.assertEqual(r.status_code, 200, r.text)
        rule = shop_supplies.rules()
        self.assertTrue(rule["on"])
        self.assertIsNone(rule["cap"])
        self.assertEqual(shop_supplies.auto_name(rule["rate"], rule["cap"]), "Shop supplies (8% of labor)")
        self.assertTrue(shop_supplies.AUTO_RE.match("Shop supplies (8% of labor)"))

        class Line:
            item_type, approval = "labor", None
            quantity, unit_price = 10, 150
        self.assertEqual(shop_supplies.amount([Line()], rule["rate"], rule["cap"]), 120.0)
        self.assertEqual(shop_supplies.amount([Line()], rule["rate"], 35), 35.0)
        # A cap can be put back.
        r = self.client.post(PRICES, headers=headers, json={"shop_supplies_cap": 50})
        self.assertEqual(shop_supplies.rules()["cap"], 50.0)

    def test_oil_change_special_shows_on_site_once_priced_and_leaves_when_removed(self):
        _, headers = self.issue(scopes=READER + ["settings:prices"])
        self.assertNotIn("oil-change", {s.slug for s in approved_bookable_services()})
        r = self.client.post(PRICES, headers=headers, json={"booking_prices": [{"service": "oil-change", "price": 79.99}]})
        self.assertEqual(r.status_code, 200, r.text)
        oil = {s.slug: s for s in approved_bookable_services()}["oil-change"]
        self.assertEqual(oil.price, 79.99)
        self.assertEqual(oil.minutes, 30)
        r = self.client.post(PRICES, headers=headers, json={"booking_prices": [{"service": "oil-change", "remove_price": True}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("oil-change", {s.slug for s in approved_bookable_services()})

    def test_brake_tiers_change_one_type_and_keep_the_rest(self):
        with self.Session() as db:
            store.save(db, "booking_services", {"brake-pads-rotors": {
                "minutes": 120, "price_type": "starting", "mobile": True,
                "tiers": {"sedan": 419, "suv": 449, "pickup": 499}}, "diagnostic": {"minutes": 60, "price": 75}}, "owner")
            db.commit()
        store.clear_cache()
        _, headers = self.issue(scopes=READER + ["settings:prices"])
        r = self.client.post(PRICES, headers=headers, json={"booking_prices": [
            {"service": "brake-pads-rotors", "tiers": {"suv": 459}}]})
        self.assertEqual(r.status_code, 200, r.text)
        saved = json.loads(store.raw("booking_services"))
        self.assertEqual(saved["brake-pads-rotors"]["tiers"], {"sedan": 419, "suv": 459.0, "pickup": 499})
        self.assertTrue(saved["brake-pads-rotors"]["mobile"])
        self.assertEqual(saved["diagnostic"], {"minutes": 60, "price": 75})

    def test_connector_tools_follow_the_permission(self):
        with self.Session() as db:
            reader, _ = agent_keys.issue(db, 1, "Claude", READER, 90)
            names = {t["name"] for t in agent_connector._tool_list(reader)}
            refused = agent_connector._call_tool(db, reader, {"name": "update_shop_prices",
                                                              "arguments": {"labor_rates": {"shop": 170}}})
        self.assertIn("get_shop_prices", names)
        self.assertNotIn("update_shop_prices", names)
        self.assertTrue(refused["isError"])
        self.assertEqual(agent_connector.TOOLS["update_shop_prices"][0], "settings:prices")
        with self.Session() as db:
            writer, _ = agent_keys.issue(db, 1, "Claude 2", READER + ["settings:prices"], 90)
            done = agent_connector._call_tool(db, writer, {"name": "update_shop_prices", "arguments": {
                "labor_rates": {"mobile": 170}, "booking_prices": [{"service": "diagnostic", "price": 150}]}})
        self.assertFalse(done["isError"], done)
        self.assertEqual(pricing.rates()["mobile"], 170.0)

    def test_prices_permission_is_never_pre_ticked(self):
        self.assertIn("settings:prices", agent_keys.OFF_BY_DEFAULT)
        self.assertNotIn("settings:prices", agent_keys.default_checked())


class OwnerChangesKeyPermissions(_Setup):
    def test_owner_ticks_a_box_on_an_existing_key(self):
        key_id, headers = self.issue(scopes=READER)
        owner = self.sign_in("owner")
        r = owner.post(f"/settings/users/assistant-keys/{key_id}/scopes",
                       data={"scopes": READER + ["settings:prices"]})
        self.assertEqual(r.status_code, 303, r.text)
        r = self.client.post(PRICES, headers=headers, json={"labor_rates": {"shop": 155}})
        self.assertEqual(r.status_code, 200, r.text)

    def test_boxes_show_without_an_extra_tap_and_saving_says_so(self):
        key_id, _ = self.issue(scopes=READER)
        owner = self.sign_in("owner")
        page = owner.get("/developer/access").text
        self.assertNotIn("<details", page.split("Assistant Access", 1)[1].split("New Key", 1)[0])
        self.assertIn(f'action="/settings/users/assistant-keys/{key_id}/scopes"', page)
        self.assertIn("Save changes", page)
        # The boxes are the app's toggle switches; a fixed width squashed them and the knob covered the words.
        self.assertNotRegex(page, r'name="scopes"[^>]*style="[^"]*width')
        r = owner.post(f"/settings/users/assistant-keys/{key_id}/scopes",
                       data={"scopes": READER + ["settings:prices"]}, follow_redirects=False)
        self.assertEqual(r.headers["location"], f"/developer/access?agent_saved={key_id}#key-{key_id}")
        page = owner.get(f"/developer/access?agent_saved={key_id}").text
        self.assertIn("Saved.", page)
        self.assertNotIn("Saved.", owner.get("/developer/access").text)

    def test_revoking_says_so(self):
        key_id, _ = self.issue(scopes=READER)
        owner = self.sign_in("owner")
        r = owner.post(f"/settings/users/assistant-keys/{key_id}/revoke", follow_redirects=False)
        self.assertEqual(r.headers["location"], "/developer/access?agent_revoked=1#assistant-keys")
        self.assertIn("Key revoked.", owner.get("/developer/access?agent_revoked=1").text)

    def test_only_the_owner_can_and_not_with_every_box_unticked(self):
        key_id, _ = self.issue(scopes=READER)
        office = self.sign_in("office")
        r = office.post(f"/settings/users/assistant-keys/{key_id}/scopes", data={"scopes": ["settings:prices"]})
        self.assertEqual(r.status_code, 403)
        owner = self.sign_in("owner")
        r = owner.post(f"/settings/users/assistant-keys/{key_id}/scopes", data={})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Leave at least one box ticked", r.text)
        with self.Session() as db:
            self.assertEqual(db.get(agent_keys.AgentKey, key_id).scope_list, READER)

    def test_a_revoked_key_stays_revoked(self):
        key_id, _ = self.issue(scopes=READER)
        with self.Session() as db:
            agent_keys.revoke(db, key_id, 1)
        owner = self.sign_in("owner")
        r = owner.post(f"/settings/users/assistant-keys/{key_id}/scopes", data={"scopes": READER})
        self.assertIn("revoked or expired", r.text)


class SettingsPageBlankCap(unittest.TestCase):
    def test_blank_cap_means_no_cap_on_the_settings_form(self):
        from app.routes import business_settings_page as page
        from test_business_settings import form
        data = form(shop_supplies_shown="1", shop_supplies_on="on", shop_supplies_percent="8", shop_supplies_cap="")
        parsed = page.parse(data)
        self.assertIsNone(parsed["shop_supplies_rules"]["cap"])


if __name__ == "__main__":
    unittest.main()
