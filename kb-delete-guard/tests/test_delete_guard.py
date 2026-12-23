import json, os, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from delete_guard import KnowledgeBase, audit, build_demo, acceptance

PY = os.path.join(os.path.dirname(__file__), "..", "delete_guard.py")


class TestResidue(unittest.TestCase):
    def test_naive_delete_leaks_all_four_stores(self):
        kb = build_demo(False)
        stores = {h["store"] for h in audit(kb, {"refund-v1"})}
        self.assertEqual(stores, {"chunks", "cache", "summary", "citations"})

    def test_guarded_delete_zero_residue(self):
        kb = build_demo(True)
        self.assertEqual(audit(kb, {"refund-v1"}), [])

    def test_naive_still_answers_from_deleted(self):
        kb = build_demo(False)
        ans = kb.ask("退款期限是几天")
        self.assertIn("refund-v1", ans["cited"])

    def test_guarded_answer_has_no_deleted_doc(self):
        kb = build_demo(True)
        ans = kb.ask("退款期限是几天")
        self.assertNotIn("refund-v1", ans["cited"])
        self.assertIn("refund-v2", ans["cited"])

    def test_cache_invalidated_only_for_citing_entries(self):
        kb = build_demo(True)
        kb.ask("配送时间")
        self.assertIn("配送时间", kb.cache)  # unrelated cache survives

    def test_summary_strips_deleted_fact_keeps_others(self):
        kb = build_demo(True)
        self.assertEqual(kb.summary("售后"), ["退款期限30天", "配送3到5天"])

    def test_citation_resolves_gone_not_content(self):
        kb = build_demo(True)
        for cite_id, doc in kb.citations.items():
            if doc == "refund-v1":
                r = kb.resolve_citation(cite_id)
                self.assertTrue(r["gone"])
                self.assertNotIn("text", r)

    def test_naive_citation_still_serves_text(self):
        kb = build_demo(False)
        served = [kb.resolve_citation(c) for c, d in kb.citations.items()
                  if d == "refund-v1"]
        self.assertTrue(served and all("7天" in r["text"] for r in served))

    def test_tombstoned_id_cannot_return(self):
        kb = build_demo(True)
        with self.assertRaises(ValueError):
            kb.add_doc("refund-v1", "退款政策(旧版)", "退款期限为7天。")

    def test_same_title_new_id_works(self):
        kb = build_demo(True)
        kb.add_doc("refund-v3", "退款政策(旧版)", "退款期限为14天。")
        self.assertIn("refund-v3", kb.ask("退款期限")["cited"])

    def test_other_docs_untouched(self):
        kb = build_demo(True)
        self.assertEqual(kb.ask("配送时间")["cited"], ["shipping"])
        self.assertTrue(kb.search("退款期限"))  # live docs still retrievable

    def test_delete_nonexistent_is_clean(self):
        kb = KnowledgeBase(True)
        kb.delete("ghost")
        self.assertEqual(audit(kb, {"ghost"}), [])

    def test_audit_locates_each_hit(self):
        kb = build_demo(False)
        hits = audit(kb, {"refund-v1"})
        self.assertTrue(all(h["key"] and h["doc_id"] == "refund-v1" for h in hits))
        self.assertGreaterEqual(len(hits), 7)  # 3 chunks+cache+summary+cites

    def test_acceptance(self):
        self.assertEqual(acceptance(), 0)


class TestCli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, PY, *args],
                              capture_output=True, text=True)

    def test_demo(self):
        r = self.run_cli("--demo")
        self.assertEqual(r.returncode, 0)
        self.assertIn("still answers from deleted doc: True", r.stdout)
        self.assertIn("residue 0", r.stdout)

    def test_audit_file_exit_codes(self):
        dirty = {"deleted": ["d1"],
                 "chunks": [{"chunk_id": "d1#0", "doc_id": "d1"}],
                 "cache": {}, "summaries": {}, "citations": {}}
        clean = {"deleted": ["d1"], "chunks": [], "cache": {},
                 "summaries": {}, "citations": {}}
        for data, code in ((dirty, 1), (clean, 0)):
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False, encoding="utf-8") as f:
                json.dump(data, f)
                path = f.name
            r = self.run_cli("--audit", path)
            os.unlink(path)
            self.assertEqual(r.returncode, code, r.stdout)


if __name__ == "__main__":
    unittest.main()
