import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from token_budget_guard import (BudgetExceeded, BudgetGuard, cost_micro)

DAY = "2026-12-21"


def guard(budget=1.00, project="app"):
    g = BudgetGuard()
    g.set_budget(project, budget, day=DAY)
    return g


class CostMath(unittest.TestCase):
    def test_exact_micro_math(self):
        # claude-sonnet $3/$15 per 1M: 4000 in + 1000 out
        # = 12000 + 15000 micro = $0.027 exactly
        self.assertEqual(cost_micro("claude-sonnet", 4000, 1000), 27000)

    def test_unknown_model_rejected(self):
        with self.assertRaises(KeyError):
            cost_micro("no-such-model", 1, 1)


class Gate(unittest.TestCase):
    def test_reserve_and_settle_refunds_hold(self):
        g = guard()
        r = g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        self.assertEqual(r.reserved_micro, 27000)
        s = g.settle(r.id, 4000, 600)  # actual $0.021
        self.assertEqual(s.actual_micro, 21000)
        self.assertEqual(s.refunded_micro, 6000)
        self.assertEqual(s.overage_micro, 0)
        rep = g.report("app", DAY)
        self.assertAlmostEqual(rep["spent_usd"], 0.021)
        self.assertAlmostEqual(rep["remaining_usd"], 1.00 - 0.021)

    def test_over_budget_rejected_before_spending(self):
        g = guard(budget=0.05)
        g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)   # holds .027
        with self.assertRaises(BudgetExceeded):                  # .027+.027>.05
            g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        rep = g.report("app", DAY)
        self.assertEqual(rep["blocked_calls"], 1)
        self.assertEqual(rep["spent_usd"], 0.0)  # nothing spent yet

    def test_open_holds_count_against_budget(self):
        # the whole point: in-flight calls must not all pass the check
        g = guard(budget=0.08)
        for _ in range(2):
            g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        with self.assertRaises(BudgetExceeded):
            g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)

    def test_settle_is_idempotent(self):
        g = guard()
        r = g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        first = g.settle(r.id, 4000, 600)
        second = g.settle(r.id, 4000, 600)
        self.assertEqual(first, second)
        self.assertAlmostEqual(g.report("app", DAY)["spent_usd"], 0.021)

    def test_settle_overage_is_charged_and_reported(self):
        g = guard(budget=0.03)
        r = g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        s = g.settle(r.id, 4000, 2000)  # output ran past max: $0.042
        self.assertEqual(s.actual_micro, 42000)
        self.assertEqual(s.overage_micro, 15000)
        # budget now exhausted: next call rejected
        with self.assertRaises(BudgetExceeded):
            g.reserve("app", "claude-sonnet", 100, 100, day=DAY)

    def test_release_frees_hold(self):
        g = guard(budget=0.03)
        r = g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        self.assertTrue(g.release(r.id))
        self.assertFalse(g.release(r.id))  # already released
        g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)  # fits again

    def test_expired_holds_are_swept(self):
        g = BudgetGuard(ttl_seconds=60)
        g.set_budget("app", 0.03, day=DAY)
        g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY, now=1000.0)
        self.assertEqual(g.sweep_expired(now=1030.0), 0)   # still within TTL
        self.assertEqual(g.sweep_expired(now=2000.0), 1)   # caller died
        g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY, now=2000.0)

    def test_no_budget_set_refuses_to_guess(self):
        g = BudgetGuard()
        with self.assertRaises(LookupError):
            g.reserve("unset", "claude-sonnet", 100, 100, day=DAY)

    def test_projects_and_days_are_isolated(self):
        g = guard(budget=0.03)
        g.set_budget("other", 0.03, day=DAY)
        g.set_budget("app", 0.03, day="2026-12-22")
        g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
        g.reserve("other", "claude-sonnet", 4000, 1000, day=DAY)
        g.reserve("app", "claude-sonnet", 4000, 1000, day="2026-12-22")

    def test_settle_unknown_or_released_rejected(self):
        g = guard()
        with self.assertRaises(LookupError):
            g.settle("nope", 1, 1)
        r = g.reserve("app", "claude-sonnet", 100, 100, day=DAY)
        g.release(r.id)
        with self.assertRaises(ValueError):
            g.settle(r.id, 100, 100)


class Concurrency(unittest.TestCase):
    def test_racing_reserves_never_exceed_budget(self):
        # budget fits exactly 5 holds of $0.027; 40 threads race
        g = guard(budget=0.027 * 5)
        results, lock = [], threading.Lock()

        def worker():
            try:
                g.reserve("app", "claude-sonnet", 4000, 1000, day=DAY)
                ok = True
            except BudgetExceeded:
                ok = False
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 5)
        rep = g.report("app", DAY)
        self.assertEqual(rep["blocked_calls"], 35)
        self.assertLessEqual(rep["held_usd"], rep["budget_usd"] + 1e-9)


class RunawayLoop(unittest.TestCase):
    def test_simulate_scenario_numbers(self):
        g = guard(budget=1.00, project="support-bot")
        allowed = blocked = 0
        for _ in range(500):
            try:
                r = g.reserve("support-bot", "claude-sonnet", 4000, 1000,
                              day=DAY)
            except BudgetExceeded:
                blocked += 1
                continue
            g.settle(r.id, 4000, 600)
            allowed += 1
        rep = g.report("support-bot", DAY)
        self.assertLessEqual(rep["spent_usd"], 1.00)
        self.assertEqual(allowed + blocked, 500)
        self.assertGreater(blocked, 400)  # gate stopped the loop early


if __name__ == "__main__":
    unittest.main()
