import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from queue_guard import D, DEMO, Consumer, Crash, run, audit_deliveries, acceptance


class TestGuard(unittest.TestCase):
    def test_exact_redelivery_applies_once(self):
        g = run([D("a"), D("a")], True)
        self.assertEqual(len(g["effects"]), 1)
        self.assertEqual(g["duplicates"], 1)

    def test_naive_duplicates(self):
        self.assertEqual(len(run([D("a"), D("a")], False)["effects"]), 2)

    def test_crash_after_commit_before_ack(self):
        g = run([D("a", crash="after_commit_before_ack"), D("a")], True)
        self.assertEqual(len(g["effects"]), 1)

    def test_crash_before_commit_rolls_back_then_applies(self):
        g = run([D("a", crash="before_commit"), D("a")], True)
        self.assertEqual(len(g["effects"]), 1)
        self.assertEqual(g["applied"], 1)

    def test_same_id_different_amount_is_conflict_not_duplicate(self):
        g = run([D("a"), D("a", amount=29900)], True)
        self.assertEqual((len(g["effects"]), g["conflicts"]), (1, 1))

    def test_same_id_different_order_is_conflict(self):
        g = run([D("a"), D("a", order="ORD-9")], True)
        self.assertEqual(g["conflicts"], 1)

    def test_metadata_change_still_duplicate(self):
        g = run([D("a", attempt=1), D("a", attempt=2)], True)
        self.assertEqual((len(g["effects"]), g["duplicates"]), (1, 1))

    def test_unique_messages_not_blocked(self):
        g = run([D(f"m{i}", order=f"ORD-{i}") for i in range(10)], True)
        self.assertEqual((len(g["effects"]), g["duplicates"]), (10, 0))

    def test_same_order_installments_not_blocked(self):
        g = run([D("a", amount=10000), D("b", amount=9900)], True)
        self.assertEqual(len(g["effects"]), 2)

    def test_demo_numbers(self):
        naive, guarded = run(DEMO, False), run(DEMO, True)
        self.assertEqual(len(naive["effects"]), 6)
        self.assertEqual(len(guarded["effects"]), 3)
        self.assertEqual(guarded["duplicates"], 2)
        self.assertEqual(guarded["conflicts"], 1)

    def test_audit_locates_duplicate_and_conflict(self):
        r = audit_deliveries([D("a"), D("b", order="ORD-2"), D("a"),
                              D("b", order="ORD-2", amount=1)])
        self.assertEqual(r["duplicates"][0]["again_at"], 2)
        self.assertEqual(r["conflicts"][0]["message_id"], "b")
        self.assertEqual(r["would_duplicate_effects"], 1)

    def test_audit_clean_log(self):
        r = audit_deliveries([D("a"), D("b", order="ORD-2")])
        self.assertEqual((r["duplicates"], r["conflicts"]), ([], []))

    def test_inbox_and_effect_same_transaction(self):
        c = Consumer()
        with self.assertRaises(Crash):
            c.process(D("a"), crash="before_commit")
        self.assertEqual(c.effects(), [])
        self.assertEqual(c.db.execute(
            "SELECT COUNT(*) FROM inbox").fetchone()[0], 0)
        c.close()

    def test_acceptance_12_bad_8_clean(self):
        self.assertEqual(acceptance(), (12, 8))


if __name__ == "__main__":
    unittest.main()
