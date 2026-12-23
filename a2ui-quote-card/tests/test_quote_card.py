import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from quote_card import (build_surface, quote, validate_surface)  # noqa: E402


class TestQuote(unittest.TestCase):
    def test_vip_fixed_100_stars(self):
        q = quote("vip")
        self.assertEqual(q["estimate"], 100)
        self.assertEqual(q["currency"], "Stars")
        self.assertFalse(q["is_final_price"])

    def test_vip_rejects_extras(self):
        with self.assertRaises(ValueError):
            quote("vip", extras=["payments"])

    def test_bot_base_price(self):
        self.assertEqual(quote("bot", months=0)["estimate"], 99)

    def test_bot_extras_and_maintenance(self):
        q = quote("bot", months=3, extras=["payments", "multilingual"])
        self.assertEqual(q["estimate"], 99 + 80 + 40 + 79)

    def test_bot_complexity_adds(self):
        self.assertEqual(
            quote("bot", months=0, complexity=3)["estimate"], 99 + 60)

    def test_channel_monthly_no_discount(self):
        self.assertEqual(quote("channel", months=1)["estimate"], 299)

    def test_channel_six_month_discount(self):
        self.assertEqual(quote("channel", months=6)["estimate"],
                         299 * 6 - round(299 * 6 * 0.15))

    def test_miniapp_and_full_base(self):
        self.assertEqual(quote("miniapp", months=0)["estimate"], 499)
        self.assertEqual(quote("full", months=0)["estimate"], 899)

    def test_budget_flag(self):
        self.assertTrue(quote("bot", months=0, budget_usdt=150)
                        ["within_budget"])
        self.assertFalse(quote("bot", months=0, budget_usdt=50)
                         ["within_budget"])

    def test_unknown_service_and_extra(self):
        with self.assertRaises(ValueError):
            quote("nope")
        with self.assertRaises(ValueError):
            quote("bot", extras=["nope"])

    def test_duplicate_extras_counted_once(self):
        self.assertEqual(
            quote("bot", months=0,
                  extras=["admin", "admin"])["estimate"], 99 + 50)

    def test_lines_sum_to_estimate(self):
        for svc, kw in [("vip", {}), ("bot", {"months": 3,
                                               "extras": ["payments"]}),
                        ("channel", {"months": 3}),
                        ("miniapp", {"months": 6, "complexity": 4}),
                        ("full", {"months": 1, "extras": ["admin"]})]:
            q = quote(svc, **kw)
            self.assertEqual(sum(l["amount"] for l in q["lines"]),
                             q["estimate"], svc)


class TestSurface(unittest.TestCase):
    def setUp(self):
        self.surface = build_surface(
            quote("bot", months=3, extras=["payments"]))

    def test_built_surface_validates_clean(self):
        self.assertEqual(validate_surface(self.surface), [])

    def test_protocol_version_and_action(self):
        self.assertEqual(self.surface["protocolVersion"], "1.0")
        self.assertEqual(self.surface["actions"][0]["type"],
                         "callAgentFunction")
        self.assertEqual(self.surface["actions"][0]["name"],
                         "recalculateQuote")
        self.assertFalse(self.surface["dataModel"]["isFinalPrice"])

    def test_non_whitelisted_component_rejected(self):
        s = copy.deepcopy(self.surface)
        s["components"].append({"id": "x", "type": "WebView", "props": {}})
        self.assertTrue(validate_surface(s))

    def test_executable_code_rejected(self):
        s = copy.deepcopy(self.surface)
        s["components"][1]["props"]["onclick"] = "eval(1)"
        self.assertTrue(validate_surface(s))
        s2 = copy.deepcopy(self.surface)
        s2["components"][1]["props"]["label"] = "javascript:alert(1)"
        self.assertTrue(validate_surface(s2))

    def test_wrong_protocol_version_rejected(self):
        s = copy.deepcopy(self.surface)
        s["protocolVersion"] = "0.9"
        self.assertTrue(validate_surface(s))

    def test_final_price_claim_rejected(self):
        s = copy.deepcopy(self.surface)
        s["dataModel"]["isFinalPrice"] = True
        self.assertTrue(validate_surface(s))

    def test_unknown_action_rejected(self):
        s = copy.deepcopy(self.surface)
        s["actions"][0]["name"] = "chargeCard"
        self.assertTrue(validate_surface(s))

    def test_duplicate_component_id_rejected(self):
        s = copy.deepcopy(self.surface)
        s["components"].append(dict(s["components"][0]))
        self.assertTrue(validate_surface(s))


if __name__ == "__main__":
    unittest.main()
