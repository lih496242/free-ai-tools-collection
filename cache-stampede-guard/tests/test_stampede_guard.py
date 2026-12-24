import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stampede_guard import StampedeCache, simulate, BAD_SCENARIOS, CLEAN_SCENARIOS


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TestSingleflight(unittest.TestCase):
    def test_64_threads_one_fetch(self):
        cache = StampedeCache(ttl=60)
        calls = []
        barrier = threading.Barrier(64)

        def loader(key):
            calls.append(key)
            time.sleep(0.05)
            return "hot-value"

        results = []

        def worker():
            barrier.wait()
            results.append(cache.get("hot", loader))

        threads = [threading.Thread(target=worker) for _ in range(64)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(calls, ["hot"])          # exactly one origin fetch
        self.assertEqual(results, ["hot-value"] * 64)
        self.assertEqual(cache.stats.origin_fetches, 1)
        self.assertGreater(cache.stats.coalesced_waits, 0)

    def test_fresh_hit_skips_loader(self):
        cache = StampedeCache(ttl=60)
        self.assertEqual(cache.get("k", lambda k: "v1"), "v1")
        self.assertEqual(cache.get("k", lambda k: "v2"), "v1")
        self.assertEqual(cache.stats.hits, 1)

    def test_expired_key_refetches_once_under_burst(self):
        clock = FakeClock()
        cache = StampedeCache(ttl=10, stale_window=0, jitter=0, clock=clock)
        self.assertEqual(cache.get("k", lambda k: "old"), "old")
        clock.now += 11  # expired, no stale window
        calls = []
        barrier = threading.Barrier(32)

        def loader(key):
            calls.append(key)
            time.sleep(0.03)
            return "new"

        results = []
        threads = [threading.Thread(
            target=lambda: (barrier.wait(), results.append(cache.get("k", loader))))
            for _ in range(32)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(results), {"new"})

    def test_loader_error_not_cached_and_waiters_retry(self):
        cache = StampedeCache(ttl=60)
        attempts = []

        def flaky(key):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("origin down")
            return "recovered"

        with self.assertRaises(RuntimeError):
            cache.get("k", flaky)
        self.assertEqual(cache.get("k", flaky), "recovered")
        self.assertEqual(cache.stats.loader_errors, 1)

    def test_concurrent_failure_only_one_loader_at_a_time(self):
        cache = StampedeCache(ttl=60)
        concurrent = [0]
        peak = [0]
        lock = threading.Lock()

        def failing(key):
            with lock:
                concurrent[0] += 1
                peak[0] = max(peak[0], concurrent[0])
            time.sleep(0.02)
            with lock:
                concurrent[0] -= 1
            raise RuntimeError("down")

        errors = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            try:
                cache.get("k", failing)
            except RuntimeError:
                errors.append(1)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak[0], 1)  # retries never stampede either
        self.assertTrue(errors)

    def test_different_keys_load_in_parallel(self):
        cache = StampedeCache(ttl=60)
        started = []
        both_started = threading.Event()

        def loader(key):
            started.append(key)
            if len(started) == 2:
                both_started.set()
            both_started.wait(timeout=2)
            return key.upper()

        results = {}
        threads = [threading.Thread(
            target=lambda k=k: results.__setitem__(k, cache.get(k, loader)))
            for k in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(results, {"a": "A", "b": "B"})

    def test_stale_served_immediately_one_refresh(self):
        clock = FakeClock()
        cache = StampedeCache(ttl=10, stale_window=30, jitter=0, clock=clock)
        self.assertEqual(cache.get("k", lambda k: "old"), "old")
        clock.now += 15  # stale window
        refresh_calls = []
        release = threading.Event()

        def slow_loader(key):
            refresh_calls.append(key)
            release.wait(timeout=2)
            return "new"

        # Many stale reads: all return old instantly, one refresh only.
        values = [cache.get("k", slow_loader) for _ in range(20)]
        self.assertEqual(set(values), {"old"})
        time.sleep(0.05)
        self.assertEqual(len(refresh_calls), 1)
        self.assertEqual(cache.stats.stale_hits, 20)
        release.set()
        time.sleep(0.05)
        self.assertEqual(cache.get("k", slow_loader), "new")

    def test_beyond_stale_window_blocks_for_fresh(self):
        clock = FakeClock()
        cache = StampedeCache(ttl=10, stale_window=5, jitter=0, clock=clock)
        cache.get("k", lambda k: "old")
        clock.now += 16
        self.assertEqual(cache.get("k", lambda k: "new"), "new")

    def test_jitter_spreads_expiry_deterministically(self):
        clock = FakeClock()
        cache = StampedeCache(ttl=100, jitter=0.2, seed=42, clock=clock)
        for i in range(50):
            cache.get(f"k{i}", lambda k: k)
        expiries = [e.fresh_until for e in cache._entries.values()]
        self.assertTrue(all(1000 + 80 <= x <= 1000 + 120 for x in expiries))
        self.assertGreater(len(set(expiries)), 40)  # not all same instant

    def test_invalidate_forces_refetch(self):
        cache = StampedeCache(ttl=60)
        cache.get("k", lambda k: "v1")
        cache.invalidate("k")
        self.assertEqual(cache.get("k", lambda k: "v2"), "v2")

    def test_invalid_params(self):
        with self.assertRaises(ValueError):
            StampedeCache(ttl=0)
        with self.assertRaises(ValueError):
            StampedeCache(jitter=1.0)


class TestSimulate(unittest.TestCase):
    def test_headline_numbers(self):
        naive = simulate(mode="naive")
        self.assertEqual(naive.origin_fetches, 200)
        self.assertEqual(naive.succeeded, 60)   # batches completing 300/600/900ms
        self.assertEqual(naive.timed_out, 140)
        guarded = simulate(mode="guarded")
        self.assertEqual(guarded.origin_fetches, 1)
        self.assertEqual(guarded.succeeded, 200)
        stale = simulate(mode="stale")
        self.assertEqual(stale.origin_fetches, 1)
        self.assertEqual(stale.succeeded, 200)

    def test_bad_scenarios_all_amplify_and_collapse(self):
        self.assertEqual(len(BAD_SCENARIOS), 12)
        for req, lat, cap, dl in BAD_SCENARIOS:
            naive = simulate(req, lat, cap, dl, "naive")
            guarded = simulate(req, lat, cap, dl, "guarded")
            self.assertEqual(naive.origin_fetches, req)
            self.assertGreater(naive.timed_out, 0)
            self.assertEqual(guarded.origin_fetches, 1)
            self.assertEqual(guarded.succeeded, req)

    def test_clean_scenarios_guard_does_not_hurt(self):
        self.assertEqual(len(CLEAN_SCENARIOS), 8)
        for req, lat, cap, dl in CLEAN_SCENARIOS:
            naive = simulate(req, lat, cap, dl, "naive")
            guarded = simulate(req, lat, cap, dl, "guarded")
            self.assertEqual(naive.succeeded, req)
            self.assertEqual(guarded.succeeded, req)
            self.assertLessEqual(guarded.origin_fetches, naive.origin_fetches)

    def test_guarded_still_times_out_if_origin_slower_than_deadline(self):
        r = simulate(50, 2000, 20, 1000, "guarded")
        self.assertEqual(r.succeeded, 0)
        self.assertEqual(r.origin_fetches, 1)  # no amplification even then
        s = simulate(50, 2000, 20, 1000, "stale")
        self.assertEqual(s.succeeded, 50)      # stale saves the burst

    def test_simulate_rejects_bad_params(self):
        with self.assertRaises(ValueError):
            simulate(requests=0)
        with self.assertRaises(ValueError):
            simulate(mode="magic")


if __name__ == "__main__":
    unittest.main()
