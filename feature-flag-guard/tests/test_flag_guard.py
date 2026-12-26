import copy
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from flag_guard import audit_decisions, audit_surfaces, bucket, decide, simulate

CLEAN = {
    "key": "new_checkout", "enabled": True, "rollout_pct": 30,
    "bucket_key": "user_id", "salt": "prod", "version": 7,
    "kill_switch": False, "cache_ttl_s": 60, "invalidate_on_kill": True,
    "bucketing": "stable", "fallback_on_error": False,
}


def surfaces(**overrides):
    """Three identical clean surfaces; overrides: {surface: {field: value}}"""
    out = {n: copy.deepcopy(CLEAN) for n in ("web", "mobile", "backend")}
    for surf, fields in overrides.items():
        out[surf].update(fields)
    return out


class TestBucketAndDecide(unittest.TestCase):
    def test_bucket_stable_and_in_range(self):
        for i in range(200):
            b = bucket("new_checkout", f"user-{i}", "prod")
            self.assertEqual(b, bucket("new_checkout", f"user-{i}", "prod"))
            self.assertTrue(0 <= b < 10000)

    def test_rollout_increase_never_kicks_anyone_out(self):
        flag = dict(CLEAN)
        for lo, hi in ((10, 30), (30, 50), (50, 100)):
            flag["rollout_pct"] = lo
            inside = {f"user-{i}" for i in range(500)
                      if decide(flag, f"user-{i}")[0]}
            flag["rollout_pct"] = hi
            still = {f"user-{i}" for i in range(500)
                     if decide(flag, f"user-{i}")[0]}
            self.assertTrue(inside <= still, f"{lo}->{hi} kicked someone out")

    def test_rollout_share_roughly_matches_pct(self):
        flag = dict(CLEAN, rollout_pct=30)
        on = sum(decide(flag, f"user-{i}")[0] for i in range(2000))
        self.assertTrue(500 < on < 700, on)

    def test_kill_switch_beats_allowlist_and_rollout(self):
        flag = dict(CLEAN, kill_switch=True, rollout_pct=100,
                    allowlist=["vip-1"])
        self.assertEqual(decide(flag, "vip-1"), (False, "kill_switch"))

    def test_allowlist_and_denylist(self):
        flag = dict(CLEAN, rollout_pct=0, allowlist=["vip-1"],
                    denylist=["bad-1"])
        self.assertTrue(decide(flag, "vip-1")[0])
        flag["rollout_pct"] = 100
        self.assertFalse(decide(flag, "bad-1")[0])

    def test_disabled_and_zero_rollout(self):
        self.assertFalse(decide(dict(CLEAN, enabled=False,
                                     rollout_pct=100), "user-1")[0])
        self.assertFalse(decide(dict(CLEAN, rollout_pct=0), "user-1")[0])
        self.assertTrue(decide(dict(CLEAN, rollout_pct=100), "user-1")[0])


class TestAuditSurfaces(unittest.TestCase):
    def codes(self, s):
        return {i.code for i in audit_surfaces(s)}

    def test_twelve_bad_configs_all_located_by_layer(self):
        bad = [
            (surfaces(web={"bucket_key": "device_id"}), "bucket_key_mismatch", "bucketing"),
            (surfaces(mobile={"salt": "mobile"}), "salt_mismatch", "bucketing"),
            (surfaces(backend={"bucketing": "random"}), "random_bucketing", "bucketing"),
            (surfaces(backend={"enabled": False}), "enabled_mismatch", "switch"),
            (surfaces(web={"fallback_on_error": True}), "fallback_mismatch", "switch"),
            (surfaces(backend={"rollout_pct": 10}), "rollout_mismatch", "config"),
            (surfaces(backend={"version": 6}), "version_mismatch", "config"),
            (surfaces(web={"kill_switch": True, "cache_ttl_s": 600,
                           "invalidate_on_kill": False}), "kill_switch_cached", "cache"),
            (surfaces(web={"cache_ttl_s": 3600, "invalidate_on_kill": False}),
             "cache_ttl_too_long", "cache"),
            (surfaces(web={"bucket_key": "anonymous_id"},
                      mobile={"bucket_key": "device_id"}), "bucket_key_mismatch", "bucketing"),
            (surfaces(web={"enabled": False}, backend={"rollout_pct": 0}),
             "enabled_mismatch", "switch"),
            (surfaces(mobile={"version": 5, "salt": "old"}), "version_mismatch", "config"),
        ]
        for s, code, layer in bad:
            issues = audit_surfaces(s)
            hit = [i for i in issues if i.code == code]
            self.assertTrue(hit, f"{code} not in {self.codes(s)}")
            self.assertEqual(hit[0].layer, layer)

    def test_eight_clean_configs_zero_false_positives(self):
        variants = [
            surfaces(),
            surfaces(web={"cache_ttl_s": 30}, mobile={"cache_ttl_s": 30},
                     backend={"cache_ttl_s": 30}),
            {n: dict(CLEAN, rollout_pct=100) for n in ("web", "mobile", "backend")},
            {n: dict(CLEAN, rollout_pct=0, enabled=False)
             for n in ("web", "mobile", "backend")},
            {n: dict(CLEAN, kill_switch=True) for n in ("web", "mobile", "backend")},
            {n: dict(CLEAN, cache_ttl_s=0) for n in ("web", "mobile", "backend")},
            {n: dict(CLEAN, version=99, salt="v2") for n in ("web", "mobile")},
            surfaces(web={"cache_ttl_s": 300, "invalidate_on_kill": True}),
        ]
        for s in variants:
            self.assertEqual(audit_surfaces(s), [], s)


class TestSimulateAndDecisions(unittest.TestCase):
    def test_naive_inconsistent_guarded_zero(self):
        r = simulate(users=200, rollout_pct=30)
        self.assertGreater(r["naive_inconsistent_users"], 50)
        self.assertEqual(r["guarded_inconsistent_users"], 0)

    def test_kill_switch_cache_exposure(self):
        r = simulate(users=200, rollout_pct=30)
        self.assertGreater(r["naive_on_after_kill"], 0)
        self.assertEqual(r["guarded_on_after_kill"], 0)

    def test_audit_decisions_locates_subject(self):
        rows = [
            {"subject": "u1", "flag": "f", "surface": "web", "on": True},
            {"subject": "u1", "flag": "f", "surface": "backend", "on": False},
            {"subject": "u2", "flag": "f", "surface": "web", "on": True},
            {"subject": "u2", "flag": "f", "surface": "backend", "on": True},
        ]
        bad = audit_decisions(rows)
        self.assertEqual([b["subject"] for b in bad], ["u1"])


class TestCli(unittest.TestCase):
    def run_cli(self, *args):
        root = Path(__file__).resolve().parents[1]
        return subprocess.run([sys.executable, str(root / "flag_guard.py"), *args],
                              capture_output=True, text=True)

    def test_audit_bad_example_exit_1(self):
        root = Path(__file__).resolve().parents[1]
        r = self.run_cli("--audit", str(root / "examples/surfaces-bad.json"))
        self.assertEqual(r.returncode, 1)
        for code in ("bucket_key_mismatch", "enabled_mismatch",
                     "version_mismatch", "kill_switch_cached"):
            self.assertIn(code, r.stdout)

    def test_audit_clean_example_exit_0(self):
        root = Path(__file__).resolve().parents[1]
        r = self.run_cli("--audit", str(root / "examples/surfaces-clean.json"))
        self.assertEqual(r.returncode, 0)
        self.assertIn("CLEAN", r.stdout)

    def test_demo_runs(self):
        r = self.run_cli("--demo")
        self.assertEqual(r.returncode, 0)
        self.assertIn("不一致", r.stdout)


if __name__ == "__main__":
    unittest.main()
