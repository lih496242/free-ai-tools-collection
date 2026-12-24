import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from pool_guard import (BulkheadPool, PoolTimeout, audit_config,
                        demo_requests, simulate)


class SimulateTest(unittest.TestCase):
    def test_naive_slow_tenant_starves_normal(self):
        r = simulate(demo_requests(), pool_size=10)
        self.assertEqual(r["by_tenant"]["normal"]["succeeded"], 0)
        self.assertEqual(r["by_tenant"]["normal"]["max_wait_ms"], 2450)
        self.assertEqual(r["total"]["succeeded"], 10)

    def test_bulkhead_reserve_saves_normal(self):
        r = simulate(demo_requests(), pool_size=10, per_tenant_cap=7)
        self.assertEqual(r["by_tenant"]["normal"]["succeeded"], 20)
        self.assertEqual(r["by_tenant"]["normal"]["max_wait_ms"], 300)
        self.assertEqual(r["total"]["succeeded"], 27)

    def test_bulkhead_cost_is_bounded(self):
        # slow tenant loses exactly the reserve slots in the first wave
        naive = simulate(demo_requests(), pool_size=10)
        guarded = simulate(demo_requests(), pool_size=10, per_tenant_cap=7)
        self.assertEqual(naive["by_tenant"]["slow"]["succeeded"]
                         - guarded["by_tenant"]["slow"]["succeeded"], 3)

    def test_clean_traffic_unharmed(self):
        reqs = [{"tenant": t, "arrival_ms": i * 10, "service_ms": 50,
                 "deadline_ms": 1000}
                for i, t in enumerate(["a", "b"] * 20)]
        for cap in (None, 7):
            r = simulate(reqs, pool_size=10, per_tenant_cap=cap)
            self.assertEqual(r["total"], {"succeeded": 40, "timed_out": 0})

    def test_bad_scenarios_normal_always_saved(self):
        # 12 bad shapes: varying pool, slow volume, slow service time
        cases = 0
        for pool in (5, 10, 20):
            for slow_mult, slow_ms in ((3, 800), (6, 500),
                                       (2, 1500), (10, 300)):
                slow_n = pool * slow_mult
                reqs = ([{"tenant": "slow", "arrival_ms": 0,
                          "service_ms": slow_ms, "deadline_ms": 1000}
                         for _ in range(slow_n)]
                        + [{"tenant": "normal", "arrival_ms": 0,
                            "service_ms": 50, "deadline_ms": 1000}
                           for _ in range(20)])
                cap = pool - max(1, pool // 3)
                naive = simulate(reqs, pool_size=pool)
                guarded = simulate(reqs, pool_size=pool, per_tenant_cap=cap)
                self.assertGreater(
                    guarded["by_tenant"]["normal"]["succeeded"],
                    naive["by_tenant"]["normal"]["succeeded"],
                    f"pool={pool} slow={slow_n}x{slow_ms}ms")
                cases += 1
        self.assertEqual(cases, 12)

    def test_cap_must_leave_reserve(self):
        with self.assertRaises(ValueError):
            simulate(demo_requests(), pool_size=10, per_tenant_cap=10)
        with self.assertRaises(ValueError):
            simulate(demo_requests(), pool_size=10, per_tenant_cap=0)


class RealPoolTest(unittest.TestCase):
    def test_cap_validation(self):
        with self.assertRaises(ValueError):
            BulkheadPool(total=10, per_tenant_cap=10)
        with self.assertRaises(ValueError):
            BulkheadPool(total=0, per_tenant_cap=1)

    def test_slow_tenant_cannot_starve_normal_threads(self):
        pool = BulkheadPool(total=6, per_tenant_cap=4, acquire_timeout=2.0)
        held = threading.Barrier(5)
        release = threading.Event()

        def slow_worker():
            ok = pool.acquire("slow", timeout=0.3)
            held.wait()
            if ok:
                release.wait(2)
                pool.release("slow")

        threads = [threading.Thread(target=slow_worker) for _ in range(4)]
        for t in threads:
            t.start()
        held.wait()  # 4 slow holders are in; pool still has reserve 2
        start = time.monotonic()
        self.assertTrue(pool.acquire("normal", timeout=0.5))
        self.assertLess(time.monotonic() - start, 0.5)
        # a 5th slow request is cap-blocked even though slots are free
        self.assertFalse(pool.acquire("slow", timeout=0.2))
        pool.release("normal")
        release.set()
        for t in threads:
            t.join()
        self.assertEqual(pool.in_use(), 0)
        self.assertEqual(pool.stats["timeouts"], 1)

    def test_acquire_timeout_and_stats(self):
        pool = BulkheadPool(total=2, per_tenant_cap=1, acquire_timeout=0.1)
        self.assertTrue(pool.acquire("a"))
        self.assertFalse(pool.acquire("a"))       # at cap
        self.assertTrue(pool.acquire("b"))        # reserve works
        self.assertFalse(pool.acquire("c"))       # pool full
        self.assertEqual(pool.stats["acquired"], 2)
        self.assertEqual(pool.stats["timeouts"], 2)
        self.assertEqual(pool.stats["peak_in_use"], 2)

    def test_release_frees_and_double_release_raises(self):
        pool = BulkheadPool(total=2, per_tenant_cap=1)
        pool.acquire("a")
        pool.release("a")
        with self.assertRaises(ValueError):
            pool.release("a")
        self.assertTrue(pool.acquire("a", timeout=0.1))

    def test_lease_context_manager(self):
        pool = BulkheadPool(total=2, per_tenant_cap=1, acquire_timeout=0.1)
        with pool.lease("a"):
            self.assertEqual(pool.in_use("a"), 1)
            with self.assertRaises(PoolTimeout):
                with pool.lease("a"):
                    pass
        self.assertEqual(pool.in_use(), 0)

    def test_concurrent_mixed_tenants_all_finish(self):
        pool = BulkheadPool(total=8, per_tenant_cap=5, acquire_timeout=5.0)
        done = []

        def worker(tenant):
            with pool.lease(tenant):
                time.sleep(0.01)
                done.append(tenant)

        threads = [threading.Thread(target=worker,
                                     args=("slow" if i % 3 else "normal",))
                   for i in range(60)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(done), 60)
        self.assertEqual(pool.stats["timeouts"], 0)


class AuditTest(unittest.TestCase):
    def test_clean_config(self):
        self.assertEqual(audit_config({
            "pool_size": 10, "per_tenant_cap": 7,
            "acquire_timeout_ms": 200, "request_deadline_ms": 1000,
            "tenants": 4}), [])

    def test_no_bulkhead_flagged(self):
        codes = [f["code"] for f in audit_config(
            {"pool_size": 10, "acquire_timeout_ms": 200})]
        self.assertEqual(codes, ["no_bulkhead"])

    def test_cap_covers_pool_and_missing_timeout(self):
        codes = [f["code"] for f in audit_config(
            {"pool_size": 10, "per_tenant_cap": 10})]
        self.assertIn("cap_covers_pool", codes)
        self.assertIn("no_acquire_timeout", codes)

    def test_timeout_past_deadline_and_unusable_pool(self):
        codes = [f["code"] for f in audit_config({
            "pool_size": 10, "per_tenant_cap": 2,
            "acquire_timeout_ms": 1500, "request_deadline_ms": 1000,
            "tenants": 3})]
        self.assertIn("timeout_past_deadline", codes)
        self.assertIn("pool_unusable", codes)


if __name__ == "__main__":
    unittest.main()
