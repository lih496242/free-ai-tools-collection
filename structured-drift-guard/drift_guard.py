#!/usr/bin/env python3
"""Structured-output drift guard.

Replay golden samples through a new model/prompt and compare shape, not
wording: field removed/renamed, type change, enum value outside the golden
set, null introduced, nested path drift. Value changes that keep type and
enum membership are NOT drift (the answer may legitimately differ).
"""
import json, sys
from collections import defaultdict

def typ(v):
    if v is None: return "null"
    if isinstance(v, bool): return "bool"
    if isinstance(v, int): return "int"
    if isinstance(v, float): return "float"
    if isinstance(v, str): return "str"
    if isinstance(v, list): return "list"
    if isinstance(v, dict): return "dict"
    return type(v).__name__

def _enum_sets(goldens):
    """path -> set of str values seen in goldens (only if small & repeated)."""
    seen = defaultdict(set); counts = defaultdict(int)
    def walk(v, path):
        if isinstance(v, dict):
            for k, x in v.items(): walk(x, f"{path}.{k}" if path else k)
        elif isinstance(v, list):
            for x in v: walk(x, path + "[]")
        elif isinstance(v, str):
            seen[path].add(v); counts[path] += 1
    for g in goldens: walk(g, "")
    # enum = few distinct values, seen at least twice as often as distinct
    return {p: s for p, s in seen.items() if len(s) <= 8 and counts[p] >= 2 * len(s)}

def compare(golden, new, enums=None, path=""):
    """Return list of findings dicts {path, kind, detail}."""
    out = []
    gt, nt = typ(golden), typ(new)
    if gt != nt:
        if {gt, nt} == {"int", "float"}:
            pass  # numeric widening is compatible
        elif nt == "null":
            out.append({"path": path or "$", "kind": "null_introduced",
                        "detail": f"golden {gt}, new null"})
            return out
        else:
            out.append({"path": path or "$", "kind": "type_change",
                        "detail": f"golden {gt} ({golden!r:.40}), new {nt} ({new!r:.40})"})
            return out
    if isinstance(golden, dict):
        for k in golden:
            p = f"{path}.{k}" if path else k
            if k not in new:
                # rename? same value under a new key
                renamed = [nk for nk in new if nk not in golden and new[nk] == golden[k]]
                if renamed:
                    out.append({"path": p, "kind": "field_renamed",
                                "detail": f"{k} -> {renamed[0]} (same value {golden[k]!r:.30})"})
                else:
                    out.append({"path": p, "kind": "field_removed",
                                "detail": f"golden had {k}={golden[k]!r:.30}"})
            else:
                out += compare(golden[k], new[k], enums, p)
        for k in new:
            if k not in golden:
                p = f"{path}.{k}" if path else k
                if not any(f["kind"] == "field_renamed" and f["detail"].split(" -> ")[1].split(" ")[0] == k for f in out):
                    out.append({"path": p, "kind": "field_added",
                                "detail": f"new field {k}={new[k]!r:.30} (warning)"})
    elif isinstance(golden, list):
        if golden and new:
            out += compare(golden[0], new[0], enums, path + "[]")
        elif golden and not new:
            out.append({"path": path or "$", "kind": "list_emptied",
                        "detail": f"golden {len(golden)} items, new []"})
    elif isinstance(golden, str) and enums and path in enums:
        if new not in enums[path]:
            out.append({"path": path, "kind": "enum_escape",
                        "detail": f"{new!r} not in golden enum {sorted(enums[path])}"})
    return out

def check_batch(goldens, news):
    """goldens/news: parallel lists. Returns report dict."""
    if len(goldens) != len(news):
        raise ValueError(f"sample count mismatch: {len(goldens)} golden vs {len(news)} new")
    enums = _enum_sets(goldens)
    per, kinds = [], defaultdict(int)
    for i, (g, n) in enumerate(zip(goldens, news)):
        f = compare(g, n, enums)
        for x in f: kinds[x["kind"]] += 1
        per.append({"sample": i, "findings": f})
    drifted = sum(1 for p in per if any(x["kind"] != "field_added" for x in p["findings"]))
    return {"samples": len(goldens), "drifted_samples": drifted,
            "kinds": dict(kinds), "per_sample": per,
            "enums": {k: sorted(v) for k, v in enums.items()}}

def main(argv):
    if len(argv) != 3:
        print("usage: drift_guard.py golden.jsonl new.jsonl"); return 2
    load = lambda p: [json.loads(l) for l in open(p) if l.strip()]
    rep = check_batch(load(argv[1]), load(argv[2]))
    for p in rep["per_sample"]:
        for f in p["findings"]:
            print(f"sample {p['sample']} 🔴 {f['path']} [{f['kind']}] {f['detail']}")
    print(f"samples={rep['samples']} drifted={rep['drifted_samples']} kinds={rep['kinds']}")
    return 1 if rep["drifted_samples"] else 0

if __name__ == "__main__":
    sys.exit(main(sys.argv))
