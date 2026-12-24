#!/usr/bin/env python3
"""event-order-guard: 钱还没付，系统先退款了。

支付/物流回调不保证顺序：退款先到、付款后到是常事。无脑处理
（来什么事件就把状态改成什么）会让终态被旧事件拉回去——已退款
的订单又变回已发货，客服和对账一起崩。

守卫三件事：
1. 单调状态机：状态只许前进，终态（refunded/cancelled）吸收一切
   后来事件，旧事件记为 stale 丢弃并留痕。
2. 前置缓冲：前置条件没满足的事件（没付款先来退款）先进缓冲，
   前置事件到达后按顺序回放，不丢、不提前生效。
3. 事件去重：同一事件 id 只处理一次；同 id 不同类型是冲突，
   单独报警，不静默吞掉。

缓冲里一直等不到前置的事件会留在 pending 里报告——那说明上游
真的丢了事件，而不是被守卫藏起来了。

用法：
    python3 event_order_guard.py --demo
    python3 event_order_guard.py --audit events.json   # [{"id":..,"type":..}, ...]
退出码：audit 发现 pending/conflict 时为 1，可挂 CI/定时任务。
"""
import argparse
import itertools
import json
import sys

# 事件 -> (序号, 前置事件或 None)。序号只许前进。
EVENTS = {
    "created":   (1, None),
    "paid":      (2, "created"),
    "shipped":   (3, "paid"),
    "delivered": (4, "shipped"),
    "refunded":  (5, "paid"),      # 终态
    "cancelled": (5, "created"),   # 终态，且只许在付款前
}
TERMINAL = {"refunded", "cancelled"}
RANK = {name: rank for name, (rank, _) in EVENTS.items()}
PREREQ = {name: pre for name, (_, pre) in EVENTS.items()}


class GuardedOrder:
    """单调状态机 + 前置缓冲 + 去重。feed() 返回本次处理结果。"""

    def __init__(self):
        self.status = None            # 当前状态（None = 还没 created）
        self.history = []             # 真正生效的状态序列
        self.buffer = []              # 等前置的事件 [(id, type)]
        self.seen = {}                # event_id -> type
        self.stale = []               # 被丢弃的旧事件 [(id, type, 原因)]
        self.duplicates = 0
        self.conflicts = []           # 同 id 不同类型 [(id, 旧类型, 新类型)]
        self.applied_from_buffer = 0

    @property
    def rank(self):
        return RANK[self.status] if self.status else 0

    @property
    def pending(self):
        return list(self.buffer)

    def _can_apply(self, etype):
        if self.status in TERMINAL:
            return False
        if etype == "cancelled":
            return self.status == "created"
        pre = PREREQ[etype]
        if pre is not None and self.rank < RANK[pre]:
            return False
        return RANK[etype] > self.rank

    def _is_stale(self, etype):
        """永远不可能再生效的事件（区别于只是前置没到的）。"""
        if self.status in TERMINAL:
            return True
        if etype == "cancelled":
            return self.rank >= RANK["paid"]  # 已付款不能再取消
        return RANK[etype] <= self.rank

    def _apply(self, etype):
        self.status = etype
        self.history.append(etype)

    def _drain(self):
        """前置满足后按序号回放缓冲；变 stale 的移出并留痕。"""
        progressed = True
        while progressed:
            progressed = False
            for item in sorted(self.buffer, key=lambda x: RANK[x[1]]):
                eid, etype = item
                if self._can_apply(etype):
                    self.buffer.remove(item)
                    self._apply(etype)
                    self.applied_from_buffer += 1
                    progressed = True
                    break
                if self._is_stale(etype):
                    self.buffer.remove(item)
                    self.stale.append((eid, etype, "buffered_then_stale"))
                    progressed = True
                    break

    def feed(self, event_id, etype):
        """返回 applied / buffered / stale / duplicate / conflict。"""
        if etype not in EVENTS:
            raise ValueError(f"unknown event type: {etype!r}")
        if event_id in self.seen:
            if self.seen[event_id] == etype:
                self.duplicates += 1
                return "duplicate"
            self.conflicts.append((event_id, self.seen[event_id], etype))
            return "conflict"
        self.seen[event_id] = etype
        if self._can_apply(etype):
            self._apply(etype)
            self._drain()
            return "applied"
        if self._is_stale(etype):
            self.stale.append((event_id, etype, "stale"))
            return "stale"
        self.buffer.append((event_id, etype))
        return "buffered"


def naive_run(types):
    """无脑处理：来什么改什么。返回 (最终状态, 状态序列, 倒退次数)。"""
    history = list(types)
    regressions = sum(
        1 for a, b in zip(history, history[1:]) if RANK[b] < RANK[a])
    return (history[-1] if history else None), history, regressions


def guarded_run(events):
    """events: [(id, type), ...]。返回 GuardedOrder。"""
    order = GuardedOrder()
    for eid, etype in events:
        order.feed(eid, etype)
    return order


def regressions_of(history):
    return sum(1 for a, b in zip(history, history[1:]) if RANK[b] < RANK[a])


def permutation_sweep(types=("created", "paid", "shipped", "refunded")):
    """跑遍全部排列，对比无脑处理与守卫。"""
    rows = []
    for perm in itertools.permutations(types):
        n_final, _, n_reg = naive_run(perm)
        g = guarded_run([(f"e{i}", t) for i, t in enumerate(perm)])
        rows.append({
            "perm": perm,
            "naive_final": n_final,
            "naive_regressions": n_reg,
            "guarded_final": g.status,
            "guarded_regressions": regressions_of(g.history),
            "guarded_pending": len(g.pending),
        })
    return rows


def audit(events):
    """events: [{"id":..,"type":..}] 或 ["paid", ...]。返回报告 dict。"""
    norm = []
    for i, e in enumerate(events):
        if isinstance(e, str):
            norm.append((f"e{i}", e))
        else:
            norm.append((str(e["id"]), e["type"]))
    types = [t for _, t in norm]
    n_final, _, n_reg = naive_run(types)
    g = guarded_run(norm)
    return {
        "naive_final": n_final,
        "naive_regressions": n_reg,
        "guarded_final": g.status,
        "guarded_history": g.history,
        "guarded_regressions": regressions_of(g.history),
        "applied_from_buffer": g.applied_from_buffer,
        "stale": [list(s) for s in g.stale],
        "duplicates": g.duplicates,
        "conflicts": [list(c) for c in g.conflicts],
        "pending": [list(p) for p in g.pending],
    }


def demo():
    example = ["refunded", "shipped", "paid", "created"]
    print("乱序示例（退款最先到，创建最后到）:", " -> ".join(example))
    n_final, n_hist, n_reg = naive_run(example)
    print(f"  无脑处理: {' -> '.join(n_hist)}  最终={n_final} 倒退={n_reg} 次")
    g = guarded_run([(f"e{i}", t) for i, t in enumerate(example)])
    print(f"  守卫    : {' -> '.join(g.history)}  最终={g.status} "
          f"倒退={regressions_of(g.history)} 次 stale={len(g.stale)}")
    rows = permutation_sweep()
    n_bad_final = sum(1 for r in rows if r["naive_final"] != "refunded")
    n_reg_total = sum(r["naive_regressions"] for r in rows)
    n_reg_perms = sum(1 for r in rows if r["naive_regressions"] > 0)
    g_ok = sum(1 for r in rows if r["guarded_final"] == "refunded"
               and r["guarded_regressions"] == 0 and r["guarded_pending"] == 0)
    print(f"\ncreated/paid/shipped/refunded 全部 {len(rows)} 种排列:")
    print(f"  无脑处理: {n_reg_perms}/{len(rows)} 种排列出现状态倒退"
          f"（共 {n_reg_total} 次），{n_bad_final}/{len(rows)} 种最终状态不是 refunded")
    print(f"  守卫    : {g_ok}/{len(rows)} 种排列最终 refunded、倒退 0、pending 0")
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--demo", action="store_true", help="24 种排列全跑对比")
    ap.add_argument("--audit", metavar="FILE",
                    help='事件 JSON 文件: [{"id":"1","type":"paid"}, ...]')
    args = ap.parse_args(argv)
    if args.audit:
        with open(args.audit, encoding="utf-8") as f:
            events = json.load(f)
        report = audit(events)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if (report["pending"] or report["conflicts"]) else 0
    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
