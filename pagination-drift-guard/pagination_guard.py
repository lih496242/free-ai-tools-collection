#!/usr/bin/env python3
"""Pagination drift guard: offset vs keyset(cursor) under concurrent writes.

刷到第二页，订单怎么重了？列表接口翻页时有人插入/删除新单，
offset 分页的窗口整体平移：插入新行 -> 边界行重复出现；
删除已看过的行 -> 下一行被跳过漏掉。游标（keyset）分页按
"上一页最后一行的排序键"继续，不受窗口平移影响。

本工具做两件事：
1. simulate(): 给定初始数据、页大小、翻页间隙发生的插入/删除，
   分别用 offset 与 cursor 跑完所有页，报重复 ID、漏掉 ID（全程
   存在却从没出现）、以及各自定位到第几页。
2. audit_pages(): 拿真实接口抓到的分页结果（每页 ID 列表）+ 期望
   全集，对账重复/漏单/乱序，可直接挂回归测试。

排序约定：按 seq 降序（新在前，信息流/订单列表最常见），
seq 唯一且单调（自增 ID 或 (created_at, id) 复合键的等价物）。
纯标准库，无第三方依赖。
"""
import argparse
import json
import sys
from collections import Counter


def _sorted_ids(rows):
    """rows: dict id -> seq. Return ids sorted by seq desc."""
    return [i for i, _ in sorted(rows.items(), key=lambda kv: -kv[1])]


def simulate(strategy, initial, page_size, mutations=None, max_pages=1000):
    """Run one pagination strategy against a mutating dataset.

    initial: list of (id, seq). mutations: dict page_index -> list of ops
    applied AFTER that page (0-based) is fetched, before the next page.
    Ops: ("insert", id, seq) / ("delete", id).

    Returns dict with pages, duplicates {id: [page,...]},
    missed [id,...] (present from start to end, never seen),
    seen count. Newly inserted rows are not counted as missed:
    a reader who started before they existed legitimately never sees them.
    """
    if strategy not in ("offset", "cursor"):
        raise ValueError(f"unknown strategy: {strategy}")
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    mutations = mutations or {}
    rows = dict(initial)
    always_present = set(rows)
    pages = []
    cursor_seq = None
    offset = 0
    for page_idx in range(max_pages):
        ordered = _sorted_ids(rows)
        if strategy == "offset":
            page = ordered[offset:offset + page_size]
            offset += page_size
        else:
            rest = [i for i in ordered
                    if cursor_seq is None or rows[i] < cursor_seq]
            page = rest[:page_size]
            if page:
                cursor_seq = rows[page[-1]]
        if not page:
            break
        pages.append(page)
        for op in mutations.get(page_idx, []):
            if op[0] == "insert":
                rows[op[1]] = op[2]
            elif op[0] == "delete":
                rows.pop(op[1], None)
                always_present.discard(op[1])
            else:
                raise ValueError(f"unknown op: {op}")
        if len(page) < page_size and not mutations.get(page_idx):
            # Last partial page and nothing changed after it: done.
            # (With mutations we must fetch once more to observe drift.)
            break
    seen_pages = {}
    for idx, page in enumerate(pages):
        for i in page:
            seen_pages.setdefault(i, []).append(idx)
    duplicates = {i: ps for i, ps in seen_pages.items() if len(ps) > 1}
    missed = sorted(always_present - set(seen_pages),
                    key=lambda i: -dict(initial)[i])
    return {
        "strategy": strategy,
        "pages": pages,
        "duplicates": duplicates,
        "missed": missed,
        "seen": sum(len(p) for p in pages),
        "unique_seen": len(seen_pages),
    }


def audit_pages(pages, expected_ids=None, seq_of=None):
    """Audit captured pages from a real API.

    pages: list of lists of ids, in fetch order.
    expected_ids: full set that should appear exactly once (optional;
    without it only duplicates/order can be checked).
    seq_of: optional id -> seq for order checking (desc expected).
    Returns findings list of dicts {kind, id, pages/detail}.
    """
    findings = []
    seen_pages = {}
    for idx, page in enumerate(pages):
        for i in page:
            seen_pages.setdefault(i, []).append(idx)
    for i, ps in seen_pages.items():
        if len(ps) > 1:
            findings.append({"kind": "duplicate", "id": i, "pages": ps,
                             "detail": f"{i} 在第 {','.join(str(p+1) for p in ps)} 页重复出现"})
    if expected_ids is not None:
        for i in expected_ids:
            if i not in seen_pages:
                findings.append({"kind": "missed", "id": i, "pages": [],
                                 "detail": f"{i} 全程存在却从没出现（漏单）"})
        for i in seen_pages:
            if i not in set(expected_ids):
                findings.append({"kind": "unexpected", "id": i,
                                 "pages": seen_pages[i],
                                 "detail": f"{i} 不在期望全集里"})
    if seq_of is not None:
        flat = [i for page in pages for i in page]
        for a, b in zip(flat, flat[1:]):
            if seq_of[a] < seq_of[b]:
                findings.append({"kind": "out_of_order", "id": b, "pages": [],
                                 "detail": f"{b} 排在 {a} 后面但更新（乱序）"})
    return findings


def compare(initial, page_size, mutations=None):
    return {s: simulate(s, initial, page_size, mutations)
            for s in ("offset", "cursor")}


def _demo():
    initial = [(f"ORD-{i:02d}", i) for i in range(20, 0, -1)]
    # 翻完第1页后插入2条新单；翻完第2页后删掉1条已看过的
    mutations = {
        0: [("insert", "ORD-22", 22), ("insert", "ORD-21", 21)],
        1: [("delete", "ORD-18")],
    }
    result = compare(initial, 5, mutations)
    for name, r in result.items():
        print(f"[{name}] pages={r['pages']}")
        print(f"  重复: {r['duplicates'] or '无'}  漏掉: {r['missed'] or '无'}")
    bad = result["offset"]["duplicates"] or result["offset"]["missed"]
    print("判定:", "🔴 offset 已漂移，换游标分页" if bad else "🟢 无漂移")
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="分页漂移守卫")
    ap.add_argument("--demo", action="store_true", help="跑内置演示场景")
    ap.add_argument("--audit", metavar="FILE",
                    help="JSON 文件: {pages:[[id,...]], expected:[id,...]}")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.audit:
        data = json.load(open(args.audit, encoding="utf-8"))
        findings = audit_pages(data["pages"], data.get("expected"))
        if args.json:
            print(json.dumps(findings, ensure_ascii=False, indent=2))
        else:
            for f in findings:
                print(f"🔴 [{f['kind']}] {f['detail']}")
            print(f"findings: {len(findings)}")
        return 1 if findings else 0
    return _demo()


if __name__ == "__main__":
    sys.exit(main())
