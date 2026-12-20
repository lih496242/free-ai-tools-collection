#!/usr/bin/env python3
"""webhook-guard: stop losing payment callbacks.

Three failures kill small teams' webhooks, and none of them is exotic:
  1. a forged callback is trusted        -> HMAC-SHA256 signature + timestamp
  2. the same event is delivered twice   -> idempotency dedup on event_id
  3. your handler is down for 30 seconds -> dead-letter queue + replay

Pure Python standard library (sqlite3 for the store), zero dependencies.

Library use:
    guard = WebhookGuard("events.db", secret=os.environ["WEBHOOK_SECRET"])
    result = guard.receive(raw_body, signature_header, handler)
    # result.status: processed | duplicate | rejected | dead_lettered

CLI:
    python3 webhook_guard.py serve --port 8787     # demo receiver
    python3 webhook_guard.py simulate              # inject faults, watch it cope
    python3 webhook_guard.py list                  # dead-letter queue
    python3 webhook_guard.py replay                # retry dead letters now
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer

MAX_SKEW_SECONDS = 300          # reject signatures older/newer than 5 min
MAX_ATTEMPTS = 5                # handler attempts before giving up for good
BACKOFF_BASE_SECONDS = 30       # retry delay = base * 2**(attempt-1), capped
BACKOFF_CAP_SECONDS = 3600


def sign(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Stripe-style signature: HMAC_SHA256(secret, "<timestamp>.<raw_body>")."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body,
                   hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


def verify(secret: str, raw_body: bytes, header: str,
           now: int | None = None) -> tuple[bool, str]:
    """Constant-time verify. Returns (ok, reason). Never raises on bad input."""
    now = int(time.time()) if now is None else now
    try:
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        ts = int(parts["t"])
        given = parts["v1"]
    except (ValueError, KeyError, AttributeError):
        return False, "malformed signature header"
    if abs(now - ts) > MAX_SKEW_SECONDS:
        return False, f"timestamp outside {MAX_SKEW_SECONDS}s window (replay?)"
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + raw_body,
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        return False, "signature mismatch"
    return True, "ok"


@dataclass
class Result:
    status: str            # processed | duplicate | rejected | dead_lettered
    event_id: str | None
    detail: str


class WebhookGuard:
    """Receive -> verify -> dedup -> handle -> (fail ? dead-letter : done).

    The event row is written BEFORE the handler runs, in the same store the
    dedup check reads. That ordering is the whole trick: if the process dies
    mid-handler, the event is still on disk and replayable, and a redelivery
    of the same event_id is recognised instead of processed twice.
    """

    def __init__(self, db_path: str, secret: str):
        self.secret = secret
        # HTTP handlers run on other threads; serialize store access with a
        # lock instead of letting sqlite3 raise ProgrammingError mid-callback.
        self._lock = threading.Lock()
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS events(
                 event_id TEXT PRIMARY KEY,
                 payload_hash TEXT NOT NULL,
                 raw_body BLOB NOT NULL,
                 status TEXT NOT NULL,          -- processed | dead | given_up
                 attempts INTEGER NOT NULL DEFAULT 0,
                 next_retry_at REAL,
                 last_error TEXT,
                 received_at REAL NOT NULL)""")
        self.db.commit()

    # -- receiving ---------------------------------------------------------
    def receive(self, raw_body: bytes, signature_header: str, handler,
                now: int | None = None) -> Result:
        with self._lock:
            return self._receive(raw_body, signature_header, handler, now)

    def _receive(self, raw_body: bytes, signature_header: str, handler,
                 now: int | None = None) -> Result:
        ok, reason = verify(self.secret, raw_body, signature_header, now)
        if not ok:
            return Result("rejected", None, reason)
        try:
            event = json.loads(raw_body)
            event_id = str(event["id"])
        except (ValueError, KeyError, TypeError):
            return Result("rejected", None, "body is not JSON with an 'id'")
        payload_hash = hashlib.sha256(raw_body).hexdigest()

        row = self.db.execute(
            "SELECT payload_hash, status FROM events WHERE event_id=?",
            (event_id,)).fetchone()
        if row is not None:
            if row[0] != payload_hash:
                # Same id, different payload: never silently accept. This is
                # either a sender bug or an attack; surface it, keep original.
                return Result("rejected", event_id,
                              "event_id reused with different payload")
            return Result("duplicate", event_id,
                          f"already {row[1]}; handler not run again")

        self.db.execute(
            "INSERT INTO events(event_id,payload_hash,raw_body,status,"
            "attempts,received_at) VALUES(?,?,?,'dead',0,?)",
            (event_id, payload_hash, raw_body, time.time()))
        self.db.commit()
        return self._attempt(event_id, event, handler)

    def _attempt(self, event_id: str, event: dict, handler) -> Result:
        row = self.db.execute(
            "SELECT attempts FROM events WHERE event_id=?",
            (event_id,)).fetchone()
        attempts = row[0] + 1
        try:
            handler(event)
        except Exception as exc:  # handler failure must not lose the event
            if attempts >= MAX_ATTEMPTS:
                self.db.execute(
                    "UPDATE events SET status='given_up',attempts=?,"
                    "last_error=?,next_retry_at=NULL WHERE event_id=?",
                    (attempts, repr(exc), event_id))
                self.db.commit()
                return Result("dead_lettered", event_id,
                              f"gave up after {attempts} attempts: {exc!r}")
            delay = min(BACKOFF_BASE_SECONDS * 2 ** (attempts - 1),
                        BACKOFF_CAP_SECONDS)
            self.db.execute(
                "UPDATE events SET status='dead',attempts=?,last_error=?,"
                "next_retry_at=? WHERE event_id=?",
                (attempts, repr(exc), time.time() + delay, event_id))
            self.db.commit()
            return Result("dead_lettered", event_id,
                          f"attempt {attempts} failed ({exc!r}); "
                          f"retry in {delay}s or run `replay`")
        self.db.execute(
            "UPDATE events SET status='processed',attempts=?,last_error=NULL,"
            "next_retry_at=NULL WHERE event_id=?", (attempts, event_id))
        self.db.commit()
        return Result("processed", event_id, f"handled on attempt {attempts}")

    # -- dead-letter queue ---------------------------------------------------
    def dead_letters(self) -> list[dict]:
        with self._lock:
            return self._dead_letters()

    def _dead_letters(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT event_id,status,attempts,last_error,next_retry_at "
            "FROM events WHERE status!='processed' ORDER BY received_at"
        ).fetchall()
        return [dict(zip(("event_id", "status", "attempts", "last_error",
                           "next_retry_at"), r)) for r in rows]

    def replay(self, handler, only_due: bool = False) -> list[Result]:
        """Retry dead letters. only_due=True respects the backoff schedule
        (cron mode); False forces everything now (operator mode)."""
        with self._lock:
            return self._replay(handler, only_due)

    def _replay(self, handler, only_due: bool = False) -> list[Result]:
        q = ("SELECT event_id,raw_body FROM events WHERE status='dead'")
        args: tuple = ()
        if only_due:
            q += " AND (next_retry_at IS NULL OR next_retry_at<=?)"
            args = (time.time(),)
        results = []
        for event_id, raw_body in self.db.execute(q, args).fetchall():
            results.append(self._attempt(event_id, json.loads(raw_body),
                                         handler))
        return results


# -- demo / CLI --------------------------------------------------------------
def _demo_handler_factory(state: dict):
    def handler(event: dict) -> None:
        if state.get("down"):
            raise RuntimeError("order service unreachable (simulated outage)")
        state.setdefault("opened", []).append(event["id"])
        print(f"    handler: opened order for {event['id']} "
              f"amount={event.get('amount')}")
    return handler


def cmd_simulate(db_path: str) -> int:
    """Inject the three classic faults and show the guard coping."""
    secret = "whsec_demo_not_a_real_secret"
    if os.path.exists(db_path):
        os.remove(db_path)
    guard = WebhookGuard(db_path, secret)
    state: dict = {}
    handler = _demo_handler_factory(state)
    body = json.dumps({"id": "evt_pay_1001", "type": "payment.succeeded",
                       "amount": 4990}).encode()
    now = int(time.time())

    print("1) normal delivery")
    print("  ", guard.receive(body, sign(secret, now, body), handler))
    print("2) sender retries the same event (at-least-once delivery)")
    print("  ", guard.receive(body, sign(secret, now, body), handler))
    print("3) forged callback, wrong secret")
    print("  ", guard.receive(body, sign("whsec_attacker", now, body), handler))
    print("4) replayed old capture (timestamp 1h old, valid signature)")
    old = now - 3600
    print("  ", guard.receive(body, sign(secret, old, body), handler))

    body2 = json.dumps({"id": "evt_pay_1002", "type": "payment.succeeded",
                        "amount": 9900}).encode()
    state["down"] = True
    print("5) handler down when evt_pay_1002 arrives")
    print("  ", guard.receive(body2, sign(secret, now, body2), handler))
    print("   dead-letter queue:", guard.dead_letters())
    state["down"] = False
    print("6) service back -> replay dead letters")
    for r in guard.replay(handler):
        print("  ", r)
    print("   orders actually opened:", state["opened"],
          "(each exactly once)")
    ok = state["opened"] == ["evt_pay_1001", "evt_pay_1002"]
    print("SIMULATION", "OK" if ok else "FAILED")
    return 0 if ok else 1


def cmd_serve(db_path: str, port: int) -> int:
    secret = os.environ.get("WEBHOOK_SECRET", "")
    if not secret:
        print("set WEBHOOK_SECRET first", file=sys.stderr)
        return 2
    guard = WebhookGuard(db_path, secret)
    state: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            result = guard.receive(
                raw, self.headers.get("X-Signature", ""),
                _demo_handler_factory(state))
            code = 400 if result.status == "rejected" else 200
            # Duplicates and dead-lettered events still get 200: the event is
            # safely stored, so the sender should stop retrying. Returning
            # 500 here is how retry storms start.
            payload = json.dumps(result.__dict__).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):  # keep stdout clean
            pass

    print(f"listening on :{port}  POST /  header X-Signature: t=...,v1=...")
    HTTPServer(("0.0.0.0", port), H).serve_forever()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("simulate", "list", "replay"):
        s = sub.add_parser(name)
        s.add_argument("--db", default="webhook_guard.db")
    s = sub.add_parser("serve")
    s.add_argument("--db", default="webhook_guard.db")
    s.add_argument("--port", type=int, default=8787)
    args = p.parse_args(argv)

    if args.cmd == "simulate":
        return cmd_simulate(args.db)
    if args.cmd == "serve":
        return cmd_serve(args.db, args.port)
    guard = WebhookGuard(args.db, os.environ.get("WEBHOOK_SECRET", ""))
    if args.cmd == "list":
        rows = guard.dead_letters()
        print(json.dumps(rows, indent=2, ensure_ascii=False)
              if rows else "dead-letter queue empty")
        return 0
    if args.cmd == "replay":
        state: dict = {}
        for r in guard.replay(_demo_handler_factory(state)):
            print(r)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
