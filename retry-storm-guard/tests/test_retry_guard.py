import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from retry_guard import (CircuitBreaker, CircuitOpen, RetryPolicy,
                         call_with_guard, parse_retry_after, simulate)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, delay):
        self.slept.append(delay)
        self.now += delay


class TestPolicy(unittest.TestCase):
    def test_full_jitter_within_ceiling(self):
        p = RetryPolicy(base_delay=0.5, max_delay=30)
        rng = random.Random(1)
        for attempt in range(8):
            ceiling = min(30, 0.5 * 2 ** attempt)
            for _ in range(50):
                self.assertTrue(0 <= p.delay_for(attempt, None, rng) <= ceiling)

    def test_jitter_actually_spreads(self):
        # The whole point: 100 clients must not retry in lockstep.
        p = RetryPolicy(base_delay=4, max_delay=30)
        rng = random.Random(2)
        delays = {round(p.delay_for(2, None, rng), 3) for _ in range(100)}
        self.assertGreater(len(delays), 90)

    def test_retry_after_is_a_floor(self):
        p = RetryPolicy(base_delay=0.1, max_delay=1)
        rng = random.Random(3)
        for _ in range(50):
            self.assertGreaterEqual(p.delay_for(0, 5.0, rng), 5.0)

    def test_parse_retry_after(self):
        self.assertEqual(parse_retry_after({"Retry-After": "3"}), 3.0)
        self.assertEqual(parse_retry_after({"retry-after": " 1.5 "}), 1.5)
        self.assertIsNone(parse_retry_after({"Retry-After": "soon"}))
        self.assertIsNone(parse_retry_after({"Retry-After": "-2"}))
        self.assertIsNone(parse_retry_after({}))
        self.assertIsNone(parse_retry_after(None))

    def test_retryable_statuses(self):
        p = RetryPolicy()
        for s in (429, 500, 502, 503, 504, None):
            self.assertTrue(p.should_retry(s), s)
        for s in (200, 400, 401, 403, 404, 422):
            self.assertFalse(p.should_retry(s), s)


class TestBreaker(unittest.TestCase):
    def test_opens_after_threshold_and_fails_fast(self):
        b = CircuitBreaker(failure_threshold=3, cooldown=30)
        for i in range(3):
            b.before_call(float(i))
            b.on_failure(float(i))
        self.assertEqual(b.state, "open")
        with self.assertRaises(CircuitOpen):
            b.before_call(10.0)

    def test_half_open_single_probe_then_close(self):
        b = CircuitBreaker(failure_threshold=1, cooldown=30)
        b.on_failure(0.0)
        b.before_call(31.0)               # the one probe
        with self.assertRaises(CircuitOpen):
            b.before_call(31.0)           # second caller still blocked
        b.on_success()
        self.assertEqual(b.state, "closed")
        b.before_call(31.0)               # traffic flows again

    def test_probe_failure_reopens(self):
        b = CircuitBreaker(failure_threshold=1, cooldown=30)
        b.on_failure(0.0)
        b.before_call(31.0)
        b.on_failure(31.0)
        with self.assertRaises(CircuitOpen):
            b.before_call(40.0)
        b.before_call(62.0)               # next cooldown, next probe


class TestCallWithGuard(unittest.TestCase):
    def run_guard(self, script, policy=None, breaker=None):
        clock = FakeClock()
        calls = []

        def fn():
            calls.append(clock.now)
            item = script[min(len(calls) - 1, len(script) - 1)]
            if isinstance(item, Exception):
                raise item
            return item

        result = call_with_guard(fn, policy or RetryPolicy(),
                                 breaker, sleep=clock.sleep,
                                 clock=clock.clock, rng=random.Random(7))
        return result, calls, clock

    def test_recovers_after_503s(self):
        r, calls, _ = self.run_guard([(503, {}, None), (503, {}, None),
                                      (200, {}, "ok")])
        self.assertEqual((r.status, r.body, r.attempts), (200, "ok", 3))
        self.assertEqual(len(r.delays), 2)

    def test_400_never_retried(self):
        r, calls, clock = self.run_guard([(400, {}, "bad")])
        self.assertEqual((r.status, r.attempts), (400, 1))
        self.assertEqual(clock.slept, [])

    def test_transport_failure_retried(self):
        r, _, _ = self.run_guard([TimeoutError(), (200, {}, "ok")])
        self.assertEqual((r.status, r.attempts), (200, 2))

    def test_max_attempts_bounded(self):
        r, calls, _ = self.run_guard([(503, {}, None)],
                                     RetryPolicy(max_attempts=4))
        self.assertEqual((r.status, r.attempts, len(calls)), (503, 4, 4))

    def test_elapsed_budget_bounded(self):
        # Retry-After 60s each time, budget 90s: must stop, not sleep past.
        r, _, clock = self.run_guard(
            [(429, {"Retry-After": "60"}, None)],
            RetryPolicy(max_attempts=10, max_elapsed=90))
        self.assertEqual(r.status, 429)
        self.assertLessEqual(clock.now, 90)

    def test_retry_after_respected_in_call(self):
        _, _, clock = self.run_guard([(429, {"Retry-After": "5"}, None),
                                      (200, {}, "ok")])
        self.assertGreaterEqual(clock.slept[0], 5.0)

    def test_breaker_blocks_without_calling(self):
        breaker = CircuitBreaker(failure_threshold=2, cooldown=30)
        r, calls, _ = self.run_guard([(503, {}, None)],
                                     RetryPolicy(max_attempts=2), breaker)
        self.assertEqual(len(calls), 2)
        with self.assertRaises(CircuitOpen):
            self.run_guard([(200, {}, "ok")], breaker=breaker)

    def test_4xx_does_not_trip_breaker(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown=30)
        self.run_guard([(404, {}, None)], breaker=breaker)
        self.assertEqual(breaker.state, "closed")

    def test_429_counts_toward_breaker(self):
        # Saturated upstream: fleet must back off collectively.
        breaker = CircuitBreaker(failure_threshold=1, cooldown=30)
        self.run_guard([(429, {"Retry-After": "1"}, None)],
                       RetryPolicy(max_attempts=1), breaker)
        self.assertEqual(breaker.state, "open")


class TestSimulation(unittest.TestCase):
    def test_guarded_cuts_amplification(self):
        naive, guarded = simulate()
        # Naive fixed-interval retries burn all 60 attempts in lockstep
        # waves: most clients never get through. Guarded: all succeed.
        self.assertLess(naive.succeeded, 100)
        self.assertEqual(guarded.succeeded, 100)
        self.assertLess(guarded.total_requests, naive.total_requests / 3)
        self.assertLess(guarded.peak_rps, naive.peak_rps)

    def test_deterministic_same_seed(self):
        a = simulate(seed=99)
        b = simulate(seed=99)
        self.assertEqual([r.total_requests for r in a],
                         [r.total_requests for r in b])

    def test_no_outage_no_amplification(self):
        naive, guarded = simulate(outage=0.0, capacity_rps=1000)
        self.assertEqual(naive.total_requests, 100)
        self.assertEqual(guarded.total_requests, 100)


if __name__ == "__main__":
    unittest.main()
