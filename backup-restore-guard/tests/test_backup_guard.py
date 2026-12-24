import sqlite3, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backup_guard import (KEY_QUERIES, backup_db, build_demo_db, demo_scenarios,
                          log_only_check, main, make_manifest, verify_restore)


class BackupRestoreGuardTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = Path(self.td.name)
        self.src = self.dir / "prod.db"
        build_demo_db(self.src)
        self.manifest = make_manifest(self.src, KEY_QUERIES)
        self.good = self.dir / "good.db"
        backup_db(self.src, self.good)

    def tearDown(self):
        self.td.cleanup()

    def test_clean_backup_restores(self):
        ok, issues = verify_restore(self.good, self.manifest)
        self.assertTrue(ok, issues)

    def test_manifest_counts_and_queries(self):
        self.assertEqual(self.manifest["tables"]["users"]["rows"], 50)
        self.assertEqual(self.manifest["tables"]["orders"]["rows"], 200)
        self.assertGreater(
            self.manifest["key_queries"]["paid_order_total_cents"]["value"], 0)

    def test_all_bad_scenarios_caught(self):
        cases, manifest = demo_scenarios(self.dir / "demo")
        bad = [(n, p) for n, p in cases if n != "clean"]
        self.assertEqual(len(bad), 12)
        for name, p in bad:
            ok, issues = verify_restore(p, manifest)
            self.assertFalse(ok, f"{name} slipped through")
            self.assertTrue(issues)

    def test_log_only_check_mostly_green_on_garbage(self):
        cases, _ = demo_scenarios(self.dir / "demo2")
        bad = [p for n, p in cases if n != "clean"]
        green = sum(1 for p in bad if log_only_check(p))
        self.assertGreaterEqual(green, 10)  # the point: log check is blind

    def test_empty_tables_named(self):
        p = self.dir / "e.db"; backup_db(self.src, p)
        c = sqlite3.connect(p); c.execute("DELETE FROM orders"); c.commit(); c.close()
        ok, issues = verify_restore(p, self.manifest)
        self.assertFalse(ok)
        self.assertTrue(any(i.startswith("row_count_mismatch:orders") for i in issues))

    def test_tamper_same_row_count_caught_by_checksum(self):
        p = self.dir / "t.db"; backup_db(self.src, p)
        c = sqlite3.connect(p)
        c.execute("UPDATE orders SET amount_cents=amount_cents+1 WHERE id=7")
        c.commit(); c.close()
        ok, issues = verify_restore(p, self.manifest)
        self.assertFalse(ok)
        self.assertIn("checksum_mismatch:orders", issues)

    def test_missing_file(self):
        ok, issues = verify_restore(self.dir / "nope.db", self.manifest)
        self.assertEqual((ok, issues), (False, ["backup_missing_or_empty"]))

    def test_verify_does_not_touch_backup(self):
        before = self.good.read_bytes()
        verify_restore(self.good, self.manifest)
        self.assertEqual(self.good.read_bytes(), before)

    def test_clean_variants_no_false_alarm(self):
        for users, orders in [(1, 1), (10, 0), (200, 1000), (37, 73)]:
            src = self.dir / f"s{users}_{orders}.db"
            build_demo_db(src, users, orders)
            bak = self.dir / f"b{users}_{orders}.db"
            backup_db(src, bak)
            ok, issues = verify_restore(bak, make_manifest(src, KEY_QUERIES))
            self.assertTrue(ok, (users, orders, issues))

    def test_schema_drift_caught_even_with_same_rows(self):
        p = self.dir / "d.db"; backup_db(self.src, p)
        c = sqlite3.connect(p)
        c.execute("ALTER TABLE users ADD COLUMN nickname TEXT")
        c.commit(); c.close()
        ok, issues = verify_restore(p, self.manifest)
        self.assertFalse(ok)
        self.assertIn("schema_mismatch", issues)

    def test_cli_verify_exit_codes(self):
        import json
        mf = self.dir / "manifest.json"
        mf.write_text(json.dumps(self.manifest))
        self.assertEqual(main(["--verify", str(self.good), str(mf)]), 0)
        bad = self.dir / "bad.db"; bad.write_bytes(b"x" * 2048)
        self.assertEqual(main(["--verify", str(bad), str(mf)]), 1)

    def test_cli_demo_runs(self):
        self.assertEqual(main(["--demo"]), 0)


if __name__ == "__main__":
    unittest.main()
