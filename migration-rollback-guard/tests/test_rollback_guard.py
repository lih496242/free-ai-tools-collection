import json, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import rollback_guard as rg

class Rehearsal(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
    def tearDown(self):
        self.td.cleanup()

    def test_guarded_all_fail_points_clean(self):
        for fp in rg.FAIL_POINTS:
            r = rg.rehearse(fp, True, self.td.name)
            self.assertTrue(r["clean"], (fp, r))
            self.assertEqual(r["diffs"], [])

    def test_guarded_old_code_reads_everything(self):
        for fp in rg.FAIL_POINTS:
            r = rg.rehearse(fp, True, self.td.name)
            self.assertEqual(r["proofs"]["old_code_reads"], 250)  # 50 users + 200 orders

    def test_naive_leaves_residue(self):
        total = sum(len(rg.rehearse(fp, False, self.td.name)["diffs"]) for fp in rg.FAIL_POINTS)
        self.assertGreater(total, 0)

    def test_naive_rename_breaks_old_code(self):
        r = rg.rehearse("after_rename", False, self.td.name)
        self.assertFalse(r["proofs"]["old_code_ok"])
        self.assertEqual(r["proofs"]["old_code_reads"], -1)

    def test_naive_mid_backfill_half_filled(self):
        path = os.path.join(self.td.name, "half.db")
        rg.make_db(path)
        con = sqlite3.connect(path); con.isolation_level = None
        rg.run_migration(con, "mid_backfill", guarded=False)
        filled = con.execute("SELECT COUNT(*) FROM users WHERE status IS NOT NULL").fetchone()[0]
        self.assertEqual(filled, 25)  # half the backfill stuck
        con.close()

    def test_guarded_mid_backfill_none_filled(self):
        path = os.path.join(self.td.name, "none.db")
        rg.make_db(path)
        con = sqlite3.connect(path); con.isolation_level = None
        rg.run_migration(con, "mid_backfill", guarded=True)
        cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
        self.assertNotIn("status", cols)
        con.close()

    def test_clean_migration_lands(self):
        r = rg.rehearse(None, True, self.td.name)
        self.assertIsNone(r["error"])

    def test_clean_migration_new_schema_present(self):
        path = os.path.join(self.td.name, "clean.db")
        rg.make_db(path)
        con = sqlite3.connect(path); con.isolation_level = None
        self.assertIsNone(rg.run_migration(con, None, guarded=True))
        cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
        self.assertIn("status", cols); self.assertIn("email_address", cols)
        idx = con.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_users_status'").fetchone()
        self.assertIsNotNone(idx)
        con.close()

    def test_fk_intact_after_guarded_rollback(self):
        for fp in rg.FAIL_POINTS:
            self.assertTrue(rg.rehearse(fp, True, self.td.name)["proofs"]["fk_ok"])

    def test_fingerprint_detects_leftover_index(self):
        path = os.path.join(self.td.name, "fp.db")
        rg.make_db(path)
        con = sqlite3.connect(path); con.isolation_level = None
        before = rg.snapshot(con)
        con.execute("CREATE INDEX idx_x ON users(email)")
        self.assertFalse(rg.proofs(con, before)["schema_same"])
        con.close()

    def test_checksum_detects_row_change(self):
        path = os.path.join(self.td.name, "cs.db")
        rg.make_db(path)
        con = sqlite3.connect(path); con.isolation_level = None
        before = rg.snapshot(con)
        con.execute("UPDATE users SET name='tampered' WHERE id=1")
        self.assertFalse(rg.proofs(con, before)["rows_same"])
        con.close()

    def test_audit_flags_unclean(self):
        report = {"rehearsals": [
            {"fail_point": "after_rename", "error": "boom",
             "proofs": {"schema_same": False, "rows_same": True, "fk_ok": True, "old_code_ok": False},
             "diffs": ["column renamed away"]},
            {"fail_point": "mid_backfill", "error": "boom",
             "proofs": {"schema_same": True, "rows_same": True, "fk_ok": True, "old_code_ok": True},
             "diffs": []},
        ]}
        p = os.path.join(self.td.name, "report.json")
        json.dump(report, open(p, "w"))
        self.assertEqual(rg.audit(p), 1)

    def test_audit_clean_passes(self):
        report = {"rehearsals": [
            {"fail_point": fp, "error": "boom",
             "proofs": {"schema_same": True, "rows_same": True, "fk_ok": True, "old_code_ok": True},
             "diffs": []} for fp in rg.FAIL_POINTS]}
        p = os.path.join(self.td.name, "report.json")
        json.dump(report, open(p, "w"))
        self.assertEqual(rg.audit(p), 0)

    def test_demo_runs(self):
        results = rg.demo()
        self.assertEqual(results[True], 0)
        self.assertGreater(results[False], 0)

    def test_snapshot_restore_path(self):
        # Simulate a rollback that lies: corrupt after guarded failure,
        # proofs must catch it (the restore branch keys off this).
        path = os.path.join(self.td.name, "lie.db")
        rg.make_db(path)
        con = sqlite3.connect(path); con.isolation_level = None
        before = rg.snapshot(con)
        rg.run_migration(con, "after_add_column", guarded=True)
        con.execute("ALTER TABLE users ADD COLUMN status TEXT")  # residue appears
        p = rg.proofs(con, before)
        self.assertFalse(p["schema_same"])
        con.close()

if __name__ == "__main__":
    unittest.main()
