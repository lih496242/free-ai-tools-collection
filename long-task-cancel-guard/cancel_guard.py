#!/usr/bin/env python3
"""Long-task cancellation guard.

"You clicked stop, why is it still charging you?"

A long task (AI generation, batch job) has three moments where a cancel
can land, and each one breaks differently if you only flip a UI flag:

1. queued      -- cancel before a worker picks it up. A naive worker
                  still runs it later and charges for work nobody wants.
2. executing   -- cancel mid-run. Without checkpoints the worker runs to
                  the end, writes the result and charges in full.
3. pre-commit  -- cancel after the work is done but before the result /
                  charge is committed. This is a race: whichever side
                  wins must win atomically, or the user sees "cancelled"
                  on screen and a charge on the bill.

The guard is a state machine in sqlite (stdlib only):

    queued -> running -> completed
      |          |
      +----------+--> cancelling -> cancelled

- cancel() is a compare-and-swap UPDATE, never a read-then-write.
- The worker checks the flag at every step checkpoint and aborts
  before doing more work.
- Commit is one transaction guarded by
  ``UPDATE jobs SET state='completed' WHERE state='running'
  AND cancel_requested=0`` -- if a cancel landed first, rowcount is 0,
  the whole transaction (result row + charge row) rolls back, and the
  lost race is written to the trace instead of being silently swallowed.
- Cancel after completion is reported honestly as ``already_completed``;
  it never pretends to roll back a charge that already happened.

The naive mode is the same worker with the flag ignored, so the demo and
the acceptance suite compare identical workloads.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass, field

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  steps_total INTEGER NOT NULL,
  price_cents INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS results(job_id TEXT PRIMARY KEY, payload TEXT);
CREATE TABLE IF NOT EXISTS charges(job_id TEXT PRIMARY KEY, amount_cents INTEGER);
CREATE TABLE IF NOT EXISTS trace(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, event TEXT, detail TEXT);
"""


@dataclass
class Outcome:
    job_id: str
    final_state: str
    steps_done: int = 0
    wrote_result: bool = False
    charged_cents: int = 0
    cancel_result: str = ""
    events: list = field(default_factory=list)


class Store:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def trace(self, job_id, event, detail=""):
        self.db.execute(
            "INSERT INTO trace(job_id,event,detail) VALUES(?,?,?)",
            (job_id, event, detail))

    def submit(self, job_id, steps_total=5, price_cents=4900):
        self.db.execute(
            "INSERT INTO jobs VALUES(?,?,?,?,?)",
            (job_id, "queued", 0, steps_total, price_cents))
        self.trace(job_id, "submitted", f"steps={steps_total} price={price_cents}")
        self.db.commit()

    def cancel(self, job_id):
        """CAS cancel. Returns what actually happened, never a guess."""
        cur = self.db.execute(
            "UPDATE jobs SET cancel_requested=1, state='cancelling' "
            "WHERE job_id=? AND state IN ('queued','running')", (job_id,))
        if cur.rowcount == 1:
            self.trace(job_id, "cancel_requested")
            self.db.commit()
            return "accepted"
        row = self.db.execute(
            "SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        self.db.commit()
        if row is None:
            return "unknown_job"
        if row[0] == "completed":
            self.trace(job_id, "cancel_too_late", "already completed")
            self.db.commit()
            return "already_completed"
        return "already_cancelling" if row[0] == "cancelling" else row[0]

    def state(self, job_id):
        row = self.db.execute(
            "SELECT state, cancel_requested FROM jobs WHERE job_id=?",
            (job_id,)).fetchone()
        return row if row else (None, 0)

    def totals(self):
        results = self.db.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        charged = self.db.execute(
            "SELECT COALESCE(SUM(amount_cents),0) FROM charges").fetchone()[0]
        return results, charged


def run_job(store, job_id, guarded=True, cancel_at=None):
    """Run one job. cancel_at: None, 'queued', step index int (cancel
    arrives just before that step's checkpoint), or 'pre_commit'."""
    out = Outcome(job_id=job_id, final_state="?")
    steps_total, price = store.db.execute(
        "SELECT steps_total, price_cents FROM jobs WHERE job_id=?",
        (job_id,)).fetchone()

    if cancel_at == "queued":
        out.cancel_result = store.cancel(job_id)

    # Claim: guarded workers refuse to start a cancelled job.
    if guarded:
        cur = store.db.execute(
            "UPDATE jobs SET state='running' WHERE job_id=? "
            "AND state='queued' AND cancel_requested=0", (job_id,))
        store.db.commit()
        if cur.rowcount == 0:
            store.db.execute(
                "UPDATE jobs SET state='cancelled' WHERE job_id=? "
                "AND state='cancelling'", (job_id,))
            store.trace(job_id, "never_started", "cancelled while queued")
            store.db.commit()
            out.final_state = "cancelled"
            return _finish(store, out)
    else:
        store.db.execute(
            "UPDATE jobs SET state='running' WHERE job_id=?", (job_id,))
        store.db.commit()

    for step in range(steps_total):
        if cancel_at == step:
            out.cancel_result = store.cancel(job_id)
        if guarded:
            state, flag = store.state(job_id)
            if flag:
                store.db.execute(
                    "UPDATE jobs SET state='cancelled' WHERE job_id=?",
                    (job_id,))
                store.trace(job_id, "aborted_at_checkpoint",
                            f"before step {step}, partial work discarded")
                store.db.commit()
                out.final_state = "cancelled"
                return _finish(store, out)
        out.steps_done += 1  # one unit of expensive work

    if cancel_at == "pre_commit":
        out.cancel_result = store.cancel(job_id)

    # Commit: result + charge + state flip in ONE transaction.
    try:
        store.db.execute("BEGIN IMMEDIATE")
        if guarded:
            cur = store.db.execute(
                "UPDATE jobs SET state='completed' WHERE job_id=? "
                "AND state='running' AND cancel_requested=0", (job_id,))
            if cur.rowcount == 0:
                store.db.rollback()
                store.db.execute(
                    "UPDATE jobs SET state='cancelled' WHERE job_id=? "
                    "AND state='cancelling'", (job_id,))
                store.trace(job_id, "commit_lost_race",
                            "cancel landed before commit; result and "
                            "charge rolled back")
                store.db.commit()
                out.final_state = "cancelled"
                return _finish(store, out)
        else:
            store.db.execute(
                "UPDATE jobs SET state='completed' WHERE job_id=?", (job_id,))
        store.db.execute("INSERT INTO results VALUES(?,?)",
                         (job_id, "generated-output"))
        store.db.execute("INSERT INTO charges VALUES(?,?)", (job_id, price))
        store.trace(job_id, "committed", f"charged={price}")
        store.db.commit()
    except Exception:
        store.db.rollback()
        raise
    out.final_state = "completed"
    return _finish(store, out)


def _finish(store, out):
    out.wrote_result = store.db.execute(
        "SELECT COUNT(*) FROM results WHERE job_id=?",
        (out.job_id,)).fetchone()[0] == 1
    row = store.db.execute(
        "SELECT amount_cents FROM charges WHERE job_id=?",
        (out.job_id,)).fetchone()
    out.charged_cents = row[0] if row else 0
    out.events = [f"{e}:{d}" if d else e for e, d in store.db.execute(
        "SELECT event, detail FROM trace WHERE job_id=? ORDER BY seq",
        (out.job_id,))]
    return out


# --- demo / acceptance ----------------------------------------------------

DEMO = [
    ("排队时点停止", "queued"),
    ("执行到一半点停止", 2),
    ("做完、落库前一刻点停止", "pre_commit"),
]


def demo():
    for guarded in (False, True):
        store = Store()
        label = "取消守卫" if guarded else "无守卫(只改UI)"
        writes = charges = 0
        lines = []
        for i, (name, at) in enumerate(DEMO):
            job = f"job-{i+1}"
            store.submit(job)
            o = run_job(store, job, guarded=guarded, cancel_at=at)
            writes += o.wrote_result
            charges += o.charged_cents
            lines.append(
                f"  {name}: 状态={o.final_state} 写库={'是' if o.wrote_result else '否'} "
                f"扣费={o.charged_cents/100:.2f}")
        print(f"[{label}] 3 次停止后：写库 {writes} 次，扣费 {charges/100:.2f}")
        print("\n".join(lines))
    return 0


BAD = [  # cancel must win: no result row, no charge
    ("queued", "queued"), ("step0", 0), ("step1", 1), ("step2", 2),
    ("step3", 3), ("step4", 4), ("pre_commit", "pre_commit"),
]


def acceptance():
    bad_ok = naive_bad = 0
    cases = []
    for name, at in BAD:  # 7 single-job cancel moments
        for guarded in (True, False):
            s = Store(); s.submit("j")
            o = run_job(s, "j", guarded=guarded, cancel_at=at)
            if guarded and not o.wrote_result and o.charged_cents == 0 \
                    and o.final_state == "cancelled":
                bad_ok += 1
            if not guarded and o.charged_cents > 0:
                naive_bad += 1
        cases.append(name)
    # 5 more bad shapes, guarded only
    extra = 0
    s = Store(); s.submit("a"); s.submit("b")  # cancel one, other runs
    run_job(s, "a", cancel_at="queued"); o = run_job(s, "b")
    extra += (s.totals() == (1, 4900) and o.final_state == "completed")
    s = Store(); s.submit("j")  # double cancel
    r1 = s.cancel("j"); r2 = s.cancel("j"); o = run_job(s, "j")
    extra += (r1 == "accepted" and r2 == "already_cancelling"
              and o.charged_cents == 0)
    s = Store(); s.submit("j", steps_total=1)  # 1-step job, pre-commit race
    o = run_job(s, "j", cancel_at="pre_commit")
    extra += (o.charged_cents == 0 and any("commit_lost_race" in e
                                           for e in o.events))
    s = Store(); s.submit("j", steps_total=20)  # long job cancelled late
    o = run_job(s, "j", cancel_at=19)
    extra += (o.steps_done == 19 and o.charged_cents == 0)
    s = Store()  # cancel storm: 10 jobs all cancelled while queued
    for i in range(10):
        s.submit(f"j{i}"); s.cancel(f"j{i}")
    for i in range(10):
        run_job(s, f"j{i}")
    extra += (s.totals() == (0, 0))

    clean_ok = 0
    s = Store(); s.submit("j"); o = run_job(s, "j")  # normal completion
    clean_ok += (o.final_state == "completed" and o.charged_cents == 4900)
    s = Store(); s.submit("j"); run_job(s, "j")  # cancel after complete: honest
    clean_ok += (s.cancel("j") == "already_completed"
                 and s.totals() == (1, 4900))
    s = Store()  # cancel unknown job
    clean_ok += (s.cancel("nope") == "unknown_job")
    s = Store(); s.submit("j"); run_job(s, "j", cancel_at=1)
    s.submit("j2"); o = run_job(s, "j2")  # retry as new job after cancel
    clean_ok += (o.final_state == "completed" and s.totals() == (1, 4900))
    s = Store()  # 5 normal jobs, none killed
    for i in range(5):
        s.submit(f"j{i}"); run_job(s, f"j{i}")
    clean_ok += (s.totals() == (5, 5 * 4900))
    s = Store(); s.submit("j", steps_total=1); o = run_job(s, "j")
    clean_ok += (o.final_state == "completed" and o.steps_done == 1)
    s = Store(); s.submit("j", price_cents=0); o = run_job(s, "j")
    clean_ok += (o.final_state == "completed" and o.wrote_result)
    s = Store(); s.submit("j"); o = run_job(s, "j", cancel_at=None)
    clean_ok += (o.cancel_result == "" and o.charged_cents == 4900)

    total_bad = len(BAD) + 5
    print(f"坏场景 {bad_ok + extra}/{total_bad} 停止后写库0扣费0；"
          f"无守卫同场景 {naive_bad}/{len(BAD)} 照样扣费；"
          f"干净场景 {clean_ok}/8 误杀0")
    return 0 if (bad_ok + extra == total_bad and clean_ok == 8) else 1


def audit(path):
    """Audit a cancel log: [{job_id, cancel_at, wrote_result, charged_cents}].
    Flags every job that wrote or charged after a cancel was accepted."""
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    bad = [r for r in rows if r.get("cancel_at") is not None
           and (r.get("wrote_result") or r.get("charged_cents", 0) > 0)]
    for r in bad:
        print(f"🔴 {r['job_id']} 在 {r['cancel_at']} 停止后仍"
              f"{'写库' if r.get('wrote_result') else ''}"
              f"{'扣费 ' + str(r['charged_cents']) if r.get('charged_cents') else ''}")
    print(f"共 {len(rows)} 条，停止后仍写库/扣费 {len(bad)} 条")
    return 1 if bad else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--demo", action="store_true")
    p.add_argument("--acceptance", action="store_true")
    p.add_argument("--audit", metavar="LOG_JSON")
    a = p.parse_args(argv)
    if a.audit:
        return audit(a.audit)
    if a.acceptance:
        return acceptance()
    return demo()


if __name__ == "__main__":
    sys.exit(main())
