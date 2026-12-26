import io
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from zip_guard import (BAD_CASES, CLEAN_CASES, Entry, UnsafeArchive,
                       audit_entries, audit_zip, demo, safe_extract)


def make_zip(path, entries):
    """entries: list of (name, data) or (name, data, is_symlink)."""
    with zipfile.ZipFile(path, "w") as zf:
        for item in entries:
            name, data = item[0], item[1]
            if len(item) > 2 and item[2]:
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o120777 << 16
                zf.writestr(info, data)
            else:
                zf.writestr(name, data)


class TestAcceptance(unittest.TestCase):
    def test_12_bad_all_blocked_with_location(self):
        self.assertEqual(len(BAD_CASES), 12)
        for label, entries in BAD_CASES:
            findings = audit_entries(entries)
            self.assertTrue(findings, label)
            for f in findings:
                self.assertTrue(f.entry, label)
                self.assertTrue(f.code, label)
                self.assertTrue(f.target, label)

    def test_8_clean_zero_false_positives(self):
        self.assertEqual(len(CLEAN_CASES), 8)
        for label, entries in CLEAN_CASES:
            self.assertEqual(audit_entries(entries), [], label)

    def test_demo_numbers(self):
        r = demo()
        self.assertEqual(r, {"bad_blocked": 12, "bad_naive": 12,
                             "clean_ok": 8})


class TestCodes(unittest.TestCase):
    def codes(self, entries):
        return [f.code for f in audit_entries(entries)]

    def test_traversal(self):
        self.assertEqual(self.codes([Entry("../x")]), ["path_traversal"])

    def test_backslash_traversal(self):
        self.assertEqual(self.codes([Entry("..\\..\\x")]),
                         ["backslash_traversal"])

    def test_absolute_and_drive_and_unc(self):
        self.assertEqual(self.codes([Entry("/etc/x")]), ["absolute_path"])
        self.assertEqual(self.codes([Entry("C:\\x")]), ["windows_drive"])
        self.assertEqual(self.codes([Entry("\\\\srv\\share\\x")]),
                         ["unc_path"])

    def test_symlink_then_write_through_flagged_twice(self):
        codes = self.codes([Entry("link", True, "/etc"),
                            Entry("link/cron.d/evil")])
        self.assertEqual(codes, ["absolute_symlink",
                                 "through_symlink_escape"])

    def test_symlink_chain_escape(self):
        codes = self.codes([Entry("d1", True, "d2"),
                            Entry("d2", True, "/tmp/out"),
                            Entry("d1/evil")])
        self.assertIn("absolute_symlink", codes)
        self.assertIn("through_symlink_escape", codes)

    def test_internal_dotdot_and_dotfile_not_flagged(self):
        self.assertEqual(audit_entries([Entry("a/../b.txt")]), [])
        self.assertEqual(audit_entries([Entry("..hidden/f.txt")]), [])

    def test_write_through_internal_symlink_ok(self):
        entries = [Entry("real/", False), Entry("link", True, "real"),
                   Entry("link/a.txt")]
        self.assertEqual(audit_entries(entries), [])


class TestRealZip(unittest.TestCase):
    def test_audit_real_bad_zip(self):
        with tempfile.TemporaryDirectory() as td:
            zp = os.path.join(td, "bad.zip")
            make_zip(zp, [("ok.txt", "hi"), ("../evil.txt", "x"),
                          ("link", "/etc", True),
                          ("link/cron.d/evil", "x")])
            codes = [f.code for f in audit_zip(zp)]
            self.assertEqual(codes, ["path_traversal", "absolute_symlink",
                                     "through_symlink_escape"])

    def test_safe_extract_refuses_whole_archive(self):
        with tempfile.TemporaryDirectory() as td:
            zp = os.path.join(td, "bad.zip")
            dest = os.path.join(td, "dest")
            make_zip(zp, [("ok.txt", "hi"), ("../evil.txt", "x")])
            with self.assertRaises(UnsafeArchive):
                safe_extract(zp, dest)
            # nothing extracted, nothing escaped
            self.assertFalse(os.path.exists(os.path.join(td, "evil.txt")))
            self.assertFalse(os.path.exists(os.path.join(dest, "ok.txt")))

    def test_safe_extract_clean_chinese_and_internal_symlink_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            zp = os.path.join(td, "good.zip")
            dest = os.path.join(td, "dest")
            make_zip(zp, [("报告/总结.txt", "内容"),
                          ("docs/readme.txt", "readme"),
                          ("link", "docs/readme.txt", True)])
            stats = safe_extract(zp, dest)
            self.assertEqual(stats["files"], 2)
            self.assertEqual(stats["symlinks_skipped"], 1)
            with open(os.path.join(dest, "报告", "总结.txt"),
                      encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "内容")
            self.assertFalse(os.path.islink(os.path.join(dest, "link")))

    def test_preexisting_dest_symlink_escape_refused(self):
        with tempfile.TemporaryDirectory() as td:
            outside = os.path.join(td, "outside")
            dest = os.path.join(td, "dest")
            os.makedirs(outside)
            os.makedirs(dest)
            os.symlink(outside, os.path.join(dest, "sub"))
            zp = os.path.join(td, "good.zip")
            make_zip(zp, [("sub/evil.txt", "x")])
            with self.assertRaises(UnsafeArchive):
                safe_extract(zp, dest)
            self.assertFalse(os.path.exists(os.path.join(outside,
                                                          "evil.txt")))

    def test_declared_size_cap(self):
        with tempfile.TemporaryDirectory() as td:
            zp = os.path.join(td, "big.zip")
            make_zip(zp, [("a.txt", "x" * 1000)])
            with self.assertRaises(UnsafeArchive):
                safe_extract(zp, os.path.join(td, "d"),
                             max_total_bytes=10)


if __name__ == "__main__":
    unittest.main()
