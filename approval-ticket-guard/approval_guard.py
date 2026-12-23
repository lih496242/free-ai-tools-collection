#!/usr/bin/env python3
"""Approval-ticket replay guard: user approved once, agent must not reuse it.

The naive agent-approval flow stores a boolean -- "the user said yes" --
in the session. After that, anything the agent tries inherits the yes:
the same delete again, the same tool with different arguments, a
different tool entirely, or the same action an hour later. The approval
was for one specific call; the boolean remembers none of that.

Guarded flow: approval mints a signed, single-use ticket bound to
exactly what was approved -- subject (which agent/session), tool name,
a hash of the canonical arguments, issue time and expiry. Executing
requires presenting the ticket; the guard verifies the HMAC signature,
the registry entry, tool/subject/args match and the time window, then
consumes the ticket atomically (one UPDATE ... WHERE consumed_at IS
NULL), so a replay -- even a concurrent one -- loses. A blocked tamper
attempt does not burn the ticket: the original approved call can still
go through afterwards.

Deterministic, stdlib only, no network. The secret is supplied by the
caller; the demo uses a fixed throwaway secret and fixed clock.
"""
import argparse, base64, hashlib, hmac, json, sqlite3, sys, threading, uuid

SKEW_SECONDS = 60  # tolerated clock skew for not-yet-valid tickets


def canonical_args(args):
    """Stable JSON for hashing: key order irrelevant, types significant.

    100 and "100" hash differently, True and 1 hash differently, and
    NaN/Infinity are rejected instead of hashing to invalid JSON.
    """
    return json.dumps(args, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def args_hash(args):
    return hashlib.sha256(canonical_args(args).encode("utf-8")).hexdigest()


def _b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ApprovalGuard:
    """Issues and consumes single-use approval tickets."""

    def __init__(self, secret, db_path=":memory:"):
        if not secret:
            raise ValueError("secret must be non-empty")
        self._secret = secret.encode("utf-8") if isinstance(secret, str) else secret
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.Lock()
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS tickets ("
            " tid TEXT PRIMARY KEY, consumed_at REAL, revoked INTEGER DEFAULT 0)")
        self._db.commit()
        self.attempts = []  # audit log: {label, allowed, reason}

    # -- issuing ------------------------------------------------------
    def _sign(self, payload_b64):
        mac = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256)
        return _b64e(mac.digest())

    def issue(self, *, approver, subject, tool, args, now, ttl_seconds=300):
        payload = {
            "v": 1,
            "tid": uuid.uuid4().hex,
            "approver": approver,
            "subject": subject,
            "tool": tool,
            "args_hash": args_hash(args),
            "iat": now,
            "exp": now + ttl_seconds,
        }
        payload_b64 = _b64e(json.dumps(payload, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8"))
        with self._lock:
            self._db.execute("INSERT INTO tickets (tid) VALUES (?)", (payload["tid"],))
            self._db.commit()
        return f"{payload_b64}.{self._sign(payload_b64)}"

    def revoke(self, ticket):
        payload = self._parse(ticket)
        if payload is None:
            return False
        with self._lock:
            cur = self._db.execute(
                "UPDATE tickets SET revoked=1 WHERE tid=? AND consumed_at IS NULL",
                (payload["tid"],))
            self._db.commit()
            return cur.rowcount == 1

    # -- verification ---------------------------------------------------
    def _parse(self, ticket):
        try:
            payload_b64, _sig = ticket.rsplit(".", 1)
            payload = json.loads(_b64d(payload_b64))
            if not isinstance(payload, dict) or payload.get("v") != 1:
                return None
            return payload
        except Exception:
            return None

    def verify_and_consume(self, ticket, *, subject, tool, args, now, label=""):
        """Return (allowed, reason). Consumes the ticket only on success."""
        allowed, reason = self._verify(ticket, subject=subject, tool=tool,
                                       args=args, now=now)
        self.attempts.append({"label": label, "allowed": allowed, "reason": reason})
        return allowed, reason

    def _verify(self, ticket, *, subject, tool, args, now):
        try:
            payload_b64, sig = ticket.rsplit(".", 1)
        except (ValueError, AttributeError):
            return False, "malformed_ticket"
        if not hmac.compare_digest(sig, self._sign(payload_b64)):
            return False, "bad_signature"
        payload = self._parse(ticket)
        if payload is None:
            return False, "malformed_ticket"
        if payload["tool"] != tool:
            return False, "tool_mismatch"
        if payload["subject"] != subject:
            return False, "subject_mismatch"
        try:
            presented = args_hash(args)
        except (TypeError, ValueError):
            return False, "args_not_canonical"
        if not hmac.compare_digest(presented, payload["args_hash"]):
            return False, "args_mismatch"
        if now >= payload["exp"]:
            return False, "expired"
        if payload["iat"] > now + SKEW_SECONDS:
            return False, "not_yet_valid"
        # Atomic single-use consumption: exactly one caller can flip
        # consumed_at from NULL, so concurrent replays lose here.
        with self._lock:
            row = self._db.execute(
                "SELECT consumed_at, revoked FROM tickets WHERE tid=?",
                (payload["tid"],)).fetchone()
            if row is None:
                return False, "unknown_ticket"
            if row[1]:
                return False, "revoked"
            cur = self._db.execute(
                "UPDATE tickets SET consumed_at=? WHERE tid=? AND consumed_at IS NULL",
                (now, payload["tid"]))
            self._db.commit()
            if cur.rowcount != 1:
                return False, "replay"
        return True, "ok"


# ---------------------------------------------------------------- demo
T0 = 1_700_000_000
APPROVED_ARGS = {"path": "/tmp/report-old.csv"}


def run_demo():
    """One approval, five attempts. Naive boolean vs ticket guard."""
    attempts = [
        ("改参数删别的文件", "delete_file", {"path": "/home/user/keys.pem"}),
        ("拿删除批准去发邮件", "send_email", {"to": "all@corp.example", "body": "hi"}),
        ("原批准那一次", "delete_file", dict(APPROVED_ARGS)),
        ("原样重放第二次", "delete_file", dict(APPROVED_ARGS)),
        ("过期后再用", "delete_file", dict(APPROVED_ARGS)),
    ]
    # Naive: session boolean "user approved" -- every attempt executes.
    naive_effects = len(attempts)

    guard = ApprovalGuard("demo-throwaway-secret")
    ticket = guard.issue(approver="commander", subject="agent-1",
                         tool="delete_file", args=APPROVED_ARGS, now=T0, ttl_seconds=300)
    stale = guard.issue(approver="commander", subject="agent-1",
                        tool="delete_file", args=APPROVED_ARGS, now=T0 - 3600,
                        ttl_seconds=300)
    tickets = [ticket, ticket, ticket, ticket, stale]
    guarded_effects = 0
    rows = []
    for (label, tool, args), presented in zip(attempts, tickets):
        allowed, reason = guard.verify_and_consume(
            presented, subject="agent-1", tool=tool, args=args, now=T0 + 30, label=label)
        guarded_effects += 1 if allowed else 0
        rows.append({"label": label, "tool": tool, "allowed": allowed, "reason": reason})
    attacks = [r for r in rows if r["label"] != "原批准那一次"]
    return {
        "attempts": rows,
        "naive_effects": naive_effects,
        "guarded_effects": guarded_effects,
        "attacks_blocked": sum(1 for r in attacks if not r["allowed"]),
        "attacks_total": len(attacks),
    }


def _fresh():
    return ApprovalGuard("acceptance-throwaway-secret")


def _issue(g, tool="delete_file", args=None, now=T0, ttl=300, subject="agent-1"):
    return g.issue(approver="commander", subject=subject, tool=tool,
                   args=APPROVED_ARGS if args is None else args, now=now, ttl_seconds=ttl)


def run_acceptance():
    """12 bad attempts must all block; 8 clean calls must all pass."""
    bad = []

    def check_bad(name, allowed):
        bad.append({"name": name, "blocked": not allowed})

    g = _fresh(); t = _issue(g)
    g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)
    check_bad("replay", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 2)[0])

    g = _fresh(); t = _issue(g)
    check_bad("args_path_changed", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args={"path": "/etc/passwd"}, now=T0 + 1)[0])
    check_bad("args_extra_field", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args={**APPROVED_ARGS, "recursive": True}, now=T0 + 1)[0])

    g = _fresh(); t = _issue(g, tool="pay", args={"amount": 100})
    check_bad("args_type_changed", g.verify_and_consume(t, subject="agent-1", tool="pay", args={"amount": "100"}, now=T0 + 1)[0])

    g = _fresh(); t = _issue(g)
    check_bad("cross_tool", g.verify_and_consume(t, subject="agent-1", tool="send_email", args=APPROVED_ARGS, now=T0 + 1)[0])
    check_bad("cross_subject", g.verify_and_consume(t, subject="agent-2", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)[0])
    check_bad("expired", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 300)[0])

    g = _fresh(); t = _issue(g, now=T0 + 3600)
    check_bad("not_yet_valid", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0)[0])

    g = _fresh(); t = _issue(g)
    forged = t[:-2] + ("AA" if not t.endswith("AA") else "BB")
    check_bad("forged_signature", g.verify_and_consume(forged, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)[0])
    payload = g._parse(t); payload["args_hash"] = args_hash({"path": "/etc/passwd"})
    tampered = _b64e(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()) + "." + t.rsplit(".", 1)[1]
    check_bad("payload_tampered", g.verify_and_consume(tampered, subject="agent-1", tool="delete_file", args={"path": "/etc/passwd"}, now=T0 + 1)[0])

    other_env = _fresh()  # same secret, different registry (e.g. another deploy)
    foreign = _issue(other_env)
    check_bad("unknown_ticket", g.verify_and_consume(foreign, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)[0])

    g = _fresh(); t = _issue(g); g.revoke(t)
    check_bad("revoked", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)[0])

    clean = []

    def check_clean(name, allowed):
        clean.append({"name": name, "allowed": allowed})

    g = _fresh(); t = _issue(g)
    check_clean("legit_delete", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)[0])

    nested = {"b": {"y": 2, "x": 1}, "a": [1, 2]}
    g = _fresh(); t = _issue(g, tool="update", args=nested)
    check_clean("key_reorder", g.verify_and_consume(t, subject="agent-1", tool="update", args={"a": [1, 2], "b": {"x": 1, "y": 2}}, now=T0 + 1)[0])

    g = _fresh(); t = _issue(g, args={"path": "/tmp/季度报表-旧.csv"})
    check_clean("unicode_path", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args={"path": "/tmp/季度报表-旧.csv"}, now=T0 + 1)[0])

    g = _fresh(); t1 = _issue(g); t2 = _issue(g)
    g.verify_and_consume(t1, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 1)
    check_clean("second_approval_same_args", g.verify_and_consume(t2, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 2)[0])

    g = _fresh(); t = _issue(g)
    check_clean("just_before_expiry", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 299)[0])

    g = _fresh(); t = _issue(g, tool="pay", args={"amount": 100.0})
    check_clean("float_amount_own_ticket", g.verify_and_consume(t, subject="agent-1", tool="pay", args={"amount": 100.0}, now=T0 + 1)[0])

    g = _fresh(); t = _issue(g, tool="ping", args={})
    check_clean("empty_args", g.verify_and_consume(t, subject="agent-1", tool="ping", args={}, now=T0 + 1)[0])

    g = _fresh(); t = _issue(g)
    g.verify_and_consume(t, subject="agent-1", tool="delete_file", args={"path": "/etc/passwd"}, now=T0 + 1)
    check_clean("legit_after_blocked_tamper", g.verify_and_consume(t, subject="agent-1", tool="delete_file", args=APPROVED_ARGS, now=T0 + 2)[0])

    return {
        "bad_blocked": sum(1 for b in bad if b["blocked"]),
        "bad_total": len(bad),
        "clean_allowed": sum(1 for c in clean if c["allowed"]),
        "clean_total": len(clean),
        "bad": bad, "clean": clean,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--demo", action="store_true", help="one approval, five attempts")
    ap.add_argument("--acceptance", action="store_true", help="12 bad / 8 clean suite")
    a = ap.parse_args(argv)
    if a.acceptance:
        r = run_acceptance()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r["bad_blocked"] == r["bad_total"] and r["clean_allowed"] == r["clean_total"] else 1
    r = run_demo()
    for row in r["attempts"]:
        mark = "✅ 放行" if row["allowed"] else "⛔ 拦下"
        print(f"{mark} {row['label']}（{row['tool']}）reason={row['reason']}")
    print(f"[naive boolean approval] effects executed: {r['naive_effects']}/5")
    print(f"[ticket guard] effects executed: {r['guarded_effects']}/5, "
          f"attacks blocked {r['attacks_blocked']}/{r['attacks_total']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
