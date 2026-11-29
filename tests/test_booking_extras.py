"""Booking extras: a free service reads Free and the "how did you find us" answers. No database."""
import unittest

from app import public_site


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
