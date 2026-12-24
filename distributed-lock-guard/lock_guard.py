#!/usr/bin/env python3
"""Distributed-lock fencing guard.

The classic failure: worker A takes a lock with a TTL, then pauses
(GC stop-the-world, VM freeze, network stall) past the TTL. Worker B
legitimately takes the lock and writes. A wakes up still believing it
holds the lock and writes stale data over B's write.

A lock alone cannot stop A -- A never re-checks. The fix is a fencing
token: every acquisition gets a strictly increasing token, and the
*resource being written* remembers the highest token it has seen and
rejects any write carrying a smaller one. A's late write is refused
at the storage layer, where it cannot be skipped.

This module models that with a deterministic clock so the pause can
be replayed exactly, plus an audit mode for write logs.
"""
import argparse
import json
import sys


class LockService:
    """Issues locks with monotonically increasing fencing tokens."""

    def __init__(self):
        self._locks = {}      # resource -> {owner, token, expires_at}
        self._next_token = {}  # resource -> last issued token

    def acquire(self, resource, owner, ttl, now):
        """Return a fencing token, or None if a live lock is held."""
        cur = self._locks.get(resource)
        if cur and cur["expires_at"] > now and cur["owner"] != owner:
            return None
        token = self._next_token.get(resource, 0) + 1
        self._next_token[resource] = token
        self._locks[resource] = {
            "owner": owner, "token": token, "expires_at": now + ttl}
        return token

    def renew(self, resource, owner, token, ttl, now):
        """Extend a lock only if it is still yours and not yet expired."""
        cur = self._locks.get(resource)
        if not cur or cur["owner"] != owner or cur["token"] != token:
            return False
        if cur["expires_at"] <= now:
            return False  # already expired: someone may hold it now
        cur["expires_at"] = now + ttl
        return True

    def release(self, resource, owner, token):
        cur = self._locks.get(resource)
        if cur and cur["owner"] == owner and cur["token"] == token:
            del self._locks[resource]
            return True
        return False


class NaiveStore:
    """Accepts any write from whoever believes it holds the lock."""

    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self.writes = []

    def write(self, resource, token, value, writer=""):
        self.data[resource] = value
        self.writes.append({"resource": resource, "token": token,
                            "value": value, "writer": writer,
                            "accepted": True})
        return True


class FencedStore:
    """Rejects writes whose fencing token is below the highest seen."""

    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self._highest = {}   # resource -> highest token accepted
        self.writes = []

    def write(self, resource, token, value, writer=""):
        highest = self._highest.get(resource, 0)
        if token < highest:
            self.writes.append({"resource": resource, "token": token,
                                "value": value, "writer": writer,
                                "accepted": False,
                                "reason": f"stale token {token} < {highest}"})
            return False
        self._highest[resource] = max(highest, token)
        self.data[resource] = value
        self.writes.append({"resource": resource, "token": token,
                            "value": value, "writer": writer,
                            "accepted": True})
        return True


def simulate_pause(pause=10, ttl=5, store_cls=FencedStore):
    """A locks, pauses past TTL, B locks+writes, A wakes and writes stale.

    Inventory starts at 100. B sells 10 -> 90. A (stale snapshot) tries
    to write 99. Returns the trace and final value.
    """
    locks = LockService()
    store = store_cls({"inventory": 100})
    trace = []
    tok_a = locks.acquire("inventory", "worker-A", ttl=ttl, now=0)
    trace.append(f"t=0 A acquires lock, fencing token {tok_a}, TTL {ttl}s")
    trace.append(f"t=0 A pauses (GC/VM freeze) for {pause}s, snapshot=100")
    tok_b = locks.acquire("inventory", "worker-B", ttl=ttl, now=ttl + 1)
    trace.append(f"t={ttl + 1} A's lock expired, B acquires, token {tok_b}")
    ok_b = store.write("inventory", tok_b, 90, writer="worker-B")
    trace.append(f"t={ttl + 1} B writes inventory=90 accepted={ok_b}")
    ok_a = store.write("inventory", tok_a, 99, writer="worker-A")
    trace.append(f"t={pause} A wakes, writes stale inventory=99 "
                 f"accepted={ok_a}")
    return {"trace": trace, "final": store.data["inventory"],
            "stale_accepted": ok_a, "token_a": tok_a, "token_b": tok_b}


def audit_writes(events):
    """Check a write log for stale-token writes that were accepted.

    events: [{resource, token, accepted, writer?}]. A violation is an
    accepted write whose token is below the highest token already
    accepted for that resource. Returns list of violations.
    """
    highest = {}
    violations = []
    for i, e in enumerate(events):
        res, tok = e["resource"], e["token"]
        if e.get("accepted", True):
            if tok < highest.get(res, 0):
                violations.append({
                    "index": i, "resource": res, "token": tok,
                    "highest_seen": highest[res],
                    "writer": e.get("writer", "")})
            highest[res] = max(highest.get(res, 0), tok)
    return violations


def demo():
    print("== naive store (lock only, no fencing) ==")
    r = simulate_pause(store_cls=NaiveStore)
    print("\n".join(r["trace"]))
    print(f"final inventory={r['final']}  "
          f"{'🔴 B 的写入被旧工人覆盖' if r['stale_accepted'] else '🟢'}")
    print("\n== fenced store (token checked at storage) ==")
    r = simulate_pause(store_cls=FencedStore)
    print("\n".join(r["trace"]))
    print(f"final inventory={r['final']}  "
          f"{'🔴 stale write accepted' if r['stale_accepted'] else '🟢 旧 token 写入被存储层拒绝'}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--demo", action="store_true")
    p.add_argument("--audit", metavar="FILE",
                   help="JSON list of write events to audit")
    args = p.parse_args(argv)
    if args.audit:
        with open(args.audit, encoding="utf-8") as f:
            events = json.load(f)
        violations = audit_writes(events)
        if violations:
            for v in violations:
                print(f"🔴 event#{v['index']} {v['resource']} "
                      f"stale token {v['token']} accepted after "
                      f"token {v['highest_seen']} (writer={v['writer']})")
            return 1
        print("🟢 no stale-token write was accepted")
        return 0
    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
