import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ledger_guard import (demo_rows, first_divergence, parse_amount_cents,
                          parse_time, reconcile, rows_from_dicts)


def row(oid, yuan, hh=10, mm=0, kind="payment"):
    return {"order_id": oid, "cents": parse_amount_cents(yuan), "kind": kind,
            "time": datetime(2026, 12, 21, hh, mm)}


class TestParsing(unittest.TestCase):
    def test_cents_exact_no_float(self):
        self.assertEqual(parse_amount_cents("0.1") + parse_amount_cents("0.2"),
                         parse_amount_cents("0.3"))

    def test_subcent_rejected(self):
        with self.assertRaises(ValueError):
            parse_amount_cents("1.005")

    def test_bad_amount_rejected(self):
        with self.assertRaises(ValueError):
            parse_amount_cents("abc")

    def test_negative_amount_infers_refund(self):
        rows = rows_from_dicts([{"order_id": "X1", "amount": "-30.00",
                                 "time": "2026-12-21T10:00:00"}])
        self.assertEqual(rows[0]["kind"], "refund")
        self.assertEqual(rows[0]["cents"], 3000)

    def test_timezone_converted_to_utc(self):
        self.assertEqual(parse_time("2026-12-21T10:00:00+08:00"),
                         datetime(2026, 12, 21, 2, 0))


class TestClassify(unittest.TestCase):
    def test_clean_match(self):
        rep = reconcile([row("A1", "50.00")], [row("A1", "50.00")])
        self.assertEqual(rep["matched_orders"], 1)
        self.assertEqual(rep["findings"], [])

    def test_missing_both_directions(self):
        rep = reconcile([row("A1", "50.00")], [row("B1", "50.00")])
        self.assertEqual(rep["counts"]["missing_in_b"], 1)
        self.assertEqual(rep["counts"]["missing_in_a"], 1)

    def test_duplicate_detected(self):
        rep = reconcile([row("A1", "66.00")],
                        [row("A1", "66.00"), row("A1", "66.00", mm=1)])
        self.assertEqual(rep["counts"]["duplicate_in_b"], 1)

    def test_legit_split_payment_not_duplicate(self):
        both = [row("A1", "30.00"), row("A1", "30.00", mm=1)]
        rep = reconcile(list(both), list(both))
        self.assertEqual(rep["findings"], [])

    def test_amount_mismatch_one_cent(self):
        rep = reconcile([row("A1", "100.00")], [row("A1", "100.01")])
        self.assertEqual(rep["counts"]["amount_mismatch"], 1)
        self.assertEqual(rep["net_diff_cents"], -1)

    def test_refund_missing_in_b(self):
        a = [row("A1", "120.00"), row("A1", "120.00", mm=30, kind="refund")]
        rep = reconcile(a, [row("A1", "120.00")])
        self.assertEqual(rep["counts"]["refund_mismatch"], 1)

    def test_refund_amount_mismatch(self):
        a = [row("A1", "120.00"), row("A1", "120.00", mm=30, kind="refund")]
        b = [row("A1", "120.00"), row("A1", "100.00", mm=30, kind="refund")]
        rep = reconcile(a, b)
        self.assertEqual(rep["counts"]["refund_mismatch"], 1)
        self.assertEqual(rep["net_diff_cents"], -2000)

    def test_full_refund_both_sides_clean(self):
        both = [row("A1", "120.00"), row("A1", "120.00", mm=30, kind="refund")]
        self.assertEqual(reconcile(list(both), list(both))["findings"], [])


class TestNettingAndBisect(unittest.TestCase):
    def test_netting_masked_amount(self):
        # 总账净差为 0，但一单多 50、一单少 50——钱照样少了
        a = [row("A1", "100.00"), row("A2", "100.00")]
        b = [row("A1", "150.00"), row("A2", "50.00")]
        rep = reconcile(a, b)
        self.assertEqual(rep["net_diff_cents"], 0)
        self.assertEqual(rep["gross_diff_cents"], 10000)
        self.assertEqual(rep["masked_by_netting_cents"], 5000)
        self.assertEqual(rep["diff_orders"], 2)

    def test_bisect_finds_first_despite_cancellation(self):
        diffs = [(datetime(2026, 12, 21, h), f"O{h}", d)
                 for h, d in enumerate([0, 0, 5000, -5000, 0, 300])]
        idx, checks = first_divergence(diffs)
        self.assertEqual(idx, 2)
        self.assertLessEqual(checks, 3)

    def test_bisect_clean(self):
        diffs = [(datetime(2026, 12, 21, h), f"O{h}", 0) for h in range(5)]
        self.assertEqual(first_divergence(diffs), (None, 0))

    def test_bisect_checks_logarithmic(self):
        diffs = [(datetime(2026, 12, 21), f"O{i}", 1 if i == 999 else 0)
                 for i in range(1000)]
        idx, checks = first_divergence(diffs)
        self.assertEqual(idx, 999)
        self.assertLessEqual(checks, 10)


class TestDemoAcceptance(unittest.TestCase):
    """挑刺官验收：缺单/重单/金额差/退款冲正各埋 5 条，正负抵消揪出，
    首个差异时间窗定位到 02:00-03:00。"""

    @classmethod
    def setUpClass(cls):
        cls.rep = reconcile(*demo_rows())

    def test_each_category_five(self):
        c = self.rep["counts"]
        self.assertEqual(c["missing_in_b"], 5)
        self.assertEqual(c["duplicate_in_b"], 5)
        self.assertEqual(c["amount_mismatch"], 5)
        self.assertEqual(c["refund_mismatch"], 5)

    def test_matched_300_no_false_positives(self):
        self.assertEqual(self.rep["matched_orders"], 300)
        self.assertEqual(self.rep["diff_orders"], 20)

    def test_netting_pair_masked(self):
        self.assertGreaterEqual(self.rep["masked_by_netting_cents"], 5000)
        self.assertGreater(self.rep["gross_diff_cents"],
                           abs(self.rep["net_diff_cents"]))

    def test_first_divergence_window(self):
        fd = self.rep["first_divergence"]
        self.assertEqual(fd["order_id"], "DUP-1")
        self.assertTrue(fd["window"][0].endswith("T02:00:00"))
        self.assertTrue(fd["window"][1].endswith("T03:00:00"))
        self.assertLessEqual(fd["bisect_checks"], 9)


if __name__ == "__main__":
    unittest.main()
