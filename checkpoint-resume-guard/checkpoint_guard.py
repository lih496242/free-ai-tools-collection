#!/usr/bin/env python3
"""checkpoint-resume-guard: batch jobs that survive being killed.

Problem: a 200-item batch (image generation, API calls, mail merge) dies at
item 199. Naive scripts restart from item 1 and pay for 199 items twice.

Design (stdlib only):
- Append-only JSONL ledger, one record per line, each line carries a CRC32.
  Every record is flushed + fsync'ed before the work it describes proceeds.
- Per item: write `claim` (with a stable idempotency key) BEFORE running the
  handler, write `done` AFTER it returns. On restart, `done` items are
  skipped outright; claimed-but-not-done items are re-run with the SAME
  idempotency key, so a downstream that honours idempotency keys (payment /
  generation APIs do) dedupes the one ambiguous item instead of charging twice.
- Torn writes: if the process is killed mid-append, the last line fails JSON
  or CRC validation. Recovery truncates the ledger at the first bad line and
  continues; earlier records are never trusted beyond that point.
- Failures are recorded per item with attempt counts; an item that exhausts
  max_attempts is parked as `failed` and reported, never silently retried
  forever and never blocking the rest of the batch.

Honest limit: exactly-once *effect* requires the downstream to honour the
idempotency key (or the handler to check before acting). Without that, this
guarantees at-most-one ambiguous item per crash, not zero.
"""
import argparse
import hashlib
import json
import os
import sys
import tempfile
import zlib


def _crc(payload: str) -> str:
    return format(zlib.crc32(payload.encode("utf-8")) & 0xFFFFFFFF, "08x")


def idempotency_key(job: str, item_id: str) -> str:
    return hashlib.sha256(f"{job}\0{item_id}".encode("utf-8")).hexdigest()[:32]


class Ledger:
    """Append-only, CRC-checked, fsync'ed JSONL ledger with torn-tail recovery."""

    def __init__(self, path):
        self.path = path
        self.records = []
        self.truncated_bytes = 0
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        raw = open(self.path, "rb").read()
        good_end = 0
        for line in raw.split(b"\n"):
            if not line.strip():
                good_end += len(line) + 1
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
                body = json.dumps(rec["data"], sort_keys=True, ensure_ascii=False)
                if rec["crc"] != _crc(body):
                    raise ValueError("crc mismatch")
            except Exception:
                break  # torn/corrupt tail: stop trusting here
            self.records.append(rec["data"])
            good_end += len(line) + 1
        if good_end < len(raw):
            self.truncated_bytes = len(raw) - good_end
            with open(self.path, "r+b") as f:
                f.truncate(good_end)
                f.flush()
                os.fsync(f.fileno())

    def append(self, data: dict):
        body = json.dumps(data, sort_keys=True, ensure_ascii=False)
        line = json.dumps({"crc": _crc(body), "data": data}, ensure_ascii=False) + "\n"
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        self.records.append(data)


class Crash(Exception):
    """Raised by tests/simulate to mimic the process being killed."""


class Runner:
    def __init__(self, ledger_path, job, max_attempts=3):
        self.ledger = Ledger(ledger_path)
        self.job = job
        self.max_attempts = max_attempts
        self.state = {}   # item_id -> {"status":..., "attempts":n, "result":...}
        for rec in self.ledger.records:
            if rec.get("job") != job:
                continue
            st = self.state.setdefault(rec["item"], {"status": "pending", "attempts": 0})
            if rec["type"] == "claim":
                st["attempts"] = max(st["attempts"], rec["attempt"])
                if st["status"] != "done":
                    st["status"] = "claimed"
            elif rec["type"] == "done":
                st["status"] = "done"
                st["result"] = rec.get("result")
            elif rec["type"] == "failed":
                st["status"] = "failed"
                st["error"] = rec.get("error")

    def run(self, items, handler):
        """items: list of item ids (str). handler(item_id, idempotency_key)->result.
        Returns stats dict. Crash exceptions propagate (process death)."""
        stats = {"executed": 0, "skipped_done": 0, "resumed_claimed": 0,
                 "failed": 0, "parked": 0}
        for item in items:
            st = self.state.get(item, {"status": "pending", "attempts": 0})
            if st["status"] == "done":
                stats["skipped_done"] += 1
                continue
            if st["status"] == "failed" and st["attempts"] >= self.max_attempts:
                stats["parked"] += 1
                continue
            attempt = st["attempts"] + 1
            if st["status"] == "claimed":
                stats["resumed_claimed"] += 1
            key = idempotency_key(self.job, item)
            self.ledger.append({"job": self.job, "item": item, "type": "claim",
                                "attempt": attempt, "key": key})
            self.state[item] = {"status": "claimed", "attempts": attempt}
            try:
                result = handler(item, key)
            except Crash:
                raise
            except Exception as e:  # ordinary item failure: record, move on
                final = attempt >= self.max_attempts
                self.ledger.append({"job": self.job, "item": item,
                                    "type": "failed" if final else "error",
                                    "attempt": attempt, "error": str(e)[:200]})
                self.state[item] = {"status": "failed" if final else "claimed",
                                    "attempts": attempt, "error": str(e)}
                stats["failed"] += 1
                continue
            self.ledger.append({"job": self.job, "item": item, "type": "done",
                                "attempt": attempt, "result": result})
            self.state[item] = {"status": "done", "attempts": attempt, "result": result}
            stats["executed"] += 1
        return stats

    def summary(self, items):
        done = sum(1 for i in items if self.state.get(i, {}).get("status") == "done")
        failed = [i for i in items if self.state.get(i, {}).get("status") == "failed"]
        return {"total": len(items), "done": done, "failed": failed,
                "truncated_bytes_recovered": self.ledger.truncated_bytes}


def simulate(n=200, kill_at=(57, 130, 199), torn=True):
    """200 items, killed 3 times (once mid-ledger-write). Downstream honours
    idempotency keys, like a payment/generation API. Compare naive restart."""
    tmp = tempfile.mkdtemp(prefix="ckpt-sim-")
    ledger_path = os.path.join(tmp, "ledger.jsonl")
    items = [f"item-{i:03d}" for i in range(1, n + 1)]

    # --- guarded ---
    effects = {}       # idempotency_key -> item (the paid downstream effect)
    effect_calls = 0   # handler invocations that reached downstream
    deduped = 0
    kills = sorted(kill_at)
    kill_idx = 0
    progress = {"count": 0}

    def handler(item, key):
        nonlocal effect_calls, deduped, kill_idx
        effect_calls += 1
        if key in effects:
            deduped += 1
        else:
            effects[key] = item
        progress["count"] += 1
        if kill_idx < len(kills) and progress["count"] >= kills[kill_idx]:
            kill_idx += 1
            # die AFTER the paid effect, BEFORE `done` hits the ledger:
            # the worst window. Optionally also tear the next ledger write.
            if torn and kill_idx == 2:
                with open(ledger_path, "ab") as f:
                    f.write(b'{"crc":"deadbeef","data":{"job":"sim","item":"it')
            raise Crash(f"killed at {progress['count']}")
        return {"ok": item}

    restarts = 0
    truncated_total = 0
    while True:
        runner = Runner(ledger_path, "sim")
        truncated_total += runner.ledger.truncated_bytes
        try:
            runner.run(items, handler)
            break
        except Crash:
            restarts += 1
            if restarts > 10:
                raise
    final = Runner(ledger_path, "sim").summary(items)
    final["truncated_bytes_recovered"] = truncated_total
    guarded = {"paid_effects": len(effects), "handler_calls": effect_calls,
               "deduped_by_key": deduped, "restarts": restarts,
               "duplicates": len(effects) - len(set(effects.values())),
               **final}

    # --- naive: no ledger, restart from item 1 after each kill ---
    naive_paid = 0
    naive_progress = 0
    for kill in list(kills) + [n]:
        naive_paid += kill if kill < n else n
    naive = {"paid_effects": naive_paid, "duplicates": naive_paid - n}
    return {"n": n, "kill_at": list(kills), "guarded": guarded, "naive": naive}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("simulate", help="200 items, killed 3x, guarded vs naive")
    s.add_argument("--n", type=int, default=200)
    args = ap.parse_args(argv)
    if args.cmd == "simulate":
        r = simulate(n=args.n)
        g, nv = r["guarded"], r["naive"]
        print(f"批量 {r['n']} 项，在第 {r['kill_at']} 项处被杀 3 次"
              f"（含一次账本写一半被撕裂）")
        print(f"守卫版：重启 {g['restarts']} 次，最终完成 {g['done']}/{g['total']}，"
              f"实际付费副作用 {g['paid_effects']} 次，重复 {g['duplicates']}，"
              f"靠幂等键去重 {g['deduped_by_key']} 次，"
              f"撕裂账本恢复截断 {g['truncated_bytes_recovered']} 字节")
        print(f"无脑版：从头重跑，实际付费副作用 {nv['paid_effects']} 次，"
              f"重复付费 {nv['duplicates']} 次")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
