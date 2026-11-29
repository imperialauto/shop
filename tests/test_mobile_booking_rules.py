"""Online mobile booking rules: defaults, bad settings and shop-only services. No database."""
import json
import unittest
from datetime import time
from unittest.mock import patch

from app import business_settings, public_site


def with_rules(value):
    return patch.object(business_settings, "raw", side_effect=lambda key: value if key == "mobile_booking_rules" else None)


class MobileRules(unittest.TestCase):
    def test_defaults_are_the_owner_approved_rules(self):
        with with_rules(None):
            rules = public_site.mobile_rules()
        self.assertEqual((rules.admin_minutes, rules.daily_limit, rules.last_start, rules.needs_approval), (30, 2, time(15, 0), True))

    def test_settings_can_change_each_rule(self):
        with with_rules(json.dumps({"admin_minutes": 45, "daily_limit": 3, "last_start": "14:30", "needs_approval": False})):
            rules = public_site.mobile_rules()
        self.assertEqual((rules.admin_minutes, rules.daily_limit, rules.last_start, rules.needs_approval), (45, 3, time(14, 30), False))

    def test_bad_settings_fall_back_to_the_defaults(self):
        for raw in ("not json", "[]", json.dumps({"admin_minutes": -5, "daily_limit": "x", "last_start": "late", "needs_approval": "no"})):
            with with_rules(raw):
                rules = public_site.mobile_rules()
            self.assertEqual((rules.admin_minutes, rules.daily_limit, rules.last_start, rules.needs_approval), (30, 2, time(15, 0), True), raw)

    def test_heavy_jobs_stay_at_the_shop_whatever_the_catalog_says(self):
        catalog = {slug: {"price": 75, "mobile": True} for slug in ("diagnostic", "brake-inspection", "ac-check", "battery-charging", "pre-purchase")}
        with patch.object(public_site, "service_catalog", return_value=catalog):
            mobile = {s.slug for s in public_site.approved_bookable_services() if s.mobile}
        self.assertEqual(mobile, {"diagnostic", "brake-inspection", "battery-charging"})


if __name__ == "__main__":
    unittest.main()
