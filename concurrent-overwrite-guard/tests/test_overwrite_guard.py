import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from overwrite_guard import GuardedStore, audit_edits, simulate  # noqa: E402


def fresh():
    s = GuardedStore()
    s.create("order-7", {"address": "旧地址", "phone": "138", "note": ""})
    return s


class TestGuardedStore(unittest.TestCase):
    def test_sequential_save(self):
        s = fresh()
        data, v = s.load("order-7")
        r = s.save("order-7", data, v, {"address": "新地址"})
        self.assertEqual((r.status, r.version), ("saved", 2))
        self.assertEqual(s.load("order-7")[0]["address"], "新地址")

    def test_disjoint_fields_rebase_both_survive(self):
        s = fresh()
        a, av = s.load("order-7")
        b, bv = s.load("order-7")
        s.save("order-7", a, av, {"address": "地址A"})
        r = s.save("order-7", b, bv, {"phone": "139"})
        self.assertEqual(r.status, "rebased")
        data, _ = s.load("order-7")
        self.assertEqual((data["address"], data["phone"]), ("地址A", "139"))

    def test_same_field_conflict_writes_nothing(self):
        s = fresh()
        a, av = s.load("order-7")
        b, bv = s.load("order-7")
        s.save("order-7", a, av, {"address": "地址A"})
        r = s.save("order-7", b, bv, {"address": "地址B", "note": "hi"})
        self.assertEqual(r.status, "conflict")
        self.assertEqual([c.field for c in r.conflicts], ["address"])
        self.assertEqual(r.conflicts[0].yours, "地址B")
        self.assertEqual(r.conflicts[0].theirs, "地址A")
        data, v = s.load("order-7")
        self.assertEqual((data["address"], data["note"], v), ("地址A", "", 2))

    def test_same_edit_both_sides_is_not_conflict(self):
        s = fresh()
        a, av = s.load("order-7")
        b, bv = s.load("order-7")
        s.save("order-7", a, av, {"note": "已确认"})
        r = s.save("order-7", b, bv, {"note": "已确认"})
        self.assertEqual(r.status, "rebased")

    def test_stale_save_after_delete_does_not_resurrect(self):
        s = fresh()
        a, av = s.load("order-7")
        b, bv = s.load("order-7")
        self.assertEqual(s.delete("order-7", av).status, "deleted")
        r = s.save("order-7", b, bv, {"phone": "139"})
        self.assertEqual(r.status, "deleted")
        self.assertEqual(s.load("order-7"), (None, 0))

    def test_delete_stale_version_conflicts(self):
        s = fresh()
        a, av = s.load("order-7")
        b, bv = s.load("order-7")
        s.save("order-7", a, av, {"address": "地址A"})
        r = s.delete("order-7", bv)
        self.assertEqual(r.status, "conflict")
        self.assertIsNotNone(s.load("order-7")[0])

    def test_create_duplicate_conflicts(self):
        s = fresh()
        self.assertEqual(s.create("order-7", {}).status, "conflict")

    def test_missing_row(self):
        s = GuardedStore()
        self.assertEqual(s.save("nope", {}, 0, {"x": 1}).status, "missing")
        self.assertEqual(s.delete("nope", 1).status, "missing")

    def test_version_increments_each_save(self):
        s = fresh()
        for i in range(5):
            data, v = s.load("order-7")
            s.save("order-7", data, v, {"note": str(i)})
        self.assertEqual(s.load("order-7")[1], 6)

    def test_threads_no_lost_updates(self):
        s = GuardedStore()
        s.create("row", {f"f{i}": "base" for i in range(20)})
        base, v = s.load("row")

        def edit(i):
            s.save("row", base, v, {f"f{i}": f"editor{i}"})

        threads = [threading.Thread(target=edit, args=(i,))
                   for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        data, version = s.load("row")
        kept = sum(1 for val in data.values() if val != "base")
        # 20 threads, disjoint fields, all based on v1: every edit lands.
        self.assertEqual(kept, 20)
        self.assertEqual(version, 21)


class TestAuditAndSimulate(unittest.TestCase):
    def test_audit_locates_lost_update(self):
        events = [
            {"actor": "alice", "row": "o7", "base_version": 3,
             "saved_version": 4, "fields": ["address"]},
            {"actor": "bob", "row": "o7", "base_version": 3,
             "saved_version": 5, "fields": ["phone"]},
        ]
        f = audit_edits(events)
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["actor"], "bob")
        self.assertEqual(f[0]["clobbered_fields"], ["address"])
        self.assertEqual(f[0]["overwrote"], ["alice"])

    def test_audit_clean_sequence_no_findings(self):
        events = [
            {"actor": "alice", "row": "o7", "base_version": 3,
             "saved_version": 4, "fields": ["address"]},
            {"actor": "bob", "row": "o7", "base_version": 4,
             "saved_version": 5, "fields": ["phone"]},
        ]
        self.assertEqual(audit_edits(events), [])

    def test_audit_rows_are_independent(self):
        events = [
            {"actor": "alice", "row": "o7", "base_version": 3,
             "saved_version": 4, "fields": ["address"]},
            {"actor": "bob", "row": "o8", "base_version": 3,
             "saved_version": 4, "fields": ["phone"]},
        ]
        self.assertEqual(audit_edits(events), [])

    def test_twelve_bad_interleavings_all_caught(self):
        # 12 stale-save shapes: 2..13 editors all based on v1.
        for n in range(2, 14):
            events = [{"actor": f"e{i}", "row": "r", "base_version": 1,
                       "saved_version": i + 2, "fields": [f"f{i}"]}
                      for i in range(n)]
            findings = audit_edits(events)
            self.assertEqual(len(findings), n - 1, f"n={n}")

    def test_eight_clean_sequences_no_false_positive(self):
        for n in range(1, 9):
            events = [{"actor": f"e{i}", "row": "r", "base_version": i + 1,
                       "saved_version": i + 2, "fields": [f"f{i}"]}
                      for i in range(n)]
            self.assertEqual(audit_edits(events), [], f"n={n}")

    def test_simulate_naive_loses_guarded_keeps(self):
        for n in (2, 5, 10):
            s = simulate(editors=n)
            self.assertEqual(s["naive_lost"], n - 1)
            self.assertEqual(s["guard_lost"], 0)
            self.assertEqual(s["guard_kept"], n)


if __name__ == "__main__":
    unittest.main()
