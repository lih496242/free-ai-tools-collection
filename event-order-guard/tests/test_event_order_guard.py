import itertools
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from event_order_guard import (  # noqa: E402
    GuardedOrder, audit, guarded_run, main, naive_run, permutation_sweep,
    regressions_of,
)


def run(types):
    return guarded_run([(f"e{i}", t) for i, t in enumerate(types)])


class TestPermutations(unittest.TestCase):
    def test_all_24_permutations_end_refunded_no_regression(self):
        rows = permutation_sweep()
        self.assertEqual(len(rows), 24)
        for r in rows:
            self.assertEqual(r["guarded_final"], "refunded", r["perm"])
            self.assertEqual(r["guarded_regressions"], 0, r["perm"])
            self.assertEqual(r["guarded_pending"], 0, r["perm"])

    def test_naive_really_is_bad(self):
        rows = permutation_sweep()
        self.assertEqual(
            sum(1 for r in rows if r["naive_regressions"] > 0), 23)
        self.assertEqual(
            sum(1 for r in rows if r["naive_final"] != "refunded"), 18)
        self.assertEqual(sum(r["naive_regressions"] for r in rows), 36)

    def test_delivered_path_all_permutations(self):
        for perm in itertools.permutations(
                ["created", "paid", "shipped", "delivered"]):
            g = run(perm)
            self.assertEqual(g.status, "delivered", perm)
            self.assertEqual(regressions_of(g.history), 0, perm)
            self.assertEqual(g.pending, [], perm)


class TestGuardBehaviour(unittest.TestCase):
    def test_normal_order_no_false_positive(self):
        g = run(["created", "paid", "shipped", "delivered"])
        self.assertEqual(g.history,
                         ["created", "paid", "shipped", "delivered"])
        self.assertEqual(g.stale, [])
        self.assertEqual(g.pending, [])
        self.assertEqual(g.applied_from_buffer, 0)

    def test_refund_before_paid_is_buffered_not_applied(self):
        g = GuardedOrder()
        self.assertEqual(g.feed("1", "refunded"), "buffered")
        self.assertIsNone(g.status)
        self.assertEqual(g.feed("2", "created"), "applied")
        self.assertEqual(g.status, "created")  # 还没 paid，退款继续等
        self.assertEqual(g.feed("3", "paid"), "applied")
        self.assertEqual(g.status, "refunded")  # 前置到齐，缓冲回放
        self.assertEqual(g.applied_from_buffer, 1)

    def test_terminal_absorbs_late_events(self):
        g = run(["created", "paid", "refunded", "shipped", "delivered"])
        self.assertEqual(g.status, "refunded")
        self.assertEqual([s[1] for s in g.stale], ["shipped", "delivered"])

    def test_stale_event_after_progress(self):
        g = run(["created", "paid", "shipped", "paid"])
        self.assertEqual(g.status, "shipped")
        self.assertEqual(len(g.stale), 1)

    def test_duplicate_event_id_ignored_once(self):
        g = GuardedOrder()
        self.assertEqual(g.feed("evt-1", "created"), "applied")
        self.assertEqual(g.feed("evt-1", "created"), "duplicate")
        self.assertEqual(g.history, ["created"])
        self.assertEqual(g.duplicates, 1)

    def test_same_id_different_type_is_conflict(self):
        g = GuardedOrder()
        g.feed("evt-1", "created")
        self.assertEqual(g.feed("evt-1", "paid"), "conflict")
        self.assertEqual(g.status, "created")
        self.assertEqual(g.conflicts, [("evt-1", "created", "paid")])

    def test_missing_prerequisite_stays_pending_and_reported(self):
        g = run(["refunded"])  # 上游丢了 created/paid
        self.assertIsNone(g.status)
        self.assertEqual(g.pending, [("e0", "refunded")])

    def test_cancel_only_before_payment(self):
        g = run(["created", "cancelled", "paid"])
        self.assertEqual(g.status, "cancelled")
        g2 = run(["created", "paid", "cancelled"])
        self.assertEqual(g2.status, "paid")
        self.assertEqual([s[1] for s in g2.stale], ["cancelled"])

    def test_cancel_buffered_before_created(self):
        g = run(["cancelled", "created"])
        self.assertEqual(g.status, "cancelled")

    def test_unknown_event_type_rejected(self):
        with self.assertRaises(ValueError):
            GuardedOrder().feed("1", "exploded")

    def test_buffered_event_can_turn_stale(self):
        # shipped 先到进缓冲；退款生效后 shipped 变 stale 被移出留痕
        g = run(["shipped", "created", "paid", "refunded"])
        # paid 到达时 shipped 前置满足先回放，再退款
        self.assertEqual(g.status, "refunded")
        self.assertEqual(g.pending, [])


class TestAuditAndCli(unittest.TestCase):
    def test_audit_report(self):
        r = audit(["refunded", "paid", "created"])
        self.assertEqual(r["naive_final"], "created")
        self.assertEqual(r["naive_regressions"], 2)
        self.assertEqual(r["guarded_final"], "refunded")
        self.assertEqual(r["guarded_regressions"], 0)
        self.assertEqual(r["applied_from_buffer"], 2)
        self.assertEqual(r["pending"], [])

    def test_audit_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            ok = os.path.join(d, "ok.json")
            bad = os.path.join(d, "bad.json")
            with open(ok, "w") as f:
                json.dump([{"id": "1", "type": "created"},
                           {"id": "2", "type": "paid"}], f)
            with open(bad, "w") as f:
                json.dump([{"id": "1", "type": "refunded"}], f)
            self.assertEqual(main(["--audit", ok]), 0)
            self.assertEqual(main(["--audit", bad]), 1)  # pending 报警

    def test_naive_run_counts(self):
        final, _, reg = naive_run(["refunded", "shipped", "paid", "created"])
        self.assertEqual((final, reg), ("created", 3))


if __name__ == "__main__":
    unittest.main()
