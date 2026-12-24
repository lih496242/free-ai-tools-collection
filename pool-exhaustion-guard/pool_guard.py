#!/usr/bin/env python3
"""Connection-pool exhaustion guard: bulkhead isolation per tenant.

One slow upstream/tenant can occupy every connection in a shared pool;
everyone else queues behind it and times out even though their own
upstream is healthy. The guard is a bulkhead: cap how many connections
any single tenant may hold, so a reserve always remains for the rest,
plus a bounded acquire timeout so waiting fails fast instead of
piling up past the request deadline.

Two layers:
- BulkheadPool: real threaded pool (condition variable, per-tenant cap,
  acquire timeout, stats). Drop-in around a real connection checkout.
- simulate(): deterministic discrete-event model of the same policy,
  for sizing pool/cap/reserve before shipping and for the demo page.
  It is a model, not a load test; numbers are exact for its inputs.

- audit_config(): static check of a pool config dict; exit code 1 in
  CLI mode when findings exist, so it can gate CI.

Stdlib only.
"""
import argparse
import json
import sys
import threading
import time
from contextlib import contextmanager


class PoolTimeout(Exception):
    pass


class BulkheadPool:
    """Threaded connection pool with a per-tenant cap (bulkhead).

    total:          pool size (connections).
    per_tenant_cap: max connections one tenant may hold at once.
                    Must be < total, otherwise there is no reserve.
    acquire_timeout: default seconds to wait for a connection.
    """

    def __init__(self, total, per_tenant_cap, acquire_timeout=1.0):
        if total < 1:
            raise ValueError("total must be >= 1")
        if per_tenant_cap < 1:
            raise ValueError("per_tenant_cap must be >= 1")
        if per_tenant_cap >= total:
            raise ValueError(
                "per_tenant_cap must be < total, otherwise one tenant "
                "can still take the whole pool (no reserve)")
        if acquire_timeout is not None and acquire_timeout <= 0:
            raise ValueError("acquire_timeout must be > 0")
        self.total = total
        self.per_tenant_cap = per_tenant_cap
        self.acquire_timeout = acquire_timeout
        self._cond = threading.Condition()
        self._in_use = 0
        self._by_tenant = {}
        self.stats = {"acquired": 0, "timeouts": 0, "peak_in_use": 0}

    @property
    def reserve(self):
        return self.total - self.per_tenant_cap

    def _can_take(self, tenant):
        return (self._in_use < self.total
                and self._by_tenant.get(tenant, 0) < self.per_tenant_cap)

    def acquire(self, tenant, timeout=None):
        """Take a connection for tenant. Returns True, or False on timeout."""
        if timeout is None:
            timeout = self.acquire_timeout
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while not self._can_take(tenant):
                if deadline is None:
                    self._cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.stats["timeouts"] += 1
                    return False
                self._cond.wait(remaining)
            self._in_use += 1
            self._by_tenant[tenant] = self._by_tenant.get(tenant, 0) + 1
            self.stats["acquired"] += 1
            self.stats["peak_in_use"] = max(self.stats["peak_in_use"],
                                            self._in_use)
            return True

    def release(self, tenant):
        with self._cond:
            if self._by_tenant.get(tenant, 0) <= 0:
                raise ValueError(f"tenant {tenant!r} holds no connection")
            self._by_tenant[tenant] -= 1
            self._in_use -= 1
            self._cond.notify_all()

    @contextmanager
    def lease(self, tenant, timeout=None):
        if not self.acquire(tenant, timeout):
            raise PoolTimeout(f"no connection for tenant {tenant!r}")
        try:
            yield self
        finally:
            self.release(tenant)

    def in_use(self, tenant=None):
        with self._cond:
            if tenant is None:
                return self._in_use
            return self._by_tenant.get(tenant, 0)


def simulate(requests, pool_size, per_tenant_cap=None):
    """Deterministic discrete-event simulation.

    requests: list of dicts {tenant, arrival_ms, service_ms, deadline_ms}
    in arrival order (queue order for equal arrivals). deadline_ms is
    relative to arrival; a request succeeds iff it finishes by then.
    per_tenant_cap=None models the naive shared pool (no bulkhead).
    With a cap, a queued request whose tenant is at cap is skipped so
    other tenants can use the reserve (that is the point of bulkheads).

    Returns per-tenant and total succeeded/timed_out/max_wait_ms.
    """
    if pool_size < 1:
        raise ValueError("pool_size must be >= 1")
    if per_tenant_cap is not None and not (1 <= per_tenant_cap < pool_size):
        raise ValueError("per_tenant_cap must be >= 1 and < pool_size")
    pending = sorted(enumerate(requests),
                     key=lambda p: (p[1]["arrival_ms"], p[0]))
    queue = []          # (seq, request) arrived, waiting
    running = []        # (finish_ms, tenant)
    by_tenant_running = {}
    result = {}
    now = 0
    idx = 0

    def record(req, wait_ms, finish_ms):
        t = result.setdefault(req["tenant"],
                              {"succeeded": 0, "timed_out": 0,
                               "max_wait_ms": 0})
        t["max_wait_ms"] = max(t["max_wait_ms"], wait_ms)
        if finish_ms <= req["arrival_ms"] + req["deadline_ms"]:
            t["succeeded"] += 1
        else:
            t["timed_out"] += 1

    while idx < len(pending) or queue or running:
        # advance clock to next event
        next_times = []
        if idx < len(pending):
            next_times.append(pending[idx][1]["arrival_ms"])
        if running:
            next_times.append(min(f for f, _ in running))
        if next_times:
            now = max(now, min(next_times)) if queue or running else min(next_times)
        # finish everything done by now
        still = []
        for finish, tenant in running:
            if finish <= now:
                by_tenant_running[tenant] -= 1
            else:
                still.append((finish, tenant))
        running = still
        # arrivals
        while idx < len(pending) and pending[idx][1]["arrival_ms"] <= now:
            queue.append(pending[idx])
            idx += 1
        # start what fits, scanning past cap-blocked tenants
        started = True
        while started:
            started = False
            for item in list(queue):
                _, req = item
                if len(running) >= pool_size:
                    break
                if (per_tenant_cap is not None
                        and by_tenant_running.get(req["tenant"], 0)
                        >= per_tenant_cap):
                    continue
                queue.remove(item)
                finish = now + req["service_ms"]
                running.append((finish, req["tenant"]))
                by_tenant_running[req["tenant"]] = \
                    by_tenant_running.get(req["tenant"], 0) + 1
                record(req, now - req["arrival_ms"], finish)
                started = True
        if queue and not running and idx >= len(pending):
            # cannot happen with cap < pool and >=1 tenant, but never hang
            raise RuntimeError("simulation deadlock")

    total = {"succeeded": sum(t["succeeded"] for t in result.values()),
             "timed_out": sum(t["timed_out"] for t in result.values())}
    return {"by_tenant": result, "total": total}


def demo_requests(slow_count=30, normal_count=20):
    """Slow tenant arrives first, normal tenant right behind it."""
    reqs = [{"tenant": "slow", "arrival_ms": 0, "service_ms": 800,
             "deadline_ms": 1000} for _ in range(slow_count)]
    reqs += [{"tenant": "normal", "arrival_ms": 0, "service_ms": 50,
              "deadline_ms": 1000} for _ in range(normal_count)]
    return reqs


def audit_config(cfg):
    """Static findings for a pool config dict. [] means clean.

    Keys: pool_size, per_tenant_cap (optional), acquire_timeout_ms
    (optional), request_deadline_ms (optional), tenants (optional int).
    """
    findings = []

    def add(code, message):
        findings.append({"code": code, "message": message})

    pool = cfg.get("pool_size")
    if not isinstance(pool, int) or pool < 1:
        add("pool_size_missing", "pool_size missing or < 1")
        return findings
    cap = cfg.get("per_tenant_cap")
    if cap is None:
        add("no_bulkhead",
            "no per_tenant_cap: one slow tenant can take the whole pool")
    elif cap >= pool:
        add("cap_covers_pool",
            f"per_tenant_cap {cap} >= pool_size {pool}: reserve is zero")
    elif cap < 1:
        add("cap_invalid", "per_tenant_cap must be >= 1")
    timeout = cfg.get("acquire_timeout_ms")
    if timeout is None:
        add("no_acquire_timeout",
            "no acquire_timeout_ms: waiters pile up past their deadline")
    elif timeout <= 0:
        add("acquire_timeout_invalid", "acquire_timeout_ms must be > 0")
    deadline = cfg.get("request_deadline_ms")
    if timeout is not None and deadline is not None and timeout >= deadline:
        add("timeout_past_deadline",
            "acquire timeout >= request deadline: a request can spend "
            "its whole budget just waiting for a connection")
    tenants = cfg.get("tenants")
    if cap is not None and tenants and cap * tenants < pool:
        add("pool_unusable",
            "per_tenant_cap * tenants < pool_size: part of the pool "
            "can never be used")
    return findings


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--audit", metavar="FILE",
                    help="audit a pool config JSON file; exit 1 on findings")
    args = ap.parse_args(argv)
    if args.audit:
        with open(args.audit, encoding="utf-8") as fh:
            findings = audit_config(json.load(fh))
        for f in findings:
            print(f"[{f['code']}] {f['message']}")
        print("clean" if not findings else f"{len(findings)} finding(s)")
        return 1 if findings else 0
    reqs = demo_requests()
    for label, cap in (("naive shared pool", None),
                       ("bulkhead cap=7 (reserve 3)", 7)):
        r = simulate(reqs, pool_size=10, per_tenant_cap=cap)
        n = r["by_tenant"]["normal"]
        s = r["by_tenant"]["slow"]
        print(f"{label}: normal {n['succeeded']}/20 ok "
              f"(max wait {n['max_wait_ms']}ms), slow {s['succeeded']}/30 ok, "
              f"total {r['total']['succeeded']}/50")
    return 0


if __name__ == "__main__":
    sys.exit(main())
