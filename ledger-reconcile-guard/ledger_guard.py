#!/usr/bin/env python3
"""双边流水对账定位器 (ledger-reconcile-guard).

两份流水 CSV 按订单号对齐，自动分类：缺单 / 重单 / 金额差 / 退款冲正对不上，
并用二分定位首个差异时间窗。只比总账会漏掉正负抵消——这里同时报
净差 (net) 和毛差 (gross)，两者之差就是被抵消掩盖的金额。

CSV 列：order_id,amount,time[,kind]
  amount  元，带两位小数；负数在无 kind 列时视为退款。
  time    ISO 时间，如 2026-12-21T02:37:00（带时区会自动换算到 UTC）。
  kind    payment / refund，缺省 payment。

金额一律转成分 (int) 再比，浮点数不进对账。零依赖，标准库 only。

用法：
  python3 ledger_guard.py a.csv b.csv          # 对账，有差异退出码 1
  python3 ledger_guard.py a.csv b.csv --json   # JSON 输出，接流水线
  python3 ledger_guard.py --demo               # 埋 20 条差异的实测样本
"""
import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

CATEGORIES = [
    "missing_in_b", "missing_in_a",
    "duplicate_in_b", "duplicate_in_a",
    "amount_mismatch", "refund_mismatch",
    "extra_in_b", "extra_in_a",
]


def parse_amount_cents(raw):
    """'12.34' -> 1234。亚分金额直接拒绝，不静默四舍五入。"""
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"金额无法解析: {raw!r}")
    cents = d * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"金额有亚分尾数，拒绝静默取整: {raw!r}")
    return int(cents)


def parse_time(raw):
    s = str(raw).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return rows_from_dicts(csv.DictReader(f))


def rows_from_dicts(dicts):
    rows = []
    for i, d in enumerate(dicts, start=2):
        try:
            order_id = str(d["order_id"]).strip()
            cents = parse_amount_cents(d["amount"])
            ts = parse_time(d["time"])
        except KeyError as e:
            raise ValueError(f"第 {i} 行缺列 {e}，需要 order_id,amount,time")
        except ValueError as e:
            raise ValueError(f"第 {i} 行: {e}")
        kind = str(d.get("kind") or "").strip().lower()
        if kind not in ("payment", "refund"):
            kind = "refund" if cents < 0 else "payment"
        rows.append({"order_id": order_id, "cents": abs(cents),
                     "kind": kind, "time": ts})
    return rows


def net_cents(rows):
    return sum(r["cents"] if r["kind"] == "payment" else -r["cents"]
               for r in rows)


def classify_order(order_id, a_rows, b_rows):
    """返回 (findings, diff_cents)。diff = A 净额 - B 净额。"""
    diff = net_cents(a_rows) - net_cents(b_rows)
    findings = []
    if a_rows and not b_rows:
        return [{"order_id": order_id, "category": "missing_in_b",
                 "detail": f"A 有 {len(a_rows)} 行，B 整单缺失",
                 "diff_cents": diff}], diff
    if b_rows and not a_rows:
        return [{"order_id": order_id, "category": "missing_in_a",
                 "detail": f"B 有 {len(b_rows)} 行，A 整单缺失",
                 "diff_cents": diff}], diff

    for kind in ("payment", "refund"):
        a_amt = sorted(r["cents"] for r in a_rows if r["kind"] == kind)
        b_amt = sorted(r["cents"] for r in b_rows if r["kind"] == kind)
        # 多重集交集先抵消：同额分笔付款两边都有，不算重单
        common = Counter(a_amt) & Counter(b_amt)
        a_rem = list((Counter(a_amt) - common).elements())
        b_rem = list((Counter(b_amt) - common).elements())
        # 剩余两两配对 = 金额差（退款则为冲正金额对不上）
        pairs = min(len(a_rem), len(b_rem))
        for x, y in zip(sorted(a_rem)[:pairs], sorted(b_rem)[:pairs]):
            cat = "amount_mismatch" if kind == "payment" else "refund_mismatch"
            findings.append({
                "order_id": order_id, "category": cat,
                "detail": f"{kind} A={x/100:.2f} B={y/100:.2f} 差 {(x-y)/100:+.2f}",
                "diff_cents": (x - y) if kind == "payment" else (y - x)})
        # 配不上的多余行：金额在对方出现过 = 重单；退款多余 = 冲正没对上；
        # 其余 = 多出一笔
        for side, rem, other in (("a", sorted(a_rem)[pairs:], b_amt),
                                 ("b", sorted(b_rem)[pairs:], a_amt)):
            for amt in rem:
                if amt in other:
                    cat = f"duplicate_in_{side}"
                    detail = f"{kind} {amt/100:.2f} 在 {side.upper()} 多记一遍"
                elif kind == "refund":
                    cat = "refund_mismatch"
                    detail = (f"退款 {amt/100:.2f} 只在 {side.upper()} 有，"
                              f"对方没冲正")
                else:
                    cat = f"extra_in_{side}"
                    detail = f"{kind} {amt/100:.2f} 只在 {side.upper()} 有"
                sign = 1 if side == "a" else -1
                if kind == "refund":
                    sign = -sign
                findings.append({"order_id": order_id, "category": cat,
                                 "detail": detail,
                                 "diff_cents": sign * amt})
    return findings, diff


def first_divergence(order_diffs):
    """二分定位首个差异订单。

    order_diffs: [(time, order_id, diff_cents)] 已按时间排序。
    对 |diff| 做分段和二分：左半段毛差为 0 才往右找，正负抵消
    藏不住（用毛差不用净差，正是为此）。返回 (index, 检查次数)。
    """
    abs_diffs = [abs(d) for _, _, d in order_diffs]
    prefix = [0]
    for v in abs_diffs:
        prefix.append(prefix[-1] + v)
    if prefix[-1] == 0:
        return None, 0
    lo, hi, checks = 0, len(abs_diffs) - 1, 0
    while lo < hi:
        mid = (lo + hi) // 2
        checks += 1
        if prefix[mid + 1] - prefix[lo] > 0:
            hi = mid
        else:
            lo = mid + 1
    return lo, checks


def reconcile(a_rows, b_rows):
    a_by, b_by = defaultdict(list), defaultdict(list)
    for r in a_rows:
        a_by[r["order_id"]].append(r)
    for r in b_rows:
        b_by[r["order_id"]].append(r)

    findings, order_diffs, matched = [], [], 0
    for oid in sorted(set(a_by) | set(b_by)):
        f, diff = classify_order(oid, a_by.get(oid, []), b_by.get(oid, []))
        times = [r["time"] for r in a_by.get(oid, []) + b_by.get(oid, [])]
        order_diffs.append((min(times), oid, diff))
        if f:
            findings.extend(f)
        else:
            matched += 1
    order_diffs.sort()

    counts = Counter(f["category"] for f in findings)
    pos = sum(d for _, _, d in order_diffs if d > 0)
    neg = -sum(d for _, _, d in order_diffs if d < 0)
    gross, net = pos + neg, pos - neg
    masked = min(pos, neg)  # 被正负抵消掩盖、只看总账看不见的金额

    idx, checks = first_divergence(order_diffs)
    first = None
    if idx is not None:
        t, oid, d = order_diffs[idx]
        win_start = t.replace(minute=0, second=0, microsecond=0)
        first = {"order_id": oid, "time": t.isoformat(),
                 "window": [win_start.isoformat(),
                            (win_start + timedelta(hours=1)).isoformat()],
                 "diff_cents": d, "bisect_checks": checks,
                 "orders_total": len(order_diffs)}

    return {
        "matched_orders": matched,
        "diff_orders": len(order_diffs) - matched,
        "counts": {c: counts.get(c, 0) for c in CATEGORIES},
        "findings": findings,
        "net_diff_cents": net,
        "gross_diff_cents": gross,
        "masked_by_netting_cents": masked,
        "first_divergence": first,
    }


def demo_rows():
    """确定性样本：300 单对平 + 缺单/重单/金额差/退款冲正各埋 5 条。

    金额差里含一对 +50.00 / -50.00 正负抵消：总账净差会把这 50 块藏掉。
    首个差异埋在 02:37 的 DUP-1，二分应定位到 02:00-03:00 窗口。
    """
    base = datetime(2026, 12, 21)
    a, b = [], []

    def add(rows, oid, yuan, hh, mm, kind="payment"):
        rows.append({"order_id": oid, "cents": parse_amount_cents(yuan),
                     "kind": kind,
                     "time": base.replace(hour=hh, minute=mm)})

    for i in range(1, 301):
        t = base + timedelta(minutes=4 * i)
        amt = f"{20 + (i * 37) % 480}.{(i * 13) % 100:02d}"
        for rows in (a, b):
            rows.append({"order_id": f"ORD-{i:04d}",
                         "cents": parse_amount_cents(amt),
                         "kind": "payment", "time": t})
    for i in range(1, 6):  # 缺单：A 有 B 无
        add(a, f"MISS-{i}", "88.00", 5 + i, 10)
    for i in range(1, 6):  # 重单：B 多记一遍，DUP-1 是全场首个差异
        add(a, f"DUP-{i}", "66.00", 2, 37) if i == 1 else \
            add(a, f"DUP-{i}", "66.00", 6 + i, 20)
        add(b, f"DUP-{i}", "66.00", 2, 37) if i == 1 else \
            add(b, f"DUP-{i}", "66.00", 6 + i, 20)
        add(b, f"DUP-{i}", "66.00", 2, 38) if i == 1 else \
            add(b, f"DUP-{i}", "66.00", 6 + i, 21)
    deltas = ["150.00", "50.00", "112.34", "92.11", "100.01"]  # A 恒 100
    for i, b_amt in enumerate(deltas, start=1):  # 金额差，前两条正负抵消
        add(a, f"AMT-{i}", "100.00", 8 + i, 5)
        add(b, f"AMT-{i}", b_amt, 8 + i, 5)
    for i in range(1, 6):  # 退款冲正：3 条 B 没冲正，2 条冲正金额对不上
        add(a, f"REF-{i}", "120.00", 14 + i, 0)
        add(b, f"REF-{i}", "120.00", 14 + i, 0)
        add(a, f"REF-{i}", "120.00", 14 + i, 30, kind="refund")
        if i > 3:
            add(b, f"REF-{i}", "100.00", 14 + i, 30, kind="refund")
    return a, b


def fmt_yuan(cents):
    return f"{cents / 100:+,.2f}"


def print_report(rep):
    print(f"对平订单 {rep['matched_orders']} 单，差异订单 {rep['diff_orders']} 单")
    labels = {"missing_in_b": "缺单(B缺)", "missing_in_a": "缺单(A缺)",
              "duplicate_in_b": "重单(B多记)", "duplicate_in_a": "重单(A多记)",
              "amount_mismatch": "金额差", "refund_mismatch": "退款冲正对不上",
              "extra_in_b": "多出一笔(B)", "extra_in_a": "多出一笔(A)"}
    for cat in CATEGORIES:
        n = rep["counts"][cat]
        if n:
            print(f"  {labels[cat]}: {n}")
    print(f"总账净差 (A-B): {fmt_yuan(rep['net_diff_cents'])} 元")
    print(f"逐单毛差合计:   {rep['gross_diff_cents'] / 100:,.2f} 元")
    if rep["masked_by_netting_cents"]:
        print(f"⚠️ 被正负抵消掩盖: {rep['masked_by_netting_cents'] / 100:,.2f} 元"
              f"——只看总账，这部分钱少了也看不出来")
    fd = rep["first_divergence"]
    if fd:
        print(f"首个差异: {fd['order_id']} @ {fd['time']}，"
              f"时间窗 {fd['window'][0][11:16]}-{fd['window'][1][11:16]}"
              f"（二分 {fd['bisect_checks']} 次检查定位，"
              f"共 {fd['orders_total']} 单）")
    for f in rep["findings"]:
        print(f"  🔴 {f['order_id']} [{f['category']}] {f['detail']}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="双边流水对账定位器")
    ap.add_argument("a", nargs="?", help="流水 A 的 CSV")
    ap.add_argument("b", nargs="?", help="流水 B 的 CSV")
    ap.add_argument("--demo", action="store_true", help="跑埋 20 条差异的样本")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)

    try:
        if args.demo:
            a_rows, b_rows = demo_rows()
        elif args.a and args.b:
            a_rows, b_rows = read_rows(args.a), read_rows(args.b)
        else:
            ap.error("需要 a.csv b.csv，或 --demo")
    except (OSError, ValueError) as e:
        print(f"读取失败: {e}", file=sys.stderr)
        return 2

    rep = reconcile(a_rows, b_rows)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print_report(rep)
    return 1 if rep["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
