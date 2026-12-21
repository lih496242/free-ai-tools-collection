#!/usr/bin/env python3
"""Retry-storm guard: backoff + full jitter + Retry-After + circuit breaker.

Pure Python standard library, zero dependencies.

The failure it prevents: an upstream blips for ten seconds, every client
retries on the same fixed schedule, and the synchronized retry wave keeps
it down for ten minutes -- while multiplying your request bill (and, for
LLM APIs, your token bill) several times over.

Three mechanisms, each testable in isolation:

1. ``RetryPolicy`` -- exponential backoff with *full jitter*
   (``sleep = uniform(0, min(cap, base * 2**attempt))``), honoring the
   server's ``Retry-After`` as a floor, retrying only retryable failures
   (429 / 5xx / timeout / connection error), bounded by max attempts and
   a total elapsed budget.  A 400 is never retried: it will fail the
   same way every time, only slower and more expensively.
2. ``CircuitBreaker`` -- after N consecutive failures the breaker opens
   and calls fail fast *without touching the network*; after a cooldown
   exactly one half-open probe is allowed through; probe success closes
   the breaker, probe failure re-opens it for another cooldown.
3. ``simulate()`` -- a deterministic discrete-event simulation (virtual
   clock, seeded RNG) of N clients hitting an upstream that is down for
   the first ``outage_seconds`` and then recovers with limited capacity.
   It compares a naive fixed-interval retry against the guarded policy
   on the same fault script: total requests (amplification), success
   rate, p95 latency, peak requests/second.  Same seed, same numbers --
   run it before and after changing a policy and diff the result.

``call_with_guard()`` wraps any callable returning ``(status, headers,
body)`` (or raising ``TimeoutError``/``ConnectionError``) so the policy
drops into existing code without an HTTP library dependency.
"""
from __future__ import annotations

import heapq
import math
import random
import time
from dataclasses import dataclass, field

RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def parse_retry_after(headers) -> float | None:
    """Seconds from a Retry-After header (delta-seconds form), else None.

    HTTP-date form is intentionally not guessed at: returning None falls
    back to computed backoff, which is safe.  Negative/garbage -> None.
    """
    if not headers:
        return None
    for key, value in dict(headers).items():
        if key.lower() == "retry-after":
            try:
                seconds = float(str(value).strip())
            except (TypeError, ValueError):
                return None
            return seconds if seconds >= 0 else None
    return None


@dataclass
class RetryPolicy:
    base_delay: float = 0.5        # seconds, first backoff ceiling
    max_delay: float = 30.0        # backoff ceiling cap
    max_attempts: int = 6          # total tries including the first
    max_elapsed: float = 120.0     # total budget incl. sleeps, seconds
    jitter: bool = True            # full jitter; off only for tests/debug

    def delay_for(self, attempt: int, retry_after: float | None,
                  rng: random.Random) -> float:
        """Sleep before retry number ``attempt`` (0 = first retry)."""
        ceiling = min(self.max_delay, self.base_delay * (2 ** attempt))
        delay = rng.uniform(0, ceiling) if self.jitter else ceiling
        if retry_after is not None:
            # The server told us when to come back; coming back sooner
            # is how a blip becomes a ban.  Retry-After is a floor.
            delay = max(delay, retry_after)
        return delay

    def should_retry(self, status: int | None) -> bool:
        """status None = transport failure (timeout / connection)."""
        return status is None or status in RETRYABLE_STATUSES


class CircuitOpen(Exception):
    """Raised instead of calling the network while the breaker is open."""

    def __init__(self, retry_in: float):
        super().__init__(f"circuit open, probe allowed in {retry_in:.1f}s")
        self.retry_in = retry_in


@dataclass
class CircuitBreaker:
    failure_threshold: int = 5     # consecutive failures to open
    cooldown: float = 30.0         # seconds open before one probe
    _failures: int = 0
    _opened_at: float | None = None
    _probe_in_flight: bool = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        return "half-open" if self._probe_in_flight else "open"

    def before_call(self, now: float) -> None:
        """Raise CircuitOpen if this call must not touch the network."""
        if self._opened_at is None:
            return
        elapsed = now - self._opened_at
        if elapsed < self.cooldown:
            raise CircuitOpen(self.cooldown - elapsed)
        if self._probe_in_flight:
            raise CircuitOpen(0.0)  # someone else is probing
        self._probe_in_flight = True

    def on_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._probe_in_flight = False

    def on_alive(self) -> None:
        """Upstream answered (429 / other 4xx): it is up, just busy or
        rejecting this request.  Closes a half-open probe instead of
        leaving it stuck in flight blocking everyone."""
        self.on_success()

    def on_failure(self, now: float) -> None:
        self._probe_in_flight = False
        self._failures += 1
        if self._opened_at is not None or self._failures >= self.failure_threshold:
            self._opened_at = now


@dataclass
class CallResult:
    status: int | None
    headers: dict
    body: object
    attempts: int
    delays: list = field(default_factory=list)


def call_with_guard(fn, policy: RetryPolicy | None = None,
                    breaker: CircuitBreaker | None = None,
                    sleep=time.sleep, clock=time.monotonic,
                    rng: random.Random | None = None) -> CallResult:
    """Call fn() -> (status, headers, body) under policy + breaker.

    Transport failures are fn raising TimeoutError/ConnectionError.
    The final result (success, non-retryable, or budget exhausted) is
    returned, never raised -- except CircuitOpen, which means the call
    was not attempted at all and the caller should serve a fallback.
    """
    policy = policy or RetryPolicy()
    rng = rng or random.Random()
    start = clock()
    delays: list[float] = []
    attempt = 0
    while True:
        if breaker is not None:
            breaker.before_call(clock())
        attempt += 1
        try:
            status, headers, body = fn()
        except (TimeoutError, ConnectionError):
            status, headers, body = None, {}, None
        ok = status is not None and 200 <= status < 300
        if breaker is not None:
            if ok:
                breaker.on_success()
            elif policy.should_retry(status):
                # 429 counts: a saturated upstream needs the fleet to
                # back off collectively, which is the breaker's job.
                # (Simulation: exempting 429 let every client flood on
                # each probe -- 307 requests, peak 100/s, vs 129 / 25/s.)
                breaker.on_failure(clock())
            else:
                # Non-retryable 4xx is the caller's bug, not upstream
                # health; it must not trip the breaker for everyone.
                breaker.on_alive()
        if ok or not policy.should_retry(status):
            return CallResult(status, headers, body, attempt, delays)
        if attempt >= policy.max_attempts:
            return CallResult(status, headers, body, attempt, delays)
        delay = policy.delay_for(attempt - 1, parse_retry_after(headers), rng)
        if clock() - start + delay > policy.max_elapsed:
            return CallResult(status, headers, body, attempt, delays)
        delays.append(delay)
        sleep(delay)


# --------------------------------------------------------------------------
# Deterministic fault-injection simulation (virtual clock, seeded).
# --------------------------------------------------------------------------

@dataclass
class SimResult:
    label: str
    clients: int
    total_requests: int
    succeeded: int
    failed: int
    p95_latency: float
    peak_rps: int
    recovered_at: float   # virtual time of last success (0 if none)

    @property
    def amplification(self) -> float:
        return self.total_requests / self.clients if self.clients else 0.0

    def line(self) -> str:
        return (f"{self.label:<28} requests={self.total_requests:>5} "
                f"(x{self.amplification:.1f} per client)  "
                f"success={self.succeeded}/{self.clients}  "
                f"p95={self.p95_latency:5.1f}s  peak={self.peak_rps}/s  "
                f"last-success t={self.recovered_at:.1f}s")


def _simulate(clients: int, outage: float, capacity_rps: int,
              retry_after: float, seed: int, guarded: bool) -> SimResult:
    """N clients start at t=0. Upstream: down until `outage` (503 +
    Retry-After), then serves at most `capacity_rps` per whole second;
    overflow gets 429 + Retry-After.  Naive = retry every 0.2s, up to
    60 attempts, no jitter, ignores Retry-After.  Guarded = policy +
    one shared breaker (as in one process serving many callers).
    """
    rng = random.Random(seed)
    policy = RetryPolicy(base_delay=0.5, max_delay=20.0, max_attempts=12,
                         max_elapsed=300.0)
    breaker = CircuitBreaker(failure_threshold=5, cooldown=retry_after)
    # events: (time, seq, client, attempt)
    events = [(0.0, i, i, 0) for i in range(clients)]
    heapq.heapify(events)
    seq = clients
    served_per_second: dict[int, int] = {}
    requests_per_second: dict[int, int] = {}
    latencies: list[float] = []
    total = succeeded = failed = 0
    last_success = 0.0

    while events:
        now, _, client, attempt = heapq.heappop(events)
        if guarded:
            try:
                breaker.before_call(now)
            except CircuitOpen as exc:
                # Fail fast locally, requeue after the cooldown (+jitter
                # so the whole fleet does not probe in the same instant).
                wait = max(exc.retry_in, 0.05) + rng.uniform(0, 1.0)
                heapq.heappush(events, (now + wait, seq, client, attempt))
                seq += 1
                continue
        total += 1
        bucket = int(now)
        requests_per_second[bucket] = requests_per_second.get(bucket, 0) + 1
        if now < outage:
            status = 503
        elif served_per_second.get(bucket, 0) < capacity_rps:
            served_per_second[bucket] = served_per_second.get(bucket, 0) + 1
            status = 200
        else:
            status = 429
        if status == 200:
            succeeded += 1
            latencies.append(now)
            last_success = max(last_success, now)
            if guarded:
                breaker.on_success()
            continue
        if guarded:
            breaker.on_failure(now)  # 429 included, see call_with_guard
            if attempt + 1 >= policy.max_attempts:
                failed += 1
                continue
            delay = policy.delay_for(attempt, retry_after, rng)
        else:
            if attempt + 1 >= 60:
                failed += 1
                continue
            delay = 0.2
        heapq.heappush(events, (now + delay, seq, client, attempt + 1))
        seq += 1

    latencies.sort()
    p95 = latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))] \
        if latencies else math.inf
    return SimResult(
        label="guarded (backoff+jitter+breaker)" if guarded else "naive (fixed 0.2s retry)",
        clients=clients, total_requests=total, succeeded=succeeded,
        failed=failed, p95_latency=p95,
        peak_rps=max(requests_per_second.values(), default=0),
        recovered_at=last_success)


def simulate(clients: int = 100, outage: float = 10.0,
             capacity_rps: int = 20, retry_after: float = 2.0,
             seed: int = 42) -> tuple[SimResult, SimResult]:
    """Same fault script, both policies. Returns (naive, guarded)."""
    naive = _simulate(clients, outage, capacity_rps, retry_after, seed, False)
    guarded = _simulate(clients, outage, capacity_rps, retry_after, seed, True)
    return naive, guarded


def main() -> None:
    print("scenario: 100 clients at t=0, upstream down 10s "
          "(503 + Retry-After: 2), then recovers at 20 req/s capacity")
    naive, guarded = simulate()
    print(naive.line())
    print(guarded.line())
    saved = naive.total_requests - guarded.total_requests
    print(f"guarded sent {saved} fewer requests "
          f"({saved / naive.total_requests:.0%} less) on the same fault; "
          f"every extra naive request is billable on a metered API.")


if __name__ == "__main__":
    main()
