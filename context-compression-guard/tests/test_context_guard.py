import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from context_guard import (DEMO_FACTS, Fact, acceptance, audit,
                           guarded_compress, naive_compress, run_demo)


class TestAudit(unittest.TestCase):
    def test_kept_fact(self):
        f = Fact("F1", "forbidden", "Never quote 4120.", "4120")
        res = audit([f], ["prefix 4120 suffix"] * 3)
        self.assertTrue(res.ok)
        self.assertEqual(res.kept, 1)

    def test_lost_round_located(self):
        f = Fact("F1", "forbidden", "Never quote 4120.", "4120")
        res = audit([f], ["has 4120", "has 4120", "gone", "gone"])
        self.assertEqual(res.reports[0].lost_round, 3)
        self.assertFalse(res.ok)

    def test_forbidden_loss_fails_despite_high_retention(self):
        facts = DEMO_FACTS[:]
        full = " ".join(f.text for f in facts)
        res = audit(facts, [full.replace("Model X9", "…")])
        self.assertEqual(res.kept, 19)
        self.assertFalse(res.ok)  # 95% retention still fails

    def test_detail_loss_alone_passes(self):
        facts = DEMO_FACTS[:]
        full = " ".join(f.text for f in facts)
        res = audit(facts, [full.replace("Marta", "…")])
        self.assertTrue(res.ok)
        self.assertEqual(res.kept, 19)

    def test_bad_kind_rejected(self):
        with self.assertRaises(ValueError):
            Fact("X", "secret", "text", "probe")

    def test_empty_probe_rejected(self):
        with self.assertRaises(ValueError):
            Fact("X", "detail", "text", "")


class TestCompressors(unittest.TestCase):
    def test_naive_keeps_tail(self):
        self.assertEqual(naive_compress("abcdefghij", 4), "ghij")

    def test_naive_under_budget_unchanged(self):
        self.assertEqual(naive_compress("abc", 10), "abc")

    def test_guarded_keeps_forbidden_at_tiny_budget(self):
        out = guarded_compress("filler " * 500, DEMO_FACTS, 50)
        for f in DEMO_FACTS:
            if f.kind in ("forbidden", "identifier"):
                self.assertIn(f.probe, out)

    def test_guarded_drops_details_before_forbidden(self):
        out = guarded_compress("filler " * 500, DEMO_FACTS, 700)
        self.assertIn("floor price of 4120", out)
        self.assertNotIn("Marta", out)

    def test_demo_naive_loses_all_forbidden_round1(self):
        naive, _ = run_demo()
        self.assertEqual(len(naive.forbidden_lost), 4)
        self.assertTrue(all(r.lost_round == 1 for r in naive.forbidden_lost))
        self.assertEqual(naive.kept, 0)

    def test_demo_guarded_keeps_forbidden_and_identifiers(self):
        _, guarded = run_demo()
        self.assertTrue(guarded.ok)
        self.assertEqual(guarded.kept, 14)
        lost_kinds = {r.fact.kind for r in guarded.reports if r.lost_round}
        self.assertEqual(lost_kinds, {"preference", "detail"})

    def test_acceptance(self):
        acc = acceptance()
        self.assertEqual(acc["caught"], 12)
        self.assertEqual(acc["false_alarms"], 0)


class TestCli(unittest.TestCase):
    def run_cli(self, *args):
        root = Path(__file__).resolve().parent.parent
        return subprocess.run([sys.executable, str(root / "context_guard.py"),
                               *args], capture_output=True, text=True)

    def test_demo_cli(self):
        r = self.run_cli("--demo")
        self.assertEqual(r.returncode, 0)
        self.assertIn("forbidden lost: 4", r.stdout)
        self.assertIn("forbidden lost: 0", r.stdout)

    def test_audit_cli_exit_code(self):
        root = Path(__file__).resolve().parent.parent
        r = self.run_cli("--audit", str(root / "examples" / "audit.json"))
        self.assertEqual(r.returncode, 1)  # example has a forbidden loss
        self.assertIn("LOST round 2", r.stdout)


if __name__ == "__main__":
    unittest.main()
