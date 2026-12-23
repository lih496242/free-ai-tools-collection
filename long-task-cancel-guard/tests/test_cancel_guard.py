import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cancel_guard import Store, run_job, audit, acceptance  # noqa: E402


class CancelGuardTest(unittest.TestCase):
    def one(self, cancel_at, guarded=True, **kw):
        s = Store(); s.submit("j", **kw)
        return s, run_job(s, "j", guarded=guarded, cancel_at=cancel_at)

    def test_cancel_while_queued_never_starts(self):
        _, o = self.one("queued")
        self.assertEqual(o.final_state, "cancelled")
        self.assertEqual(o.steps_done, 0)
        self.assertFalse(o.wrote_result); self.assertEqual(o.charged_cents, 0)

    def test_cancel_mid_run_aborts_at_checkpoint(self):
        _, o = self.one(2)
        self.assertEqual(o.steps_done, 2)
        self.assertEqual(o.final_state, "cancelled")
        self.assertEqual(o.charged_cents, 0)

    def test_cancel_at_first_step(self):
        _, o = self.one(0)
        self.assertEqual(o.steps_done, 0); self.assertEqual(o.charged_cents, 0)

    def test_cancel_pre_commit_loses_race_atomically(self):
        _, o = self.one("pre_commit")
        self.assertEqual(o.steps_done, 5)          # work was done...
        self.assertFalse(o.wrote_result)           # ...but nothing committed
        self.assertEqual(o.charged_cents, 0)
        self.assertTrue(any("commit_lost_race" in e for e in o.events))

    def test_naive_charges_after_every_cancel(self):
        for at in ("queued", 0, 2, 4, "pre_commit"):
            _, o = self.one(at, guarded=False)
            self.assertEqual(o.charged_cents, 4900, at)
            self.assertTrue(o.wrote_result, at)

    def test_normal_completion_charges_once(self):
        s, o = self.one(None)
        self.assertEqual(o.final_state, "completed")
        self.assertEqual(s.totals(), (1, 4900))

    def test_cancel_after_complete_is_honest(self):
        s, _ = self.one(None)
        self.assertEqual(s.cancel("j"), "already_completed")
        self.assertEqual(s.totals(), (1, 4900))  # no fake rollback

    def test_double_cancel(self):
        s = Store(); s.submit("j")
        self.assertEqual(s.cancel("j"), "accepted")
        self.assertEqual(s.cancel("j"), "already_cancelling")

    def test_cancel_unknown_job(self):
        self.assertEqual(Store().cancel("nope"), "unknown_job")

    def test_cancel_one_job_spares_others(self):
        s = Store(); s.submit("a"); s.submit("b")
        run_job(s, "a", cancel_at="queued")
        o = run_job(s, "b")
        self.assertEqual(o.final_state, "completed")
        self.assertEqual(s.totals(), (1, 4900))

    def test_retry_after_cancel_as_new_job(self):
        s, _ = self.one(1)
        s.submit("j2"); o = run_job(s, "j2")
        self.assertEqual(o.final_state, "completed")
        self.assertEqual(s.totals(), (1, 4900))

    def test_long_job_cancelled_late(self):
        _, o = self.one(19, steps_total=20)
        self.assertEqual(o.steps_done, 19); self.assertEqual(o.charged_cents, 0)

    def test_cancel_storm_all_queued(self):
        s = Store()
        for i in range(10):
            s.submit(f"j{i}"); s.cancel(f"j{i}")
        for i in range(10):
            run_job(s, f"j{i}")
        self.assertEqual(s.totals(), (0, 0))

    def test_audit_flags_post_cancel_charge(self):
        rows = [
            {"job_id": "a", "cancel_at": "step2", "wrote_result": True,
             "charged_cents": 4900},
            {"job_id": "b", "cancel_at": "queued", "wrote_result": False,
             "charged_cents": 0},
            {"job_id": "c", "cancel_at": None, "wrote_result": True,
             "charged_cents": 4900},
        ]
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as f:
            json.dump(rows, f); path = f.name
        self.assertEqual(audit(path), 1)

    def test_acceptance_suite(self):
        self.assertEqual(acceptance(), 0)


if __name__ == "__main__":
    unittest.main()
