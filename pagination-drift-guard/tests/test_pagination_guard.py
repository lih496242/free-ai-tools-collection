import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from pagination_guard import audit_pages, compare, simulate  # noqa: E402


def initial(n=20):
    return [(f"ORD-{i:02d}", i) for i in range(n, 0, -1)]


class TestDrift(unittest.TestCase):
    def test_insert_newer_duplicates_boundary_offset(self):
        r = simulate("offset", initial(), 5,
                     {0: [("insert", "ORD-21", 21)]})
        self.assertEqual(r["duplicates"], {"ORD-16": [0, 1]})
        self.assertEqual(r["missed"], [])

    def test_insert_newer_cursor_clean(self):
        r = simulate("cursor", initial(), 5,
                     {0: [("insert", "ORD-21", 21)]})
        self.assertEqual(r["duplicates"], {})
        self.assertEqual(r["missed"], [])
        self.assertEqual(r["unique_seen"], 20)

    def test_delete_seen_skips_next_offset(self):
        r = simulate("offset", initial(), 5, {0: [("delete", "ORD-20")]})
        self.assertEqual(r["missed"], ["ORD-15"])
        self.assertEqual(r["duplicates"], {})

    def test_delete_seen_cursor_clean(self):
        r = simulate("cursor", initial(), 5, {0: [("delete", "ORD-20")]})
        self.assertEqual(r["missed"], [])
        self.assertEqual(r["unique_seen"], 20)

    def test_delete_unseen_not_missed(self):
        for s in ("offset", "cursor"):
            r = simulate(s, initial(), 5, {0: [("delete", "ORD-10")]})
            self.assertNotIn("ORD-10", r["missed"])

    def test_no_mutation_both_clean(self):
        for s in ("offset", "cursor"):
            r = simulate(s, initial(), 5)
            self.assertEqual((r["duplicates"], r["missed"]), ({}, []))
            self.assertEqual(r["unique_seen"], 20)

    def test_insert_older_appears_once_cursor(self):
        r = simulate("cursor", initial(), 5,
                     {0: [("insert", "ORD-00", 0)]})
        self.assertEqual(r["duplicates"], {})
        self.assertIn("ORD-00", r["pages"][-1])

    def test_page_size_one(self):
        r = simulate("offset", initial(3), 1,
                     {0: [("insert", "ORD-04", 4)]})
        self.assertEqual(r["duplicates"], {"ORD-03": [0, 1]})

    def test_exact_multiple_of_page_size(self):
        r = simulate("cursor", initial(10), 5)
        self.assertEqual(len(r["pages"]), 2)
        self.assertEqual(r["unique_seen"], 10)

    def test_empty_dataset(self):
        r = simulate("offset", [], 5)
        self.assertEqual(r["pages"], [])

    def test_bad_strategy(self):
        with self.assertRaises(ValueError):
            simulate("magic", initial(), 5)

    def test_demo_scenario(self):
        mut = {0: [("insert", "ORD-22", 22), ("insert", "ORD-21", 21)],
               1: [("delete", "ORD-18")]}
        res = compare(initial(), 5, mut)
        self.assertTrue(res["offset"]["duplicates"])
        self.assertEqual(res["cursor"]["duplicates"], {})
        self.assertEqual(res["cursor"]["missed"], [])


class TestAudit(unittest.TestCase):
    def test_duplicate_located(self):
        f = audit_pages([["a", "b"], ["b", "c"]], ["a", "b", "c"])
        self.assertEqual([(x["kind"], x["id"], x["pages"]) for x in f],
                         [("duplicate", "b", [0, 1])])

    def test_missed_and_unexpected(self):
        f = audit_pages([["a", "x"]], ["a", "b"])
        self.assertEqual({(x["kind"], x["id"]) for x in f},
                         {("missed", "b"), ("unexpected", "x")})

    def test_clean_pages_no_findings(self):
        self.assertEqual(audit_pages([["a", "b"], ["c"]],
                                     ["a", "b", "c"]), [])

    def test_out_of_order(self):
        f = audit_pages([["a", "c", "b"]], seq_of={"a": 3, "b": 2, "c": 1})
        self.assertEqual([x["kind"] for x in f], ["out_of_order"])


class TestAcceptance(unittest.TestCase):
    """挑刺官验收：12 组插入/删除场景 offset 漂移全检出、cursor 全干净；
    8 组干净场景两种策略误报 0。"""

    MUTATING = [
        {0: [("insert", "N1", 21)]},
        {0: [("insert", "N1", 21), ("insert", "N2", 22)]},
        {1: [("insert", "N1", 21)]},
        {2: [("insert", "N1", 21), ("insert", "N2", 22),
             ("insert", "N3", 23)]},
        {0: [("delete", "ORD-20")]},
        {0: [("delete", "ORD-19")]},
        {1: [("delete", "ORD-15")]},
        {0: [("delete", "ORD-20"), ("delete", "ORD-19")]},
        {0: [("insert", "N1", 21)], 1: [("delete", "ORD-18")]},
        {0: [("delete", "ORD-20")], 2: [("insert", "N1", 21)]},
        {3: [("insert", "N1", 21)]},
        {0: [("insert", "N1", 21)], 1: [("insert", "N2", 22)],
         2: [("insert", "N3", 23)]},
    ]
    CLEAN = [
        (20, 5, None), (20, 4, None), (7, 3, None), (1, 5, None),
        (20, 20, None), (0, 5, None), (13, 1, None), (100, 9, None),
    ]

    def test_12_mutating_scenarios(self):
        detected = 0
        for mut in self.MUTATING:
            res = compare(initial(), 5, mut)
            off, cur = res["offset"], res["cursor"]
            if off["duplicates"] or off["missed"]:
                detected += 1
            self.assertEqual(cur["duplicates"], {}, mut)
            self.assertEqual(cur["missed"], [], mut)
        self.assertEqual(detected, 12)

    def test_8_clean_scenarios(self):
        for n, size, mut in self.CLEAN:
            res = compare(initial(n), size, mut)
            for r in res.values():
                self.assertEqual(r["duplicates"], {})
                self.assertEqual(r["missed"], [])


if __name__ == "__main__":
    unittest.main()
