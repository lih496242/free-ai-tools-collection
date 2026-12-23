import os, sys, threading, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from approval_guard import ApprovalGuard, args_hash, run_acceptance, run_demo, T0

ARGS = {"path": "/tmp/report-old.csv"}


def fresh():
    g = ApprovalGuard("test-secret")
    t = g.issue(approver="commander", subject="agent-1", tool="delete_file",
                args=ARGS, now=T0, ttl_seconds=300)
    return g, t


def use(g, t, **kw):
    kw.setdefault("subject", "agent-1")
    kw.setdefault("tool", "delete_file")
    kw.setdefault("args", ARGS)
    kw.setdefault("now", T0 + 10)
    return g.verify_and_consume(t, **kw)


class TicketGuardTest(unittest.TestCase):
    def test_legit_call_allowed_once(self):
        g, t = fresh()
        self.assertEqual(use(g, t), (True, "ok"))

    def test_replay_blocked(self):
        g, t = fresh(); use(g, t)
        self.assertEqual(use(g, t), (False, "replay"))

    def test_args_tamper_blocked_and_ticket_not_burned(self):
        g, t = fresh()
        self.assertEqual(use(g, t, args={"path": "/etc/passwd"}), (False, "args_mismatch"))
        self.assertEqual(use(g, t), (True, "ok"))

    def test_extra_arg_field_blocked(self):
        g, t = fresh()
        self.assertEqual(use(g, t, args={**ARGS, "recursive": True})[1], "args_mismatch")

    def test_arg_type_change_blocked(self):
        g = ApprovalGuard("s")
        t = g.issue(approver="c", subject="a", tool="pay", args={"amount": 100}, now=T0)
        ok, reason = g.verify_and_consume(t, subject="a", tool="pay",
                                          args={"amount": "100"}, now=T0 + 1)
        self.assertEqual((ok, reason), (False, "args_mismatch"))

    def test_bool_and_int_hash_differently(self):
        self.assertNotEqual(args_hash({"x": True}), args_hash({"x": 1}))

    def test_key_reorder_same_hash(self):
        self.assertEqual(args_hash({"a": 1, "b": {"x": 1, "y": 2}}),
                         args_hash({"b": {"y": 2, "x": 1}, "a": 1}))

    def test_cross_tool_blocked(self):
        g, t = fresh()
        self.assertEqual(use(g, t, tool="send_email"), (False, "tool_mismatch"))

    def test_cross_subject_blocked(self):
        g, t = fresh()
        self.assertEqual(use(g, t, subject="agent-2"), (False, "subject_mismatch"))

    def test_expired_blocked_at_boundary(self):
        g, t = fresh()
        self.assertEqual(use(g, t, now=T0 + 300), (False, "expired"))

    def test_just_before_expiry_allowed(self):
        g, t = fresh()
        self.assertEqual(use(g, t, now=T0 + 299), (True, "ok"))

    def test_not_yet_valid_blocked(self):
        g = ApprovalGuard("s")
        t = g.issue(approver="c", subject="a", tool="ping", args={}, now=T0 + 3600)
        ok, reason = g.verify_and_consume(t, subject="a", tool="ping", args={}, now=T0)
        self.assertEqual((ok, reason), (False, "not_yet_valid"))

    def test_forged_signature_blocked(self):
        g, t = fresh()
        forged = t[:-2] + ("AA" if not t.endswith("AA") else "BB")
        self.assertEqual(use(g, forged), (False, "bad_signature"))

    def test_malformed_ticket_blocked(self):
        g, _t = fresh()
        self.assertEqual(use(g, "not-a-ticket"), (False, "malformed_ticket"))
        self.assertEqual(use(g, ""), (False, "malformed_ticket"))

    def test_unknown_ticket_from_other_registry_blocked(self):
        g, _t = fresh()
        other = ApprovalGuard("test-secret")
        foreign = other.issue(approver="commander", subject="agent-1",
                              tool="delete_file", args=ARGS, now=T0)
        self.assertEqual(use(g, foreign), (False, "unknown_ticket"))

    def test_revoked_ticket_blocked(self):
        g, t = fresh()
        self.assertTrue(g.revoke(t))
        self.assertEqual(use(g, t), (False, "revoked"))

    def test_concurrent_replay_only_one_wins(self):
        g, t = fresh()
        results = []
        threads = [threading.Thread(target=lambda: results.append(use(g, t)[0]))
                   for _ in range(16)]
        for th in threads: th.start()
        for th in threads: th.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 15)

    def test_demo_numbers(self):
        r = run_demo()
        self.assertEqual(r["naive_effects"], 5)
        self.assertEqual(r["guarded_effects"], 1)
        self.assertEqual((r["attacks_blocked"], r["attacks_total"]), (4, 4))

    def test_acceptance_suite(self):
        r = run_acceptance()
        self.assertEqual((r["bad_blocked"], r["bad_total"]), (12, 12))
        self.assertEqual((r["clean_allowed"], r["clean_total"]), (8, 8))


if __name__ == "__main__":
    unittest.main()
