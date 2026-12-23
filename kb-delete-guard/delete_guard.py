#!/usr/bin/env python3
"""Knowledge-base deletion-residue guard: file deleted, AI still answers from it.

Deleting a document row is not deleting the document. Four other places
keep copies that retrieval can still reach:

- vector chunks   (the index still returns the deleted text)
- query cache     (a cached answer quoting the doc is served verbatim)
- rollup summary  (a per-topic summary distilled the doc's facts)
- citations       (old answers still resolve to the deleted source)

Naive system: delete() removes the doc row only -- search, cache,
summary and citations keep serving the content, so the AI answers
from a file the admin believes is gone.
Guarded system: delete() writes a tombstone, purges the doc's chunks,
invalidates every cache entry that cited it, strips its facts from
summaries, and makes citations resolve to "gone". Re-adding a new
document with the same title gets a fresh id and works normally;
the tombstoned id can never come back.

audit() scans all four stores for residue of deleted doc ids and
locates each hit (store + key), so it can gate a deletion in CI.
Deterministic, stdlib only, no network.
"""
import argparse, json, re, sys
from collections import Counter

STORES = ("chunks", "cache", "summary", "citations")


def _tokens(text):
    return re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.lower())


def _bigrams(text):
    t = "".join(_tokens(text))
    return {t[i:i + 2] for i in range(len(t) - 1)} | set(_tokens(text))


class KnowledgeBase:
    def __init__(self, guarded):
        self.guarded = guarded
        self.docs = {}          # doc_id -> {title, text}
        self.chunks = []        # {chunk_id, doc_id, text, grams}
        self.cache = {}         # query -> {answer, cited: [doc_id]}
        self.summaries = {}     # topic -> [{doc_id, fact}]
        self.citations = {}     # cite_id -> doc_id
        self.tombstones = set()
        self._seq = 0

    # -- ingest ---------------------------------------------------------
    def add_doc(self, doc_id, title, text, topic=None, fact=None):
        if doc_id in self.tombstones:
            raise ValueError(f"doc {doc_id} is tombstoned; use a new id")
        self.docs[doc_id] = {"title": title, "text": text}
        # chunk by sentence, like a real indexer would
        for i, sent in enumerate(s for s in re.split(r"[。！？.!?；;]", text) if s.strip()):
            self.chunks.append({"chunk_id": f"{doc_id}#{i}", "doc_id": doc_id,
                                "text": sent.strip(), "grams": _bigrams(sent)})
        if topic and fact:
            self.summaries.setdefault(topic, []).append(
                {"doc_id": doc_id, "fact": fact})
        return doc_id

    # -- retrieval --------------------------------------------------------
    def search(self, query, top=3):
        q = _bigrams(query)
        scored = []
        for c in self.chunks:
            score = len(q & c["grams"])
            if score:
                scored.append((score, c))
        scored.sort(key=lambda x: -x[0])
        return [c for _, c in scored[:top]]

    def ask(self, query):
        """Answer from cache if present, else retrieve + cite + cache."""
        if query in self.cache:
            hit = self.cache[query]
            return {"answer": hit["answer"], "cited": list(hit["cited"]),
                    "from_cache": True}
        hits = self.search(query)
        if not hits:
            return {"answer": "", "cited": [], "from_cache": False}
        cited = []
        for c in hits:
            if c["doc_id"] not in cited:
                cited.append(c["doc_id"])
        answer = "；".join(c["text"] for c in hits)
        self._seq += 1
        for d in cited:
            self.citations[f"cite-{self._seq}-{d}"] = d
        self.cache[query] = {"answer": answer, "cited": cited}
        return {"answer": answer, "cited": cited, "from_cache": False}

    def summary(self, topic):
        return [e["fact"] for e in self.summaries.get(topic, [])]

    def resolve_citation(self, cite_id):
        doc_id = self.citations.get(cite_id)
        if doc_id is None:
            return None
        if self.guarded and doc_id in self.tombstones:
            return {"doc_id": doc_id, "gone": True}
        doc = self.docs.get(doc_id)
        return {"doc_id": doc_id, "gone": False,
                "title": doc["title"] if doc else "(deleted row)",
                "text": doc["text"] if doc else self._chunk_text(doc_id)}

    def _chunk_text(self, doc_id):
        return "。".join(c["text"] for c in self.chunks if c["doc_id"] == doc_id)

    # -- deletion ---------------------------------------------------------
    def delete(self, doc_id):
        self.docs.pop(doc_id, None)
        if not self.guarded:
            return  # naive: row gone, every copy stays reachable
        self.tombstones.add(doc_id)
        self.chunks = [c for c in self.chunks if c["doc_id"] != doc_id]
        self.cache = {q: v for q, v in self.cache.items()
                      if doc_id not in v["cited"]}
        for topic in self.summaries:
            self.summaries[topic] = [e for e in self.summaries[topic]
                                     if e["doc_id"] != doc_id]
        # citations keep their id (old answers exist) but resolve to gone


def audit(kb, deleted_ids):
    """Locate every residue of deleted docs across the four stores."""
    hits = []
    for c in kb.chunks:
        if c["doc_id"] in deleted_ids:
            hits.append({"store": "chunks", "key": c["chunk_id"],
                         "doc_id": c["doc_id"]})
    for q, v in kb.cache.items():
        for d in v["cited"]:
            if d in deleted_ids:
                hits.append({"store": "cache", "key": q, "doc_id": d})
    for topic, entries in kb.summaries.items():
        for e in entries:
            if e["doc_id"] in deleted_ids:
                hits.append({"store": "summary", "key": topic,
                             "doc_id": e["doc_id"]})
    for cite_id, d in kb.citations.items():
        if d in deleted_ids:
            resolved = kb.resolve_citation(cite_id)
            if resolved and not resolved["gone"]:
                hits.append({"store": "citations", "key": cite_id,
                             "doc_id": d})
    return hits


def build_demo(guarded):
    kb = KnowledgeBase(guarded)
    kb.add_doc("refund-v1", "退款政策(旧版)",
               "退款期限为7天。超过7天不予退款。退款需提供订单号。",
               topic="售后", fact="退款期限7天")
    kb.add_doc("refund-v2", "退款政策(新版)",
               "退款期限为30天。30天内可无理由退款。退款原路返回。",
               topic="售后", fact="退款期限30天")
    kb.add_doc("shipping", "配送说明",
               "配送时间为3到5天。偏远地区配送7天。",
               topic="售后", fact="配送3到5天")
    kb.ask("退款期限是几天")          # warm the cache + citations with v1+v2
    kb.ask("超过期限还能退款吗")
    kb.delete("refund-v1")            # admin deletes the old policy
    return kb


def demo():
    for guarded in (False, True):
        kb = build_demo(guarded)
        hits = audit(kb, {"refund-v1"})
        by_store = Counter(h["store"] for h in hits)
        ans = kb.ask("退款期限是几天")
        stale = "7天" in ans["answer"] and "refund-v1" in ans["cited"]
        label = "guarded tombstone+purge" if guarded else "naive delete-row-only"
        print(f"[{label}] residue {len(hits)} "
              f"({dict(by_store)}), still answers from deleted doc: {stale}")
    return 0


def acceptance():
    """12 bad deletions must leak naive / be clean guarded; 8 clean cases
    must not be falsely flagged or broken by the guard."""
    bad_leak = bad_clean = 0
    for i in range(12):
        results = {}
        for guarded in (False, True):
            kb = KnowledgeBase(guarded)
            # vary the shape: chunk count, cache warmth, summary, cites
            sents = "。".join(f"机密条款{i}第{j}条内容{j}" for j in range(1 + i % 4))
            kb.add_doc("secret", "机密文件", sents + "。",
                       topic="内部", fact=f"机密事实{i}")
            kb.add_doc("public", "公开文件", "公开内容人人可看。")
            if i % 3 != 2:
                kb.ask(f"机密条款{i}")            # warm cache + citation
            if i % 4 == 3:
                kb.ask("机密文件内容")             # second cached query
            kb.delete("secret")
            results[guarded] = audit(kb, {"secret"})
        if results[False]:
            bad_leak += 1
        if not results[True]:
            bad_clean += 1
    clean_ok = 0
    checks = []
    kb = build_demo(True)
    checks.append(kb.ask("配送时间")["cited"] == ["shipping"])       # others intact
    checks.append("退款期限30天" in kb.summary("售后"))               # v2 fact kept
    checks.append("退款期限7天" not in kb.summary("售后"))            # v1 fact gone
    checks.append("refund-v2" not in kb.tombstones and bool(kb.search("退款期限")))  # live doc intact
    kb2 = KnowledgeBase(True)
    kb2.delete("never-existed")
    checks.append(audit(kb2, {"never-existed"}) == [])               # delete ghost ok
    kb.add_doc("refund-v3", "退款政策(旧版)", "退款期限为14天。")      # same title, new id
    checks.append("refund-v3" in kb.ask("退款期限")["cited"])         # re-add works
    try:
        kb.add_doc("refund-v1", "x", "y。")
        checks.append(False)
    except ValueError:
        checks.append(True)                                          # tombstone stays dead
    kb3 = build_demo(True)
    checks.append(all(kb3.resolve_citation(c)["gone"]
                      for c, d in kb3.citations.items() if d == "refund-v1"))
    clean_ok = sum(checks)
    print(f"bad deletions: naive leaked {bad_leak}/12, guarded clean {bad_clean}/12")
    print(f"clean cases: {clean_ok}/8 ok")
    return 0 if (bad_leak, bad_clean, clean_ok) == (12, 12, 8) else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--demo", action="store_true")
    p.add_argument("--acceptance", action="store_true")
    p.add_argument("--audit", metavar="FILE",
                   help='JSON {"deleted": [...], "chunks": [...], "cache": {...},'
                        ' "summaries": {...}, "citations": {...}}; exit 1 on residue')
    a = p.parse_args(argv)
    if a.demo:
        return demo()
    if a.acceptance:
        return acceptance()
    if a.audit:
        data = json.load(open(a.audit, encoding="utf-8"))
        kb = KnowledgeBase(guarded=False)
        kb.chunks = [{"chunk_id": c["chunk_id"], "doc_id": c["doc_id"],
                      "text": c.get("text", ""), "grams": set()}
                     for c in data.get("chunks", [])]
        kb.cache = data.get("cache", {})
        kb.summaries = data.get("summaries", {})
        kb.citations = data.get("citations", {})
        hits = audit(kb, set(data.get("deleted", [])))
        for h in hits:
            print(f"RESIDUE {h['store']} key={h['key']} doc={h['doc_id']}")
        print(f"{len(hits)} residue hit(s)")
        return 1 if hits else 0
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
