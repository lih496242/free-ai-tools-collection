import pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from jwt_guard import (sign_jwt, verify_jwt, Reject, audit_rotation,
                       acceptance, DEMO_BAD, DEMO_SAFE, OLD_SECRET, NEW_SECRET)

class TestSignVerify(unittest.TestCase):
    def test_roundtrip(self):
        t = sign_jwt({"sub": "u1", "exp": 100}, OLD_SECRET, "key-old")
        self.assertEqual(verify_jwt(t, {"key-old": OLD_SECRET}, 50)["sub"], "u1")
    def test_unknown_kid(self):
        t = sign_jwt({"exp": 100}, NEW_SECRET, "key-new")
        with self.assertRaises(Reject) as c: verify_jwt(t, {"key-old": OLD_SECRET}, 0)
        self.assertEqual(c.exception.reason, "unknown_kid:key-new")
    def test_bad_signature(self):
        t = sign_jwt({"exp": 100}, b"attacker-secret", "key-old")
        with self.assertRaises(Reject) as c: verify_jwt(t, {"key-old": OLD_SECRET}, 0)
        self.assertEqual(c.exception.reason, "bad_signature")
    def test_alg_none_rejected(self):
        t = sign_jwt({"exp": 100}, OLD_SECRET, "key-old", alg="none")
        with self.assertRaises(Reject) as c: verify_jwt(t, {"key-old": OLD_SECRET}, 0)
        self.assertTrue(c.exception.reason.startswith("alg_not_allowed"))
    def test_expired_and_leeway(self):
        t = sign_jwt({"exp": 100}, OLD_SECRET, "key-old")
        with self.assertRaises(Reject): verify_jwt(t, {"key-old": OLD_SECRET}, 101)
        self.assertTrue(verify_jwt(t, {"key-old": OLD_SECRET}, 101, leeway_min=5))
    def test_nbf(self):
        t = sign_jwt({"nbf": 100, "exp": 200}, OLD_SECRET, "key-old")
        with self.assertRaises(Reject): verify_jwt(t, {"key-old": OLD_SECRET}, 50)
    def test_malformed(self):
        with self.assertRaises(Reject): verify_jwt("not.a.jwt!", {"key-old": OLD_SECRET}, 0)

class TestAudit(unittest.TestCase):
    def test_demo_bad(self):
        r = audit_rotation(DEMO_BAD)
        self.assertEqual(r["misrejected_tokens"], 23)
        reasons = {f["reason"] for f in r["findings"]}
        self.assertEqual(reasons, {"unknown_kid:key-new", "unknown_kid:key-old"})
    def test_demo_safe(self):
        r = audit_rotation(DEMO_SAFE)
        self.assertTrue(r["safe"]); self.assertEqual(r["misrejected_tokens"], 0)
    def test_acceptance_12_of_12(self):
        r = acceptance()
        self.assertEqual((r["bad_detected"], r["bad_total"]), (12, 12))
        self.assertEqual(r["clean_false_alarms"], 0)
    def test_window_located(self):
        r = audit_rotation({"token_ttl_min": 120, "new_publish_min": 30, "old_retire_min": 180})
        f = r["findings"][0]
        self.assertEqual((f["first_verify_min"], f["last_verify_min"]), (0, 25))
    def test_skew_flagged(self):
        r = audit_rotation({"token_ttl_min": 120, "new_publish_min": -60,
                            "old_retire_min": 180, "verifier_clock_skew_min": 10})
        self.assertTrue(any("clock_skew" in f["reason"] for f in r["findings"]))
    def test_advice_names_fix(self):
        r = audit_rotation(DEMO_BAD)
        self.assertTrue(any("JWKS" in s for s in r["advice"]))
        self.assertTrue(any("120" in s for s in r["advice"]))

if __name__ == "__main__":
    unittest.main()
