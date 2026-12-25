#!/usr/bin/env python3
"""audit-log-guard: tamper-evident audit log.

A plain audit table proves nothing: whoever can UPDATE a row can rewrite
history and the log still "looks fine". Three layers, each closing a hole
the previous one leaves:

1. Hash chain   - every entry hashes the previous entry's hash. Editing,
                  deleting or reordering a row breaks the chain at that spot.
2. HMAC key     - entries are HMAC-SHA256 signed with a key the database
                  does not hold. Without it an attacker who edits a row can
                  simply recompute the whole chain and it verifies again.
3. External anchor - the head (count + last hash) is checkpointed somewhere
                  the log writer cannot reach (another system, a ticket, an
                  email). Without it, truncating the tail is invisible:
                  a shorter chain is still a valid chain.

verify() reports every problem with a stable code and the seq where it
starts, so it can run in CI / a nightly job: exit 1 if anything is off.
Stdlib only.
"""
import argparse
import copy
import hashlib
import hmac
import json
import os
import sys

GENESIS = "0" * 64
FIELDS = ("seq", "ts", "actor", "action", "amount_cents", "prev")


def _canonical(entry):
    return json.dumps({k: entry[k] for k in FIELDS},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(entry, key=None):
    data = _canonical(entry).encode("utf-8")
    if key:
        return hmac.new(key.encode("utf-8"), data, hashlib.sha256).hexdigest()
    return hashlib.sha256(data).hexdigest()


def build_log(rows, key=None):
    """rows: list of dicts with ts/actor/action/amount_cents -> chained entries."""
    entries, prev = [], GENESIS
    for i, row in enumerate(rows, start=1):
        e = {"seq": i, "ts": row["ts"], "actor": row["actor"],
             "action": row["action"], "amount_cents": row["amount_cents"],
             "prev": prev}
        e["hash"] = entry_hash(e, key)
        entries.append(e)
        prev = e["hash"]
    return entries


def anchor_of(entries):
    """Checkpoint to store OUTSIDE the log's own database."""
    return {"count": len(entries),
            "head": entries[-1]["hash"] if entries else GENESIS}


def verify(entries, key=None, anchor=None):
    """Return list of issues: {code, seq, detail}. Empty list = clean."""
    issues = []
    prev = GENESIS
    seen_seq = set()
    for idx, e in enumerate(entries):
        expect_seq = idx + 1
        if e.get("seq") in seen_seq:
            issues.append({"code": "seq_duplicate", "seq": e.get("seq"),
                           "detail": "seq %s appears twice" % e.get("seq")})
        seen_seq.add(e.get("seq"))
        if e.get("seq") != expect_seq:
            issues.append({"code": "seq_gap_or_order", "seq": e.get("seq"),
                           "detail": "position %d holds seq %s (deleted or reordered row)"
                                     % (expect_seq, e.get("seq"))})
        if e.get("prev") != prev:
            issues.append({"code": "prev_mismatch", "seq": e.get("seq"),
                           "detail": "prev does not match previous entry hash"})
        try:
            recomputed = entry_hash(e, key)
        except (KeyError, TypeError):
            issues.append({"code": "malformed", "seq": e.get("seq"),
                           "detail": "missing signed fields"})
            recomputed = None
        if recomputed is not None and not hmac.compare_digest(recomputed, str(e.get("hash", ""))):
            issues.append({"code": "hash_mismatch", "seq": e.get("seq"),
                           "detail": "content was edited after signing (or wrong key)"})
        prev = str(e.get("hash", ""))
    if anchor is not None:
        if len(entries) < anchor["count"]:
            issues.append({"code": "truncated", "seq": len(entries) + 1,
                           "detail": "anchor says %d entries, log has %d (tail cut)"
                                     % (anchor["count"], len(entries))})
        elif len(entries) > anchor["count"]:
            issues.append({"code": "extended", "seq": anchor["count"] + 1,
                           "detail": "log has %d entries past the anchor" % (len(entries) - anchor["count"])})
        head = entries[-1]["hash"] if entries else GENESIS
        if len(entries) == anchor["count"] and head != anchor["head"]:
            issues.append({"code": "head_mismatch", "seq": len(entries),
                           "detail": "head hash differs from anchored checkpoint"})
    return issues


def rechain(entries):
    """What an attacker with DB write access does: recompute plain hashes."""
    out, prev = [], GENESIS
    for e in entries:
        e = dict(e)
        e["prev"] = prev
        e["hash"] = entry_hash(e, key=None)
        out.append(e)
        prev = e["hash"]
    return out


DEMO_ROWS = [
    {"ts": "2026-12-25T09:00:00", "actor": "alice", "action": "order.create", "amount_cents": 129900},
    {"ts": "2026-12-25T09:01:00", "actor": "alice", "action": "order.pay", "amount_cents": 129900},
    {"ts": "2026-12-25T09:02:00", "actor": "bob", "action": "refund.request", "amount_cents": 129900},
    {"ts": "2026-12-25T09:03:00", "actor": "carol", "action": "refund.approve", "amount_cents": 129900},
    {"ts": "2026-12-25T09:04:00", "actor": "system", "action": "refund.payout", "amount_cents": 129900},
    {"ts": "2026-12-25T09:05:00", "actor": "bob", "action": "order.create", "amount_cents": 49900},
    {"ts": "2026-12-25T09:06:00", "actor": "bob", "action": "order.pay", "amount_cents": 49900},
    {"ts": "2026-12-25T09:07:00", "actor": "dave", "action": "price.change", "amount_cents": 45900},
]
DEMO_KEY = "demo-key-not-a-real-secret"


def demo():
    plain = [dict(r, seq=i + 1) for i, r in enumerate(DEMO_ROWS)]
    signed = build_log(DEMO_ROWS, key=DEMO_KEY)
    anchor = anchor_of(signed)

    print("8 audit entries: order -> refund approve -> payout ...")
    print("anchor checkpoint (stored elsewhere): count=%d head=%s..." % (anchor["count"], anchor["head"][:12]))

    # Attack 1: quietly change the approved refund amount 129900 -> 12900.
    t = copy.deepcopy(signed)
    t[3]["amount_cents"] = 12900
    print("\n[attack 1] edit seq=4 amount 129900 -> 12900")
    print("  plain table:      no hashes at all -> nothing to check, edit invisible")
    print("  hash chain+HMAC:  ", verify(t, key=DEMO_KEY, anchor=anchor))

    # Attack 2: delete the payout row.
    t = [e for e in copy.deepcopy(signed) if e["seq"] != 5]
    print("\n[attack 2] delete seq=5 (refund.payout)")
    print("  hash chain+HMAC:  ", verify(t, key=DEMO_KEY, anchor=anchor))

    # Attack 3: truncate the tail.
    t = copy.deepcopy(signed)[:6]
    print("\n[attack 3] truncate tail to 6 entries")
    print("  chain only:       ", verify(t, key=DEMO_KEY) or "CLEAN (a shorter chain is still valid)")
    print("  chain + anchor:   ", verify(t, key=DEMO_KEY, anchor=anchor))

    # Attack 4: edit + recompute the whole plain hash chain.
    plain_chain = build_log(DEMO_ROWS, key=None)
    t = copy.deepcopy(plain_chain)
    t[3]["amount_cents"] = 12900
    t = rechain(t)
    print("\n[attack 4] edit seq=4 then recompute the entire plain hash chain")
    print("  plain chain only: ", verify(t, key=None) or "CLEAN (attacker recomputed it)")
    signed_t = copy.deepcopy(signed)
    signed_t[3]["amount_cents"] = 12900
    signed_t = rechain(signed_t)  # attacker has no key, can only plain-rechain
    print("  HMAC + anchor:    ", verify(signed_t, key=DEMO_KEY, anchor=anchor))

    print("\nclean log verify:", verify(signed, key=DEMO_KEY, anchor=anchor) or "CLEAN")
    return signed, anchor


def load_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--audit", metavar="LOG.jsonl")
    ap.add_argument("--anchor", metavar="ANCHOR.json")
    ap.add_argument("--key-env", default="AUDIT_LOG_KEY",
                    help="env var holding the HMAC key (default AUDIT_LOG_KEY)")
    args = ap.parse_args(argv)
    if args.demo:
        demo()
        return 0
    if args.audit:
        entries = load_jsonl(args.audit)
        anchor = None
        if args.anchor:
            with open(args.anchor, encoding="utf-8") as f:
                anchor = json.load(f)
        issues = verify(entries, key=os.environ.get(args.key_env) or None, anchor=anchor)
        for i in issues:
            print("%s seq=%s %s" % (i["code"], i["seq"], i["detail"]))
        print("FAIL %d issue(s) in %d entries" % (len(issues), len(entries)) if issues
              else "OK %d entries clean" % len(entries))
        return 1 if issues else 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
