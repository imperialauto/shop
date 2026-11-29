"""Booking extras: a free service reads Free and the "how did you find us" answers. No database."""
import json
import unittest
from unittest.mock import patch

from app import business_settings, public_site


class BookingExtras(unittest.TestCase):
    def test_a_zero_price_reads_free(self):
        free = public_site.BookableService("battery-charging", "Battery", "", 30, price=0)
        self.assertEqual(free.price_label, "Free")
        mobile = public_site.BookableService("battery-charging", "Battery", "", 30, price=0, mobile=True, mobile_price=37.5)
        self.assertEqual(mobile.price_label, "Free at the shop, $37.50 at your location")
        self.assertEqual(public_site.BookableService("x", "X", "", 30, price=75).price_label, "$75")
        self.assertEqual(public_site.BookableService("x", "X", "", 30, price=0, price_type="starting").price_label, "From $0")

    def test_found_us_keeps_only_listed_answers_and_a_clean_link_tag(self):
        self.assertEqual(public_site.found_us("Google Maps"), "Google Maps")
        self.assertEqual(public_site.found_us("<script>"), "")
        self.assertEqual(public_site.found_us("", "Meta_Ads<x>"), "link tag meta_adsx")
        self.assertEqual(public_site.found_us("TikTok", "tiktok"), "TikTok; link tag tiktok")
        self.assertEqual(public_site.found_us(None, None), "")

    def test_referrer_is_one_short_clean_line(self):
        self.assertEqual(public_site.referred_by("  Maria\n Lopez "), "Maria Lopez")
        self.assertEqual(public_site.referred_by("<b>602-555-0101</b>"), "b 602-555-0101 /b")
        self.assertEqual(len(public_site.referred_by("x" * 200)), 80)
        self.assertEqual(public_site.referred_by(None), "")

    def test_no_deposit_unless_the_owner_sets_one(self):
        with patch.object(business_settings, "raw", return_value=None):
            self.assertEqual(public_site.mobile_rules().deposit_percent, 0)
        self.assertIsNone(public_site.deposit_due(150, 0))
        self.assertIsNone(public_site.deposit_due(None, 50))
        self.assertEqual(public_site.deposit_due(150, 50), 75.0)
        self.assertEqual(public_site.deposit_due(37.5, 50), 18.75)

    def test_deposit_percent_must_be_0_to_100(self):
        for raw, expected in (({"deposit_percent": 50}, 50), ({"deposit_percent": 150}, 0), ({"deposit_percent": -1}, 0)):
            with patch.object(business_settings, "raw", side_effect=lambda key, r=raw: json.dumps(r) if key == "mobile_booking_rules" else None):
                self.assertEqual(public_site.mobile_rules().deposit_percent, expected, raw)

    def test_battery_mobile_price_only_while_the_shop_visit_is_free(self):
        service = public_site.BookableService("battery-charging", "Battery", "", 30)
        free = public_site._with_catalog(service, {"price": 0, "minutes": 30, "mobile": True})
        self.assertEqual(free.mobile_price, 37.5)
        paid = public_site._with_catalog(service, {"price": 40, "minutes": 30, "mobile": True})
        self.assertIsNone(paid.mobile_price)
        shop_only = public_site._with_catalog(service, {"price": 0, "minutes": 30})
        self.assertIsNone(shop_only.mobile_price)


if __name__ == "__main__":
    unittest.main()
