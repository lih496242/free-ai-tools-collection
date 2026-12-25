import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from audit_log_guard import DEMO_KEY, DEMO_ROWS, anchor_of, build_log, rechain, verify


def rows(n, actor="alice"):
    return [{"ts": "2026-12-25T09:%02d:00" % i, "actor": actor,
             "action": "act.%d" % i, "amount_cents": 1000 + i} for i in range(n)]


class CleanLogs(unittest.TestCase):
    def test_eight_clean_logs_zero_false_positives(self):
        cases = [rows(1), rows(2), rows(8), rows(50), rows(3, "bob"),
                 DEMO_ROWS, rows(100), rows(5, "system")]
        for r in cases:
            entries = build_log(r, key=DEMO_KEY)
            self.assertEqual(verify(entries, key=DEMO_KEY, anchor=anchor_of(entries)), [])

    def test_empty_log_with_empty_anchor_clean(self):
        self.assertEqual(verify([], key=DEMO_KEY, anchor=anchor_of([])), [])


class TwelveTamperings(unittest.TestCase):
    def setUp(self):
        self.entries = build_log(DEMO_ROWS, key=DEMO_KEY)
        self.anchor = anchor_of(self.entries)

    def check(self, tampered):
        issues = verify(tampered, key=DEMO_KEY, anchor=self.anchor)
        self.assertTrue(issues, "tampering not detected")
        return issues

    def test_01_edit_amount(self):
        t = copy.deepcopy(self.entries); t[3]["amount_cents"] = 12900
        self.assertEqual(self.check(t)[0]["seq"], 4)

    def test_02_edit_actor(self):
        t = copy.deepcopy(self.entries); t[3]["actor"] = "mallory"
        self.check(t)

    def test_03_delete_middle(self):
        self.check([e for e in copy.deepcopy(self.entries) if e["seq"] != 5])

    def test_04_insert_forged_entry(self):
        t = copy.deepcopy(self.entries)
        fake = dict(t[4]); fake["seq"] = 9; fake["action"] = "refund.payout"
        t.append(fake)
        self.check(t)

    def test_05_swap_order(self):
        t = copy.deepcopy(self.entries); t[2], t[3] = t[3], t[2]
        self.check(t)

    def test_06_truncate_tail(self):
        issues = self.check(copy.deepcopy(self.entries)[:6])
        self.assertIn("truncated", [i["code"] for i in issues])

    def test_07_duplicate_entry(self):
        t = copy.deepcopy(self.entries); t.insert(5, dict(t[4]))
        self.check(t)

    def test_08_edit_timestamp(self):
        t = copy.deepcopy(self.entries); t[0]["ts"] = "2026-12-24T09:00:00"
        self.check(t)

    def test_09_recompute_plain_chain_without_key(self):
        t = copy.deepcopy(self.entries); t[3]["amount_cents"] = 12900
        self.check(rechain(t))

    def test_10_forge_with_wrong_key(self):
        forged = build_log(DEMO_ROWS, key="attacker-key")
        self.check(forged)

    def test_11_renumber_seq_after_delete(self):
        t = [e for e in copy.deepcopy(self.entries) if e["seq"] != 5]
        for i, e in enumerate(t, start=1):
            e["seq"] = i
        self.check(t)

    def test_12_edit_prev_pointer(self):
        t = copy.deepcopy(self.entries); t[4]["prev"] = "f" * 64
        self.check(t)


class LayerNecessity(unittest.TestCase):
    """Each layer closes a hole the previous one leaves - proven, not claimed."""

    def test_plain_chain_recompute_attack_passes_without_hmac(self):
        entries = build_log(DEMO_ROWS, key=None)
        t = copy.deepcopy(entries); t[3]["amount_cents"] = 12900
        self.assertEqual(verify(rechain(t), key=None), [])  # hole is real

    def test_truncation_invisible_without_anchor(self):
        entries = build_log(DEMO_ROWS, key=DEMO_KEY)
        self.assertEqual(verify(entries[:6], key=DEMO_KEY), [])  # hole is real
        self.assertTrue(verify(entries[:6], key=DEMO_KEY, anchor=anchor_of(entries)))

    def test_wrong_key_rejects_clean_log(self):
        entries = build_log(DEMO_ROWS, key=DEMO_KEY)
        self.assertTrue(verify(entries, key="other-key", anchor=anchor_of(entries)))

    def test_unicode_actor_roundtrip(self):
        r = rows(3, actor="王小明")
        entries = build_log(r, key=DEMO_KEY)
        self.assertEqual(verify(entries, key=DEMO_KEY, anchor=anchor_of(entries)), [])


if __name__ == "__main__":
    unittest.main()
