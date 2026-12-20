#!/usr/bin/env python3
"""token-budget-guard: a pre-deduction budget gate for LLM API calls.

The failure this prevents: an agent loop / retry storm / leaked key burns
through a day's (or a month's) API budget overnight, and you find out from
the invoice. Checking spend *after* each call is too late when 50 requests
are in flight at once -- they all read "under budget" and all go through.

So this gate works like a hotel credit-card hold:

  1. reserve()  BEFORE the call: estimate the worst-case cost
     (input tokens + max_output tokens at the model's price) and hold it
     against the project's daily budget. If settled + held + estimate
     would exceed the budget, the call is rejected before it costs a cent.
  2. settle()   AFTER the call: charge the actual usage, refund the rest
     of the hold. Settling twice is a no-op (idempotent).
  3. release()  if the call never happened (validation error, cancelled).
  4. sweep_expired() frees holds whose caller died mid-flight (TTL).

Money is integer micro-USD everywhere -- no float drift in the ledger.
Concurrency: every mutation runs under BEGIN IMMEDIATE, so N threads
racing to reserve can never collectively hold more than the budget.

Pure Python standard library, SQLite ledger, zero dependencies.

CLI:
  python3 token_budget_guard.py simulate
  python3 token_budget_guard.py --db ledger.db set-budget myapp 5.00
  python3 token_budget_guard.py --db ledger.db report myapp
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date

# USD per 1M tokens (input, output). Override per deployment -- prices move.
DEFAULT_PRICES = {
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "claude-sonnet": (3.00, 15.00),
    "claude-haiku": (0.80, 4.00),
    "deepseek-chat": (0.27, 1.10),
    "gemini-flash": (0.30, 2.50),
}

MICRO = 1_000_000


def cost_micro(model: str, input_tokens: int, output_tokens: int,
               prices: dict | None = None) -> int:
    """Exact cost in micro-USD, rounded up (never undercharge the ledger)."""
    table = prices or DEFAULT_PRICES
    if model not in table:
        raise KeyError(f"unknown model {model!r}; add it to the price table")
    in_price, out_price = table[model]  # USD per 1M tokens
    # tokens * USD-per-1M == micro-USD exactly; keep it integer via cents*10^4
    in_micro = input_tokens * round(in_price * 1_000_000) // 1_000_000
    out_micro = output_tokens * round(out_price * 1_000_000) // 1_000_000
    # round each leg up by <1 micro when the division was not exact
    if (input_tokens * round(in_price * 1_000_000)) % 1_000_000:
        in_micro += 1
    if (output_tokens * round(out_price * 1_000_000)) % 1_000_000:
        out_micro += 1
    return in_micro + out_micro


class BudgetExceeded(Exception):
    def __init__(self, project: str, day: str, budget_micro: int,
                 committed_micro: int, estimate_micro: int):
        self.project, self.day = project, day
        self.budget_micro = budget_micro
        self.committed_micro = committed_micro
        self.estimate_micro = estimate_micro
        super().__init__(
            f"{project} {day}: budget ${budget_micro/MICRO:.4f}, already "
            f"committed ${committed_micro/MICRO:.4f}, this call needs up to "
            f"${estimate_micro/MICRO:.4f} -- rejected before spending")


@dataclass
class Reservation:
    id: str
    project: str
    day: str
    model: str
    reserved_micro: int


@dataclass
class Settlement:
    id: str
    actual_micro: int
    refunded_micro: int
    overage_micro: int  # actual exceeded the hold (output ran past max)


class BudgetGuard:
    def __init__(self, db_path: str = ":memory:", prices: dict | None = None,
                 ttl_seconds: float = 600):
        self.prices = prices or dict(DEFAULT_PRICES)
        self.ttl = ttl_seconds
        # one connection per thread: sharing a single connection across
        # threads interleaves BEGIN/COMMIT and silently merges transactions
        # (caught by the 40-thread race test -- blocked counts vanished)
        self._local = threading.local()
        self._db_path = (f"file:budget-guard-{uuid.uuid4().hex}?mode=memory&cache=shared"
                         if db_path == ":memory:" else db_path)
        self._anchor = self._new_conn()  # keeps shared-memory DB alive
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS budgets(
                project TEXT, day TEXT, budget_micro INTEGER,
                PRIMARY KEY(project, day));
            CREATE TABLE IF NOT EXISTS reservations(
                id TEXT PRIMARY KEY, project TEXT, day TEXT, model TEXT,
                reserved_micro INTEGER, actual_micro INTEGER,
                status TEXT, created_at REAL, expires_at REAL);
            CREATE TABLE IF NOT EXISTS blocked(
                project TEXT, day TEXT, count INTEGER,
                PRIMARY KEY(project, day));
        """)

    def _new_conn(self):
        conn = sqlite3.connect(self._db_path, uri=self._db_path.startswith("file:"),
                               isolation_level=None, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @property
    def db(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._local.conn = self._new_conn()
        return conn

    # -- budget admin ------------------------------------------------------
    def set_budget(self, project: str, budget_usd: float,
                   day: str | None = None) -> None:
        day = day or date.today().isoformat()
        self.db.execute(
            "INSERT INTO budgets VALUES(?,?,?) ON CONFLICT(project,day) "
            "DO UPDATE SET budget_micro=excluded.budget_micro",
            (project, day, round(budget_usd * MICRO)))

    def _budget_micro(self, project: str, day: str) -> int:
        row = self.db.execute(
            "SELECT budget_micro FROM budgets WHERE project=? AND day=?",
            (project, day)).fetchone()
        if row is None:
            raise LookupError(f"no budget set for {project!r} on {day}; "
                              "refusing to guess a limit")
        return row["budget_micro"]

    def _committed_micro(self, project: str, day: str) -> int:
        row = self.db.execute("""
            SELECT COALESCE(SUM(CASE status
                       WHEN 'settled' THEN actual_micro
                       WHEN 'open' THEN reserved_micro ELSE 0 END),0) AS c
            FROM reservations WHERE project=? AND day=?""",
            (project, day)).fetchone()
        return row["c"]

    # -- the gate ----------------------------------------------------------
    def _reserve_once(self, project: str, model: str, input_tokens: int,
                max_output_tokens: int, day: str | None = None,
                now: float | None = None) -> Reservation:
        """Hold worst-case cost. Raises BudgetExceeded before any spend."""
        day = day or date.today().isoformat()
        now = time.time() if now is None else now
        estimate = cost_micro(model, input_tokens, max_output_tokens,
                              self.prices)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            budget = self._budget_micro(project, day)
            committed = self._committed_micro(project, day)
            if committed + estimate > budget:
                self.db.execute(
                    "INSERT INTO blocked VALUES(?,?,1) "
                    "ON CONFLICT(project,day) DO UPDATE SET count=count+1",
                    (project, day))
                self.db.execute("COMMIT")
                raise BudgetExceeded(project, day, budget, committed, estimate)
            rid = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO reservations VALUES(?,?,?,?,?,NULL,'open',?,?)",
                (rid, project, day, model, estimate, now, now + self.ttl))
            self.db.execute("COMMIT")
            return Reservation(rid, project, day, model, estimate)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def _settle_once(self, reservation_id: str, actual_input_tokens: int,
               actual_output_tokens: int) -> Settlement:
        """Charge actual usage, refund the rest of the hold. Idempotent."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT * FROM reservations WHERE id=?",
                                  (reservation_id,)).fetchone()
            if row is None:
                raise LookupError(f"unknown reservation {reservation_id}")
            if row["status"] == "settled":
                self.db.execute("COMMIT")
                return Settlement(reservation_id, row["actual_micro"],
                                  max(0, row["reserved_micro"]
                                      - row["actual_micro"]),
                                  max(0, row["actual_micro"]
                                      - row["reserved_micro"]))
            if row["status"] != "open":
                raise ValueError(
                    f"cannot settle a {row['status']} reservation")
            actual = cost_micro(row["model"], actual_input_tokens,
                                actual_output_tokens, self.prices)
            self.db.execute(
                "UPDATE reservations SET status='settled', actual_micro=? "
                "WHERE id=?", (actual, reservation_id))
            self.db.execute("COMMIT")
            return Settlement(reservation_id, actual,
                              max(0, row["reserved_micro"] - actual),
                              max(0, actual - row["reserved_micro"]))
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise


    def _with_lock_retry(self, fn, *args, **kwargs):
        # shared-cache in-memory DBs use table locks that ignore
        # busy_timeout; file DBs in WAL mode rarely hit this. Either way,
        # a lock conflict must retry, never leak to the caller as a
        # spurious failure (or worse, be mistaken for "budget exceeded").
        for attempt in range(100):
            try:
                return fn(*args, **kwargs)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 99:
                    raise
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                time.sleep(0.002 * (attempt + 1))

    def reserve(self, *args, **kwargs) -> Reservation:
        return self._with_lock_retry(self._reserve_once, *args, **kwargs)

    def settle(self, *args, **kwargs) -> Settlement:
        return self._with_lock_retry(self._settle_once, *args, **kwargs)

    def release(self, reservation_id: str) -> bool:
        """Free a hold for a call that never happened. True if it was open."""
        cur = self.db.execute(
            "UPDATE reservations SET status='released' "
            "WHERE id=? AND status='open'", (reservation_id,))
        return cur.rowcount == 1

    def sweep_expired(self, now: float | None = None) -> int:
        """Free holds whose caller died mid-flight. Returns count freed."""
        now = time.time() if now is None else now
        cur = self.db.execute(
            "UPDATE reservations SET status='expired' "
            "WHERE status='open' AND expires_at<?", (now,))
        return cur.rowcount

    # -- reporting ---------------------------------------------------------
    def report(self, project: str, day: str | None = None) -> dict:
        day = day or date.today().isoformat()
        budget = self._budget_micro(project, day)
        row = self.db.execute("""
            SELECT
              COALESCE(SUM(CASE WHEN status='settled'
                                THEN actual_micro END),0) AS spent,
              COALESCE(SUM(CASE WHEN status='open'
                                THEN reserved_micro END),0) AS held,
              SUM(status='settled') AS settled_calls,
              SUM(status='open') AS open_calls
            FROM reservations WHERE project=? AND day=?""",
            (project, day)).fetchone()
        brow = self.db.execute(
            "SELECT count FROM blocked WHERE project=? AND day=?",
            (project, day)).fetchone()
        spent, held = row["spent"], row["held"]
        return {
            "project": project, "day": day,
            "budget_usd": budget / MICRO,
            "spent_usd": spent / MICRO,
            "held_usd": held / MICRO,
            "remaining_usd": (budget - spent - held) / MICRO,
            "settled_calls": row["settled_calls"] or 0,
            "open_calls": row["open_calls"] or 0,
            "blocked_calls": brow["count"] if brow else 0,
        }


def simulate() -> None:
    """A runaway agent loop vs. a $1.00 daily budget, then the same loop
    with no gate for contrast."""
    guard = BudgetGuard()
    guard.set_budget("support-bot", 1.00)
    allowed = blocked = 0
    print("scenario: agent loop gone wrong, 500 calls attempted, "
          "budget $1.00/day, model claude-sonnet")
    for i in range(500):
        try:
            r = guard.reserve("support-bot", "claude-sonnet",
                              input_tokens=4000, max_output_tokens=1000)
        except BudgetExceeded:
            blocked += 1
            continue
        # actual usage comes in under the worst case, as usual
        guard.settle(r.id, actual_input_tokens=4000, actual_output_tokens=600)
        allowed += 1
    rep = guard.report("support-bot")
    print(f"with gate:    {allowed} calls ran, {blocked} rejected BEFORE "
          f"spending, spent ${rep['spent_usd']:.4f} of ${rep['budget_usd']:.2f}")
    per_call = cost_micro("claude-sonnet", 4000, 600) / MICRO
    print(f"without gate: 500 calls x ${per_call:.4f} = "
          f"${500 * per_call:.2f} on the invoice, discovered tomorrow")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--db", default="budget-ledger.db")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("simulate")
    sb = sub.add_parser("set-budget"); sb.add_argument("project")
    sb.add_argument("usd", type=float)
    rp = sub.add_parser("report"); rp.add_argument("project")
    args = p.parse_args(argv)
    if args.cmd == "simulate":
        simulate()
        return 0
    guard = BudgetGuard(args.db)
    if args.cmd == "set-budget":
        guard.set_budget(args.project, args.usd)
        print(f"{args.project}: daily budget ${args.usd:.2f} "
              f"({date.today().isoformat()})")
    elif args.cmd == "report":
        for k, v in guard.report(args.project).items():
            print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
