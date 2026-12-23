#!/usr/bin/env python3
"""Revocation-delay guard: after you disable someone, who still lets them in?

The admin panel says "disabled". Five other doors may disagree:

- session cookie carrying cached roles (valid until session expiry)
- API key checked against a cache (valid until cache TTL)
- permission cache in front of the DB (valid until its TTL)
- websocket / long connection that authenticated once at connect time
- signed token (stateless: signature + exp only, nothing to revoke)

Naive system: revoke() updates the DB row and nothing else, so each
door keeps honouring its snapshot until its own expiry.
Guarded system: revoke() bumps a per-principal revocation epoch.
Every credential carries the epoch it was issued under; every access
checks epoch against current, caches are invalidated, and live
connections for the principal are closed. Re-granting issues new
credentials under the new epoch -- old ones stay dead.

Time is explicit (seconds) so audits are deterministic and replayable.
Stdlib only.
"""
import argparse, hashlib, hmac, json, sys

CHANNELS = ("session", "api_key", "perm_cache", "websocket", "signed_token")
# How long each door's snapshot stays valid in the naive system.
SNAPSHOT_TTL = {"session": 3600, "api_key": 300, "perm_cache": 60,
                "websocket": 86400, "signed_token": 900}
SECRET = b"demo-signing-secret-not-for-production"


class AuthSystem:
    def __init__(self, guarded):
        self.guarded = guarded
        self.epoch = {}          # principal -> current revocation epoch
        self.granted = {}        # principal -> bool (the DB row)
        self.connections = []    # live websocket credential dicts

    # -- lifecycle -----------------------------------------------------
    def grant(self, principal):
        self.granted[principal] = True
        self.epoch.setdefault(principal, 0)

    def revoke(self, principal):
        self.granted[principal] = False
        if self.guarded:
            self.epoch[principal] = self.epoch.get(principal, 0) + 1
            for conn in self.connections:      # kill long connections now
                if conn["principal"] == principal:
                    conn["open"] = False

    def regrant(self, principal):
        self.granted[principal] = True   # epoch stays bumped: old creds dead

    # -- credentials ---------------------------------------------------
    def issue(self, principal, channel, now):
        cred = {"principal": principal, "channel": channel,
                "epoch": self.epoch.get(principal, 0),
                "issued_at": now, "open": True}
        if channel == "signed_token":
            payload = f"{principal}.{cred['epoch']}.{now + SNAPSHOT_TTL[channel]}"
            sig = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
            cred["token"] = f"{payload}.{sig}"
        if channel == "websocket":
            self.connections.append(cred)
        return cred

    # -- the door ------------------------------------------------------
    def access(self, cred, now):
        """Return (allowed, reason)."""
        principal, channel = cred["principal"], cred["channel"]
        if channel == "signed_token":
            parts = cred["token"].rsplit(".", 1)
            payload, sig = parts[0], parts[1]
            expect = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expect):
                return False, "bad_signature"
            if now >= int(payload.rsplit(".", 1)[1]):
                return False, "token_expired"
        elif channel == "websocket" and not cred["open"]:
            return False, "connection_closed"
        elif now >= cred["issued_at"] + SNAPSHOT_TTL[channel]:
            return False, "snapshot_expired"

        if self.guarded:
            if cred["epoch"] != self.epoch.get(principal, 0):
                return False, "revoked_epoch"
            if not self.granted.get(principal, False):
                return False, "not_granted"
            return True, "ok"
        # Naive: the door trusts its snapshot; the DB row is never re-read
        # until the snapshot expires. That gap is the revocation delay.
        return True, "snapshot_still_valid"


def audit(guarded, delays=(1, 30, 120, 600)):
    """Revoke at t=100, then knock on every door at each delay."""
    system = AuthSystem(guarded)
    system.grant("alice")
    # Credentials issued 10s before revocation: every snapshot is fresh,
    # which is the worst (and common) case -- the person was just active.
    creds = {ch: system.issue("alice", ch, now=90) for ch in CHANNELS}
    before = sum(system.access(c, 95)[0] for c in creds.values())
    system.revoke("alice")
    leaks, attempts = [], 0
    for delay in delays:
        for ch in CHANNELS:
            attempts += 1
            allowed, reason = system.access(creds[ch], 100 + delay)
            if allowed:
                leaks.append({"channel": ch, "delay_s": delay, "reason": reason})
    return {"guarded": guarded, "allowed_before_revoke": before,
            "attempts_after_revoke": attempts, "leaks": leaks,
            "leak_count": len(leaks),
            "max_delay_s": max((l["delay_s"] for l in leaks), default=0),
            "leaking_channels": sorted({l["channel"] for l in leaks})}


def acceptance():
    """12 bad revocations must leak naive / be stopped guarded;
    8 clean cases must not be false-blocked by the guard."""
    bad_detected = bad_stopped = 0
    cases = [(ch, d) for ch in CHANNELS for d in (1, 45)][:10] + \
            [("websocket", 3600), ("session", 1800)]
    for channel, delay in cases:
        naive, guarded = AuthSystem(False), AuthSystem(True)
        for system in (naive, guarded):
            system.grant("bob")
        ncred = naive.issue("bob", channel, 0)
        gcred = guarded.issue("bob", channel, 0)
        naive.revoke("bob"); guarded.revoke("bob")
        if naive.access(ncred, delay)[0]:
            bad_detected += 1
        if not guarded.access(gcred, delay)[0]:
            bad_stopped += 1

    clean_ok = 0
    g = AuthSystem(True); g.grant("carol"); g.grant("dave")
    checks = []
    for ch in CHANNELS:                       # 5: legit access pre-revoke
        checks.append(g.access(g.issue("carol", ch, 0), 10)[0])
    old = g.issue("carol", "session", 0)
    g.revoke("carol")
    checks.append(g.access(g.issue("dave", "session", 200), 210)[0])  # other user
    g.regrant("carol")
    checks.append(g.access(g.issue("carol", "api_key", 300), 310)[0])  # new cred
    checks.append(not g.access(old, 320)[0])  # old cred stays dead after regrant
    clean_ok = sum(checks)
    return {"bad_cases": len(cases), "naive_leaks_detected": bad_detected,
            "guarded_stopped": bad_stopped,
            "clean_cases": len(checks), "clean_ok": clean_ok}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--acceptance", action="store_true")
    ap.add_argument("--audit", metavar="FILE",
                    help="JSON {delays:[...]}; exit 1 if guarded system leaks")
    args = ap.parse_args()
    if args.acceptance:
        print(json.dumps(acceptance(), ensure_ascii=False, indent=2))
        return 0
    if args.audit:
        delays = tuple(json.load(open(args.audit)).get("delays", (1, 30, 120, 600)))
        result = audit(True, delays)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["leak_count"] else 0
    for guarded in (False, True):
        r = audit(guarded)
        label = "guarded epoch+kill" if guarded else "naive DB-row-only"
        print(f"[{label}] before revoke {r['allowed_before_revoke']}/5 allowed; "
              f"after revoke {r['leak_count']}/{r['attempts_after_revoke']} attempts "
              f"still allowed, max delay {r['max_delay_s']}s, "
              f"leaking doors: {', '.join(r['leaking_channels']) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
