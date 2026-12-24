import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lock_guard import (FencedStore, LockService, NaiveStore,  # noqa: E402
                        audit_writes, simulate_pause)


class TestLockService(unittest.TestCase):
    def test_token_increases_each_acquisition(self):
        ls = LockService()
        t1 = ls.acquire("r", "A", ttl=5, now=0)
        t2 = ls.acquire("r", "B", ttl=5, now=10)
        self.assertLess(t1, t2)

    def test_live_lock_blocks_other_owner(self):
        ls = LockService()
        ls.acquire("r", "A", ttl=5, now=0)
        self.assertIsNone(ls.acquire("r", "B", ttl=5, now=3))

    def test_expired_lock_can_be_taken(self):
        ls = LockService()
        ls.acquire("r", "A", ttl=5, now=0)
        self.assertIsNotNone(ls.acquire("r", "B", ttl=5, now=6))

    def test_renew_before_expiry_keeps_lock(self):
        ls = LockService()
        t = ls.acquire("r", "A", ttl=5, now=0)
        self.assertTrue(ls.renew("r", "A", t, ttl=5, now=4))
        self.assertIsNone(ls.acquire("r", "B", ttl=5, now=8))

    def test_renew_after_expiry_rejected(self):
        ls = LockService()
        t = ls.acquire("r", "A", ttl=5, now=0)
        self.assertFalse(ls.renew("r", "A", t, ttl=5, now=6))

    def test_release_by_non_owner_rejected(self):
        ls = LockService()
        t = ls.acquire("r", "A", ttl=5, now=0)
        self.assertFalse(ls.release("r", "B", t))
        self.assertTrue(ls.release("r", "A", t))


class TestFencing(unittest.TestCase):
    def test_naive_store_loses_newer_write(self):
        r = simulate_pause(store_cls=NaiveStore)
        self.assertTrue(r["stale_accepted"])
        self.assertEqual(r["final"], 99)

    def test_fenced_store_rejects_stale_write(self):
        r = simulate_pause(store_cls=FencedStore)
        self.assertFalse(r["stale_accepted"])
        self.assertEqual(r["final"], 90)

    def test_same_holder_multiple_writes_ok(self):
        s = FencedStore()
        self.assertTrue(s.write("r", 3, "a"))
        self.assertTrue(s.write("r", 3, "b"))
        self.assertEqual(s.data["r"], "b")

    def test_tokens_are_per_resource(self):
        s = FencedStore()
        s.write("a", 10, 1)
        self.assertTrue(s.write("b", 2, 2))

    def test_twelve_bad_pauses_all_rejected(self):
        # vary TTL / pause length: every stale write must be refused
        for ttl in (1, 3, 5, 10):
            for extra in (1, 5, 60):
                r = simulate_pause(pause=ttl + extra, ttl=ttl,
                                   store_cls=FencedStore)
                self.assertFalse(r["stale_accepted"], (ttl, extra))
                self.assertEqual(r["final"], 90)

    def test_twelve_bad_pauses_naive_all_corrupt(self):
        for ttl in (1, 3, 5, 10):
            for extra in (1, 5, 60):
                r = simulate_pause(pause=ttl + extra, ttl=ttl,
                                   store_cls=NaiveStore)
                self.assertTrue(r["stale_accepted"], (ttl, extra))

    def test_eight_clean_flows_no_false_reject(self):
        # sequential holders, renewals, same-holder writes: all pass
        for rounds in range(1, 9):
            ls, s = LockService(), FencedStore({"r": 0})
            now = 0
            for i in range(rounds):
                tok = ls.acquire("r", f"W{i}", ttl=10, now=now)
                self.assertIsNotNone(tok)
                self.assertTrue(ls.renew("r", f"W{i}", tok, 10, now + 1))
                self.assertTrue(s.write("r", tok, i, writer=f"W{i}"))
                self.assertTrue(s.write("r", tok, i, writer=f"W{i}"))
                ls.release("r", f"W{i}", tok)
                now += 2


class TestAudit(unittest.TestCase):
    def test_audit_flags_accepted_stale_write(self):
        events = [
            {"resource": "inv", "token": 2, "accepted": True, "writer": "B"},
            {"resource": "inv", "token": 1, "accepted": True, "writer": "A"},
        ]
        v = audit_writes(events)
        self.assertEqual(len(v), 1)
        self.assertEqual(v[0]["writer"], "A")

    def test_audit_clean_log_no_violations(self):
        events = [
            {"resource": "inv", "token": 1, "accepted": True},
            {"resource": "inv", "token": 1, "accepted": True},
            {"resource": "inv", "token": 2, "accepted": True},
            {"resource": "inv", "token": 1, "accepted": False},
        ]
        self.assertEqual(audit_writes(events), [])

    def test_audit_per_resource(self):
        events = [
            {"resource": "a", "token": 9, "accepted": True},
            {"resource": "b", "token": 1, "accepted": True},
        ]
        self.assertEqual(audit_writes(events), [])


if __name__ == "__main__":
    unittest.main()
