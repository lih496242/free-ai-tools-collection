import pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from revocation_guard import AuthSystem, CHANNELS, acceptance, audit


class RevocationGuardTest(unittest.TestCase):
    def system_with_creds(self, guarded):
        s = AuthSystem(guarded); s.grant("alice")
        return s, {ch: s.issue("alice", ch, 0) for ch in CHANNELS}

    def test_legit_access_before_revoke_both(self):
        for guarded in (False, True):
            s, creds = self.system_with_creds(guarded)
            self.assertTrue(all(s.access(c, 50)[0] for c in creds.values()))

    def test_naive_leaks_every_door_at_1s(self):
        s, creds = self.system_with_creds(False); s.revoke("alice")
        self.assertTrue(all(s.access(c, 30)[0] for c in creds.values()))

    def test_guarded_blocks_every_door_at_1s(self):
        s, creds = self.system_with_creds(True); s.revoke("alice")
        self.assertFalse(any(s.access(c, 101)[0] for c in creds.values()))

    def test_naive_perm_cache_expires_first(self):
        s, creds = self.system_with_creds(False); s.revoke("alice")
        self.assertFalse(s.access(creds["perm_cache"], 61)[0])
        self.assertTrue(s.access(creds["api_key"], 61)[0])

    def test_naive_websocket_outlives_everything(self):
        s, creds = self.system_with_creds(False); s.revoke("alice")
        self.assertTrue(s.access(creds["websocket"], 3600)[0])
        self.assertFalse(s.access(creds["session"], 3600)[0])

    def test_guarded_closes_live_connection(self):
        s, creds = self.system_with_creds(True); s.revoke("alice")
        allowed, reason = s.access(creds["websocket"], 101)
        self.assertFalse(allowed); self.assertEqual(reason, "connection_closed")

    def test_signed_token_tamper_denied_both(self):
        for guarded in (False, True):
            s, creds = self.system_with_creds(guarded)
            creds["signed_token"]["token"] += "x"
            self.assertFalse(s.access(creds["signed_token"], 10)[0])

    def test_signed_token_expiry_denied(self):
        s, creds = self.system_with_creds(False)
        self.assertFalse(s.access(creds["signed_token"], 901)[0])

    def test_other_principal_unaffected(self):
        s, _ = self.system_with_creds(True); s.grant("dave"); s.revoke("alice")
        self.assertTrue(s.access(s.issue("dave", "session", 200), 210)[0])

    def test_regrant_new_cred_works_old_stays_dead(self):
        s, creds = self.system_with_creds(True); s.revoke("alice"); s.regrant("alice")
        self.assertTrue(s.access(s.issue("alice", "api_key", 300), 310)[0])
        self.assertFalse(s.access(creds["session"], 310)[0])

    def test_never_granted_denied_guarded(self):
        s = AuthSystem(True)
        self.assertFalse(s.access(s.issue("mallory", "session", 0), 10)[0])

    def test_second_revoke_kills_second_generation(self):
        s = AuthSystem(True); s.grant("alice"); s.revoke("alice"); s.regrant("alice")
        cred = s.issue("alice", "session", 300); s.revoke("alice")
        self.assertFalse(s.access(cred, 310)[0])

    def test_audit_demo_numbers(self):
        naive, guarded = audit(False), audit(True)
        self.assertEqual(naive["leak_count"], 17)
        self.assertEqual(naive["max_delay_s"], 600)
        self.assertEqual(len(naive["leaking_channels"]), 5)
        self.assertEqual(guarded["leak_count"], 0)

    def test_acceptance(self):
        r = acceptance()
        self.assertEqual(r["naive_leaks_detected"], 12)
        self.assertEqual(r["guarded_stopped"], 12)
        self.assertEqual(r["clean_ok"], 8)


if __name__ == "__main__":
    unittest.main()
