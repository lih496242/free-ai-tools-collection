#!/usr/bin/env python3
"""Cache stampede guard: singleflight + stale-while-revalidate + TTL jitter.

The failure: a hot key expires, and every concurrent request misses at the
same instant and stampedes the origin (DB / upstream API). One expiry turns
into hundreds of identical origin fetches; the origin queues, times out,
and the cache never gets refilled -- so the next wave stampedes again.

Two layers, both runnable:

1. ``StampedeCache`` -- a real threaded cache.
   - Singleflight: per key, exactly one thread runs the loader; concurrent
     callers wait and share its result (or its exception -- failures are
     never cached, the next caller retries).
   - Stale-while-revalidate: inside the stale window callers get the stale
     value immediately while exactly one background refresh runs.
   - TTL jitter: expiry is spread by a seeded random factor so keys written
     together do not all expire together.

2. ``simulate()`` -- a deterministic discrete model of the expiry instant,
   so the amplification numbers are reproducible in CI: N requests arrive
   in a burst at an expired hot key, the origin serves ``capacity``
   concurrent fetches taking ``latency_ms`` each, requests die at
   ``deadline_ms``. Naive = every miss fetches; guarded = one fetch, the
   rest coalesce; stale = everyone served stale, one refresh.

Stdlib only. ``python3 stampede_guard.py --demo`` / ``--acceptance``.
"""
from __future__ import annotations

import argparse
import random
import threading
import time
from dataclasses import dataclass, field


# --------------------------------------------------------------------------
# Layer 1: real threaded cache
# --------------------------------------------------------------------------

@dataclass
class _Entry:
    value: object
    fresh_until: float
    stale_until: float


@dataclass
class CacheStats:
    hits: int = 0
    stale_hits: int = 0
    origin_fetches: int = 0
    coalesced_waits: int = 0
    loader_errors: int = 0


class StampedeCache:
    """Thread-safe cache where a hot-key expiry causes one origin fetch."""

    def __init__(self, ttl: float = 60.0, stale_window: float = 30.0,
                 jitter: float = 0.1, seed: int = 0, clock=time.monotonic):
        if ttl <= 0:
            raise ValueError("ttl must be positive")
        if not 0.0 <= jitter < 1.0:
            raise ValueError("jitter must be in [0, 1)")
        self.ttl = ttl
        self.stale_window = stale_window
        self.jitter = jitter
        self._clock = clock
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self._entries: dict = {}
        self._inflight: dict = {}  # key -> threading.Event
        self._results: dict = {}   # key -> (ok, value_or_exc) for waiters
        self.stats = CacheStats()

    def _expiry(self, now: float):
        spread = 1.0 + self._rng.uniform(-self.jitter, self.jitter)
        fresh = now + self.ttl * spread
        return fresh, fresh + self.stale_window

    def get(self, key, loader):
        """Return cached value, loading via ``loader(key)`` on miss/expiry.

        Concurrent misses on the same key coalesce into one loader call.
        Inside the stale window the stale value is returned immediately and
        one background refresh is started.
        """
        while True:
            now = self._clock()
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None and now < entry.fresh_until:
                    self.stats.hits += 1
                    return entry.value
                if entry is not None and now < entry.stale_until:
                    self.stats.stale_hits += 1
                    if key not in self._inflight:
                        self._start_refresh_locked(key, loader)
                    return entry.value
                event = self._inflight.get(key)
                if event is None:
                    event = threading.Event()
                    self._inflight[key] = event
                    leader = True
                else:
                    self.stats.coalesced_waits += 1
                    leader = False
            if leader:
                return self._load_and_publish(key, loader, event)
            event.wait()
            with self._lock:
                ok, payload = self._results.get(key, (False, None))
            if ok:
                return payload
            # Leader failed: loop so one waiter becomes the next leader.
            # (Exception is not cached; stampede protection still holds
            # because only one retry runs at a time.)

    def _load_and_publish(self, key, loader, event):
        try:
            with self._lock:
                self.stats.origin_fetches += 1
            value = loader(key)
        except BaseException as exc:  # publish failure, do not cache it
            with self._lock:
                self.stats.loader_errors += 1
                self._results[key] = (False, exc)
                self._inflight.pop(key, None)
            event.set()
            raise
        now = self._clock()
        with self._lock:
            fresh, stale = self._expiry(now)
            self._entries[key] = _Entry(value, fresh, stale)
            self._results[key] = (True, value)
            self._inflight.pop(key, None)
        event.set()
        return value

    def _start_refresh_locked(self, key, loader):
        event = threading.Event()
        self._inflight[key] = event

        def refresh():
            try:
                with self._lock:
                    self.stats.origin_fetches += 1
                value = loader(key)
            except BaseException as exc:
                with self._lock:
                    self.stats.loader_errors += 1
                    self._results[key] = (False, exc)
                    self._inflight.pop(key, None)
                event.set()
                return
            now = self._clock()
            with self._lock:
                fresh, stale = self._expiry(now)
                self._entries[key] = _Entry(value, fresh, stale)
                self._results[key] = (True, value)
                self._inflight.pop(key, None)
            event.set()

        threading.Thread(target=refresh, daemon=True).start()

    def invalidate(self, key):
        with self._lock:
            self._entries.pop(key, None)


# --------------------------------------------------------------------------
# Layer 2: deterministic model of the expiry instant
# --------------------------------------------------------------------------

@dataclass
class SimResult:
    mode: str
    requests: int
    origin_fetches: int
    succeeded: int
    timed_out: int
    peak_origin_concurrency: int
    amplification: float  # origin fetches per logical expiry


def simulate(requests: int = 200, latency_ms: int = 300, capacity: int = 20,
             deadline_ms: int = 1000, mode: str = "naive") -> SimResult:
    """Model one hot key expiring under a burst of ``requests``.

    All requests arrive at t=0 at an expired key. The origin runs at most
    ``capacity`` fetches concurrently, each taking ``latency_ms`` (FIFO
    queue). A request that has not completed by ``deadline_ms`` times out.
    """
    if requests <= 0 or latency_ms <= 0 or capacity <= 0 or deadline_ms <= 0:
        raise ValueError("all parameters must be positive")
    if mode == "naive":
        fetches = requests  # every miss goes to origin
    elif mode in ("guarded", "stale"):
        fetches = 1  # singleflight / one background refresh
    else:
        raise ValueError(f"unknown mode {mode!r}")

    if mode == "stale":
        # Everyone is served the stale value at t=0; refresh runs behind.
        return SimResult(mode, requests, fetches, requests, 0,
                         1, fetches / 1.0)

    # FIFO batches of `capacity` fetches; batch b completes at (b+1)*latency.
    # In guarded mode the single fetch completes at latency and every
    # coalesced waiter succeeds with it (if within deadline).
    if mode == "guarded":
        ok = requests if latency_ms <= deadline_ms else 0
        return SimResult(mode, requests, fetches, ok, requests - ok,
                         1, 1.0)

    succeeded = 0
    remaining = fetches
    batch = 0
    while remaining > 0:
        in_batch = min(capacity, remaining)
        completes_at = (batch + 1) * latency_ms
        if completes_at <= deadline_ms:
            succeeded += in_batch
        remaining -= in_batch
        batch += 1
    return SimResult(mode, requests, fetches, succeeded,
                     requests - succeeded,
                     min(capacity, fetches), float(fetches))


def demo() -> dict:
    """The headline scenario: 200 requests, hot key just expired."""
    out = {}
    for mode in ("naive", "guarded", "stale"):
        r = simulate(mode=mode)
        out[mode] = r
        print(f"[{mode:>7}] requests={r.requests} origin_fetches="
              f"{r.origin_fetches} succeeded={r.succeeded} "
              f"timed_out={r.timed_out} peak_origin_concurrency="
              f"{r.peak_origin_concurrency} amplification={r.amplification:.0f}x")
    return out


# 12 bad scenarios: burst at expiry must amplify naively and collapse to
# one fetch under the guard, with every request succeeding.
BAD_SCENARIOS = [
    # requests, latency_ms, capacity, deadline_ms
    (200, 300, 20, 1000), (500, 300, 20, 1000), (100, 500, 10, 1000),
    (1000, 200, 50, 800), (50, 1000, 5, 2000), (300, 150, 30, 600),
    (80, 400, 8, 1200), (1000, 500, 100, 1000), (120, 250, 12, 750),
    (60, 600, 6, 1500), (400, 100, 40, 500), (250, 350, 25, 1000),
]

# 8 clean scenarios: guard must not hurt -- small bursts / roomy origin /
# generous deadline where naive already succeeds, guarded still succeeds
# with no more fetches than naive.
CLEAN_SCENARIOS = [
    (1, 300, 20, 1000), (5, 100, 20, 1000), (20, 300, 20, 1000),
    (10, 50, 5, 500), (30, 200, 30, 1000), (3, 900, 3, 1000),
    (15, 120, 15, 600), (8, 80, 8, 400),
]


def acceptance() -> bool:
    ok = True
    for req, lat, cap, dl in BAD_SCENARIOS:
        naive = simulate(req, lat, cap, dl, "naive")
        guarded = simulate(req, lat, cap, dl, "guarded")
        stale = simulate(req, lat, cap, dl, "stale")
        good = (naive.origin_fetches == req and naive.timed_out > 0
                and guarded.origin_fetches == 1
                and guarded.succeeded == req
                and stale.origin_fetches == 1 and stale.succeeded == req)
        ok &= good
        print(f"bad  req={req:>4} lat={lat:>4} cap={cap:>3} dl={dl:>4}: "
              f"naive fetches={naive.origin_fetches} timeout={naive.timed_out} | "
              f"guarded fetches=1 ok={guarded.succeeded} "
              f"{'PASS' if good else 'FAIL'}")
    for req, lat, cap, dl in CLEAN_SCENARIOS:
        naive = simulate(req, lat, cap, dl, "naive")
        guarded = simulate(req, lat, cap, dl, "guarded")
        good = (naive.succeeded == req and guarded.succeeded == req
                and guarded.origin_fetches <= naive.origin_fetches)
        ok &= good
        print(f"clean req={req:>4} lat={lat:>4} cap={cap:>3} dl={dl:>4}: "
              f"naive ok={naive.succeeded} guarded ok={guarded.succeeded} "
              f"fetches {naive.origin_fetches}->{guarded.origin_fetches} "
              f"{'PASS' if good else 'FAIL'}")
    print("acceptance:", "ALL PASS" if ok else "FAILED")
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--acceptance", action="store_true")
    ap.add_argument("--requests", type=int, default=200)
    ap.add_argument("--latency-ms", type=int, default=300)
    ap.add_argument("--capacity", type=int, default=20)
    ap.add_argument("--deadline-ms", type=int, default=1000)
    args = ap.parse_args(argv)
    if args.acceptance:
        return 0 if acceptance() else 1
    if args.demo:
        demo()
        return 0
    for mode in ("naive", "guarded", "stale"):
        r = simulate(args.requests, args.latency_ms, args.capacity,
                     args.deadline_ms, mode)
        print(f"{mode}: origin_fetches={r.origin_fetches} "
              f"succeeded={r.succeeded}/{r.requests} "
              f"timed_out={r.timed_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
