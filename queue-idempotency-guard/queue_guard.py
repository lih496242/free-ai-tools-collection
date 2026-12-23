#!/usr/bin/env python3
"""Queue duplicate-consumption guard: inbox-pattern idempotency, proven by
real delivery + real ledger writes (sqlite3, stdlib only).

The failure: queues deliver at-least-once. Consumer applies the effect
(charge / ship / refund), then crashes before ack -- or the broker simply
redelivers -- and the same message is processed again. Without dedup the
customer is charged twice for one order.

The fix rehearsed here is the inbox pattern: the dedup record and the
business effect are written in ONE transaction. Either both commit (a
redelivery is recognised and skipped) or neither does (a redelivery is
processed fresh, exactly once). Same message_id with a *different*
payload is not a duplicate -- it is a conflict and must be flagged, not
silently swallowed.
"""
import argparse, hashlib, json, sqlite3, sys, tempfile, os


class Crash(Exception):
    """Simulated consumer crash at a named point."""


def payload_hash(delivery):
    payload = {k: delivery[k] for k in ("kind", "order_id", "amount_cents")
               if k in delivery}
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


class Consumer:
    def __init__(self, db_path=":memory:", guarded=True):
        self.guarded = guarded
        self.db = sqlite3.connect(db_path)
        self.db.isolation_level = None  # explicit BEGIN/COMMIT
        self.db.execute("CREATE TABLE IF NOT EXISTS inbox("
                        "message_id TEXT PRIMARY KEY, payload_hash TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS effects("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                        "message_id TEXT, kind TEXT, order_id TEXT,"
                        "amount_cents INTEGER)")

    def _apply(self, d):
        self.db.execute(
            "INSERT INTO effects(message_id,kind,order_id,amount_cents)"
            " VALUES(?,?,?,?)",
            (d["message_id"], d["kind"], d["order_id"], d["amount_cents"]))

    def process(self, d, crash=None):
        """Returns applied|duplicate|conflict. crash in
        {before_commit, after_commit_before_ack} raises Crash."""
        if not self.guarded:
            # Naive consumer: effect is durable the moment it is written,
            # there is no dedup record at all.
            self._apply(d)
            if crash:
                raise Crash(crash)
            return "applied"
        self.db.execute("BEGIN IMMEDIATE")
        row = self.db.execute(
            "SELECT payload_hash FROM inbox WHERE message_id=?",
            (d["message_id"],)).fetchone()
        if row:
            self.db.execute("COMMIT")
            return "duplicate" if row[0] == payload_hash(d) else "conflict"
        self.db.execute("INSERT INTO inbox VALUES(?,?)",
                        (d["message_id"], payload_hash(d)))
        self._apply(d)
        if crash == "before_commit":
            self.db.execute("ROLLBACK")
            raise Crash(crash)
        self.db.execute("COMMIT")
        if crash == "after_commit_before_ack":
            raise Crash(crash)
        return "applied"

    def effects(self):
        return self.db.execute(
            "SELECT message_id,kind,order_id,amount_cents FROM effects"
            " ORDER BY id").fetchall()

    def close(self):
        self.db.close()


def run(deliveries, guarded=True, db_path=":memory:"):
    """deliveries: list of dicts, optional 'crash' key per delivery.
    A crash means no ack, so the broker redelivers -- the scenario lists
    that redelivery explicitly as the next entry."""
    c = Consumer(db_path, guarded=guarded)
    events = []
    for d in deliveries:
        try:
            events.append((d["message_id"], c.process(d, d.get("crash"))))
        except Crash as e:
            events.append((d["message_id"], f"crashed:{e}"))
    eff = c.effects()
    c.close()
    return {"effects": eff, "events": events,
            "applied": sum(1 for _, s in events if s == "applied"),
            "duplicates": sum(1 for _, s in events if s == "duplicate"),
            "conflicts": sum(1 for _, s in events if s == "conflict")}


def audit_deliveries(deliveries):
    """Audit a recorded delivery log (no processing): locate every
    redelivery and every same-id-different-payload conflict."""
    seen, dups, conflicts = {}, [], []
    for i, d in enumerate(deliveries):
        mid, h = d["message_id"], payload_hash(d)
        if mid not in seen:
            seen[mid] = (i, h)
        elif seen[mid][1] == h:
            dups.append({"message_id": mid, "first_at": seen[mid][0],
                         "again_at": i})
        else:
            conflicts.append({"message_id": mid, "first_at": seen[mid][0],
                              "again_at": i})
    return {"deliveries": len(deliveries), "unique": len(seen),
            "duplicates": dups, "conflicts": conflicts,
            "would_duplicate_effects": len(dups)}


def D(mid, kind="charge", order="ORD-1", amount=19900, **kw):
    d = {"message_id": mid, "kind": kind, "order_id": order,
         "amount_cents": amount}
    d.update(kw)
    return d


DEMO = [
    D("msg-1", "charge", "ORD-1001", 19900,
      crash="after_commit_before_ack"),   # charged, ack lost
    D("msg-1", "charge", "ORD-1001", 19900),          # broker redelivers
    D("msg-2", "ship", "ORD-1001", 0),
    D("msg-2", "ship", "ORD-1001", 0),                # redelivered
    D("msg-3", "charge", "ORD-1002", 9900),
    D("msg-3", "charge", "ORD-1002", 12900),          # same id, amount changed
]


def demo():
    naive, guarded = run(DEMO, guarded=False), run(DEMO, guarded=True)
    print(f"[无去重] 投递 {len(DEMO)} 次，落账 {len(naive['effects'])} 笔")
    for e in naive["effects"]:
        print(f"  {e[0]} {e[1]} {e[2]} {e[3]/100:.2f}")
    print(f"[收件箱去重] 落账 {len(guarded['effects'])} 笔，"
          f"拦重复 {guarded['duplicates']} 次，"
          f"同ID异内容冲突 {guarded['conflicts']} 次")
    for e in guarded["effects"]:
        print(f"  {e[0]} {e[1]} {e[2]} {e[3]/100:.2f}")
    extra = len(naive["effects"]) - len(guarded["effects"])
    print(f"同一笔订单多扣/多发：无去重多出 {extra} 笔，守卫 0 笔")
    return naive, guarded


def _bad_scenarios():
    many = [D(f"m{i}", order=f"ORD-{i}", amount=100 * i) for i in range(20)]
    return [
        ("精确重投", [D("a"), D("a")], 1),
        ("三连重投", [D("a"), D("a"), D("a")], 1),
        ("落账后崩溃未ack", [D("a", crash="after_commit_before_ack"), D("a")], 1),
        ("提交前崩溃", [D("a", crash="before_commit"), D("a")], 1),
        ("同ID金额被改", [D("a"), D("a", amount=29900)], 1),
        ("同ID订单被换", [D("a"), D("a", order="ORD-9")], 1),
        ("交错重投", [D("a"), D("b", order="ORD-2"), D("a")], 2),
        ("延迟20条后重投", many + [many[3]], 20),
        ("重复发货", [D("s", "ship", "ORD-1", 0), D("s", "ship", "ORD-1", 0)], 1),
        ("重复退款", [D("r", "refund", "ORD-1", 19900),
                      D("r", "refund", "ORD-1", 19900)], 1),
        ("投递元数据变了内容没变",
         [D("a", attempt=1), D("a", attempt=2)], 1),
        ("扣款+发货各自重投",
         [D("a"), D("s", "ship", "ORD-1", 0), D("a"),
          D("s", "ship", "ORD-1", 0)], 2),
    ]


def _clean_scenarios():
    return [
        ("单条", [D("a")], 1),
        ("多条唯一", [D(f"m{i}", order=f"ORD-{i}") for i in range(10)], 10),
        ("同订单分期扣款不同ID",
         [D("a", amount=10000), D("b", amount=9900)], 2),
        ("同金额不同ID", [D("a"), D("b", order="ORD-2")], 2),
        ("乱序到达", [D("c", order="ORD-3"), D("a"), D("b", order="ORD-2")], 3),
        ("同订单不同动作",
         [D("a"), D("s", "ship", "ORD-1", 0), D("r", "refund", "ORD-1", 500)], 3),
        ("失败后新ID重试", [D("a", crash="before_commit"),
                            D("a2")], 1),
        ("空投递", [], 0),
    ]


def acceptance():
    bad_ok = clean_ok = 0
    for name, deliveries, expect in _bad_scenarios():
        g, n = run(deliveries, True), run(deliveries, False)
        ok = (len(g["effects"]) == expect
              and len(n["effects"]) > expect)
        bad_ok += ok
        print(f"{'OK ' if ok else 'FAIL'} 坏组[{name}] 守卫落账"
              f"{len(g['effects'])}/{expect} 无去重{len(n['effects'])} "
              f"重复{g['duplicates']} 冲突{g['conflicts']}")
    for name, deliveries, expect in _clean_scenarios():
        g = run(deliveries, True)
        ok = (len(g["effects"]) == expect and g["duplicates"] == 0
              and g["conflicts"] == 0)
        clean_ok += ok
        print(f"{'OK ' if ok else 'FAIL'} 干净组[{name}] 落账"
              f"{len(g['effects'])}/{expect} 误拦{g['duplicates']+g['conflicts']}")
    # Restart durability: inbox survives process restart (file DB).
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "inbox.db")
        run([D("a")], True, path)
        g = run([D("a")], True, path)  # redelivery after restart
        ok = len(g["effects"]) == 1 and g["duplicates"] == 1
        print(f"{'OK ' if ok else 'FAIL'} 重启后重投仍去重（落账"
              f"{len(g['effects'])}，拦重复{g['duplicates']}）")
    print(f"验收：坏组 {bad_ok}/12，干净组 {clean_ok}/8")
    return bad_ok, clean_ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--acceptance", action="store_true")
    ap.add_argument("--audit", metavar="FILE",
                    help="JSON list of deliveries to audit")
    a = ap.parse_args()
    if a.audit:
        deliveries = json.load(open(a.audit))
        r = audit_deliveries(deliveries)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 1 if (r["duplicates"] or r["conflicts"]) else 0
    if a.acceptance:
        bad, clean = acceptance()
        return 0 if (bad, clean) == (12, 8) else 1
    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
