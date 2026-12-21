import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from checkpoint_guard import Crash, Ledger, Runner, idempotency_key, simulate


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ckpt-test-")
        self.path = os.path.join(self.tmp, "ledger.jsonl")
        self.items = [f"item-{i:03d}" for i in range(1, 201)]


class TestAcceptance(Base):
    def test_200_items_killed_3_times_zero_duplicates(self):
        r = simulate(n=200, kill_at=(57, 130, 199))
        g = r["guarded"]
        self.assertEqual(g["done"], 200)
        self.assertEqual(g["paid_effects"], 200)
        self.assertEqual(g["duplicates"], 0)
        self.assertEqual(g["restarts"], 3)

    def test_naive_restart_pays_duplicates(self):
        r = simulate(n=200, kill_at=(57, 130, 199))
        self.assertEqual(r["naive"]["paid_effects"], 57 + 130 + 199 + 200)
        self.assertEqual(r["naive"]["duplicates"], 386)

    def test_torn_ledger_tail_recovered(self):
        r = simulate(n=200, kill_at=(57, 130, 199), torn=True)
        self.assertGreater(r["guarded"]["truncated_bytes_recovered"], 0)
        self.assertEqual(r["guarded"]["done"], 200)


class TestLedger(Base):
    def test_crc_corruption_truncates_from_bad_line(self):
        led = Ledger(self.path)
        led.append({"job": "j", "item": "a", "type": "done", "attempt": 1})
        with open(self.path, "ab") as f:
            f.write(b'{"crc":"00000000","data":{"job":"j","item":"b","type":"done"}}\n')
            f.write(b'{"crc":"x","data":{}}\n')
        led2 = Ledger(self.path)
        self.assertEqual(len(led2.records), 1)
        self.assertGreater(led2.truncated_bytes, 0)
        # ledger still appendable after recovery
        led2.append({"job": "j", "item": "c", "type": "done", "attempt": 1})
        self.assertEqual(len(Ledger(self.path).records), 2)

    def test_half_written_line_ignored(self):
        led = Ledger(self.path)
        led.append({"job": "j", "item": "a", "type": "claim", "attempt": 1})
        with open(self.path, "ab") as f:
            f.write(b'{"crc":"ab')
        self.assertEqual(len(Ledger(self.path).records), 1)

    def test_empty_and_missing_ledger(self):
        self.assertEqual(Ledger(self.path).records, [])
        open(self.path, "w").close()
        self.assertEqual(Ledger(self.path).records, [])


class TestRunner(Base):
    def test_done_items_skipped_on_rerun(self):
        calls = []
        Runner(self.path, "j").run(self.items[:10],
                                    lambda i, k: calls.append(i) or "ok")
        stats = Runner(self.path, "j").run(
            self.items[:10], lambda i, k: calls.append(i) or "ok")
        self.assertEqual(len(calls), 10)
        self.assertEqual(stats["skipped_done"], 10)
        self.assertEqual(stats["executed"], 0)

    def test_claim_written_before_handler_runs(self):
        seen = {}

        def handler(item, key):
            recs = Ledger(self.path).records
            seen[item] = any(r["item"] == item and r["type"] == "claim"
                             for r in recs)
            return "ok"

        Runner(self.path, "j").run(["a", "b"], handler)
        self.assertEqual(seen, {"a": True, "b": True})

    def test_same_idempotency_key_after_crash(self):
        keys = []

        def handler(item, key):
            keys.append((item, key))
            if item == "b" and len([k for i, k in keys if i == "b"]) == 1:
                raise Crash("killed after effect")
            return "ok"

        with self.assertRaises(Crash):
            Runner(self.path, "j").run(["a", "b", "c"], handler)
        Runner(self.path, "j").run(["a", "b", "c"], handler)
        b_keys = [k for i, k in keys if i == "b"]
        self.assertEqual(len(b_keys), 2)
        self.assertEqual(b_keys[0], b_keys[1])  # downstream can dedupe
        self.assertEqual([i for i, k in keys].count("a"), 1)  # done: not rerun

    def test_key_stable_and_job_scoped(self):
        self.assertEqual(idempotency_key("j", "a"), idempotency_key("j", "a"))
        self.assertNotEqual(idempotency_key("j", "a"), idempotency_key("j2", "a"))
        self.assertNotEqual(idempotency_key("j", "a"), idempotency_key("j", "b"))

    def test_item_failure_does_not_block_batch(self):
        def handler(item, key):
            if item == "b":
                raise ValueError("boom")
            return "ok"

        stats = Runner(self.path, "j", max_attempts=2).run(["a", "b", "c"], handler)
        self.assertEqual(stats["executed"], 2)
        self.assertEqual(stats["failed"], 1)

    def test_failed_item_retried_then_parked(self):
        calls = {"n": 0}

        def handler(item, key):
            calls["n"] += 1
            raise ValueError("always")

        for _ in range(5):
            Runner(self.path, "j", max_attempts=3).run(["x"], handler)
        self.assertEqual(calls["n"], 3)  # parked after max_attempts, not forever
        summary = Runner(self.path, "j").summary(["x"])
        self.assertEqual(summary["failed"], ["x"])

    def test_flaky_item_eventually_done(self):
        state = {"n": 0}

        def handler(item, key):
            state["n"] += 1
            if state["n"] < 3:
                raise ValueError("flaky")
            return "ok"

        for _ in range(3):
            Runner(self.path, "j", max_attempts=3).run(["x"], handler)
        self.assertEqual(Runner(self.path, "j").summary(["x"])["done"], 1)

    def test_jobs_isolated_in_same_ledger(self):
        Runner(self.path, "job1").run(["a"], lambda i, k: "ok")
        stats = Runner(self.path, "job2").run(["a"], lambda i, k: "ok")
        self.assertEqual(stats["executed"], 1)  # job2's "a" is not job1's

    def test_result_recorded(self):
        Runner(self.path, "j").run(["a"], lambda i, k: {"url": "x.png"})
        recs = [r for r in Ledger(self.path).records if r["type"] == "done"]
        self.assertEqual(recs[0]["result"], {"url": "x.png"})

    def test_crash_at_first_item(self):
        def handler(item, key):
            raise Crash("immediate")

        with self.assertRaises(Crash):
            Runner(self.path, "j").run(self.items[:5], handler)
        stats = Runner(self.path, "j").run(self.items[:5], lambda i, k: "ok")
        self.assertEqual(stats["executed"], 5)
        self.assertEqual(stats["resumed_claimed"], 1)

    def test_ledger_is_valid_jsonl(self):
        Runner(self.path, "j").run(["a", "b"], lambda i, k: "ok")
        for line in open(self.path, encoding="utf-8"):
            rec = json.loads(line)
            self.assertIn("crc", rec)
            self.assertIn("data", rec)


if __name__ == "__main__":
    unittest.main()
