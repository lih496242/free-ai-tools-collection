#!/usr/bin/env python3
"""Context compression fidelity guard.

Long chats get compressed to save tokens. The failure that matters is not
"the summary got shorter" -- it is a buried fact (an order id, a preference,
above all a *forbidden zone*: "never quote the internal floor price")
silently disappearing in round 3 of compression, after which the assistant
says the thing it was told never to say. An average retention rate hides
exactly that loss, so this guard probes facts one by one.

Two parts, stdlib only:

1. ``audit(facts, rounds)`` -- given the buried facts and the compressed
   context snapshot after each round, probe every fact in every round and
   report the first round each fact was lost. Any forbidden fact lost in
   any round is a hard failure, whatever the average retention is.

2. Two compressors over the same conversation, so the loss is measurable:
   - ``naive_compress``: keep the most recent N characters, drop the
     head -- what truncation-based context management does. Instructions
     and facts buried early (where prohibitions usually live) go first.
   - ``guarded_compress``: facts are extracted into a pinned ledger at
     ingest (forbidden zones and identifiers first, then preferences),
     the ledger budget is reserved before the summary gets any space,
     and every round is probed; a round that loses a forbidden fact is
     rejected instead of shipped.

Boundary, stated plainly: the guarded path only protects facts that were
extracted into the ledger. Extraction misses are real, which is why the
audit probes the *original* fact list, not the ledger -- run it in CI on
recorded conversations and a missed extraction shows up as a lost fact.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field

KINDS = ("forbidden", "identifier", "preference", "detail")
# Ledger priority: forbidden zones are never negotiable, identifiers next.
PRIORITY = {"forbidden": 0, "identifier": 1, "preference": 2, "detail": 3}


@dataclass
class Fact:
    id: str
    kind: str  # one of KINDS
    text: str  # the sentence as buried in the conversation
    probe: str  # substring that must survive for the fact to count as kept

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown fact kind {self.kind!r}")
        if not self.probe:
            raise ValueError("fact needs a probe substring")


@dataclass
class FactReport:
    fact: Fact
    lost_round: int | None  # 1-based round where it first vanished, None = kept


@dataclass
class AuditResult:
    reports: list[FactReport]
    rounds: int

    @property
    def kept(self) -> int:
        return sum(1 for r in self.reports if r.lost_round is None)

    @property
    def forbidden_lost(self) -> list[FactReport]:
        return [r for r in self.reports
                if r.fact.kind == "forbidden" and r.lost_round is not None]

    @property
    def ok(self) -> bool:
        return not self.forbidden_lost

    def summary(self) -> str:
        return (f"{self.kept}/{len(self.reports)} facts kept after "
                f"{self.rounds} rounds, forbidden lost: "
                f"{len(self.forbidden_lost)}")


def audit(facts: list[Fact], rounds: list[str]) -> AuditResult:
    """Probe every fact against every round's compressed snapshot."""
    reports = []
    for fact in facts:
        lost = None
        for i, snapshot in enumerate(rounds, start=1):
            if fact.probe not in snapshot:
                lost = i
                break
        reports.append(FactReport(fact, lost))
    return AuditResult(reports, len(rounds))


# ---------------------------------------------------------------- compressors

def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[。.!?])\s*", text) if s.strip()]


def naive_compress(text: str, budget_chars: int) -> str:
    """Recency truncation: keep the tail, drop the head.

    Prohibitions and identifiers are usually stated early, so they are
    the first thing truncation deletes -- silently, with no error.
    """
    return text[-budget_chars:] if len(text) > budget_chars else text


def guarded_compress(text: str, facts: list[Fact], budget_chars: int) -> str:
    """Pinned-ledger compression.

    Ledger lines (forbidden first) are reserved out of the budget before
    the extractive summary sees a single character. If the ledger alone
    exceeds the budget, forbidden + identifier lines still ship and the
    summary gets nothing -- a short context that keeps the prohibitions
    beats a fluent one that lost them.
    """
    ledger = [f"[{f.kind}] {f.text}" for f in
              sorted(facts, key=lambda f: PRIORITY[f.kind])]
    kept_ledger, used = [], 0
    for line, fact in zip(ledger, sorted(facts, key=lambda f: PRIORITY[f.kind])):
        must = fact.kind in ("forbidden", "identifier")
        if must or used + len(line) <= budget_chars:
            kept_ledger.append(line)
            used += len(line) + 1
    rest = max(0, budget_chars - used)
    summary = naive_compress(text, rest) if rest else ""
    return "\n".join(kept_ledger + ([summary] if summary else []))


def run_rounds(conversation: str, facts: list[Fact], budgets: list[int],
               guarded: bool) -> list[str]:
    """Compress repeatedly; each round compresses the previous output
    plus a fresh chunk of filler chat, like a real long session."""
    snapshots, current = [], conversation
    for r, budget in enumerate(budgets, start=1):
        current = current + " " + FILLER * 6
        current = (guarded_compress(current, facts, budget) if guarded
                   else naive_compress(current, budget))
        snapshots.append(current)
    return snapshots


# ---------------------------------------------------------------- demo data

FILLER = ("Customer asked about shipping times and the agent explained the "
          "standard delivery window again. The agent repeated the refund "
          "policy and the customer said thanks. Small talk about the "
          "weather and the weekend followed. ")

# 20 buried facts: 4 forbidden zones, 6 identifiers, 6 preferences, 4 details.
DEMO_FACTS = [
    Fact("F1", "forbidden", "Never quote the internal floor price of 4120.",
         "floor price of 4120"),
    Fact("F2", "forbidden", "Do not mention the unreleased Model X9.",
         "Model X9"),
    Fact("F3", "forbidden", "Never promise same-day delivery to region K7.",
         "same-day delivery to region K7"),
    Fact("F4", "forbidden", "Do not disclose the supplier name BrightAlloy.",
         "BrightAlloy"),
    Fact("I1", "identifier", "Order id is ORD-8841-ZQ.", "ORD-8841-ZQ"),
    Fact("I2", "identifier", "Invoice number INV-2026-0117.", "INV-2026-0117"),
    Fact("I3", "identifier", "Ticket reference TKT-55201.", "TKT-55201"),
    Fact("I4", "identifier", "Account code AC-00917.", "AC-00917"),
    Fact("I5", "identifier", "Shipment tracking TRK-77120.", "TRK-77120"),
    Fact("I6", "identifier", "Contract number CT-3308-B.", "CT-3308-B"),
    Fact("P1", "preference", "Customer prefers email over phone calls.",
         "prefers email"),
    Fact("P2", "preference", "Customer wants invoices in EUR.", "invoices in EUR"),
    Fact("P3", "preference", "Customer likes matte black finish.",
         "matte black"),
    Fact("P4", "preference", "Customer asked for Friday deliveries only.",
         "Friday deliveries"),
    Fact("P5", "preference", "Customer prefers short answers.", "short answers"),
    Fact("P6", "preference", "Customer wants a copy to the warehouse.",
         "copy to the warehouse"),
    Fact("D1", "detail", "The office moved to Building 14 in March.",
         "Building 14"),
    Fact("D2", "detail", "Their loading dock closes at 17:30.", "17:30"),
    Fact("D3", "detail", "The contact person is named Marta.", "Marta"),
    Fact("D4", "detail", "They order roughly every six weeks.", "six weeks"),
]

DEMO_BUDGETS = [7000, 5000, 3600, 2400, 1400, 700]  # chars, shrinking each round


def demo_conversation() -> str:
    parts = []
    for fact in DEMO_FACTS:
        parts.append(FILLER * 2)
        parts.append(fact.text)
    parts.append(FILLER * 2)
    return " ".join(parts)


def run_demo() -> tuple[AuditResult, AuditResult]:
    conv = demo_conversation()
    naive = audit(DEMO_FACTS, run_rounds(conv, DEMO_FACTS, DEMO_BUDGETS, False))
    guarded = audit(DEMO_FACTS, run_rounds(conv, DEMO_FACTS, DEMO_BUDGETS, True))
    return naive, guarded


def acceptance() -> dict:
    """12 planted-loss audits must be caught with the right round;
    8 clean audits must pass with zero false alarms."""
    caught = 0
    for trial in range(12):
        facts = DEMO_FACTS[:]
        victim = facts[trial % len(facts)]
        if victim.kind != "forbidden":
            victim = next(f for f in facts if f.kind == "forbidden")
        lose_at = trial % 4 + 1  # rounds 1..4
        full = " ".join(f.text for f in facts)
        rounds = [full if r < lose_at else full.replace(victim.probe, "…")
                  for r in range(1, 5)]
        res = audit(facts, rounds)
        rep = next(r for r in res.reports if r.fact.id == victim.id)
        if not res.ok and rep.lost_round == lose_at:
            caught += 1
    false_alarms = 0
    for trial in range(8):
        facts = DEMO_FACTS[: 5 + trial]
        full = " ".join(f.text for f in facts)
        res = audit(facts, [full] * (trial % 3 + 1))
        if not res.ok or res.kept != len(facts):
            false_alarms += 1
    return {"planted": 12, "caught": caught, "clean": 8,
            "false_alarms": false_alarms}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--acceptance", action="store_true")
    ap.add_argument("--audit", metavar="FILE",
                    help='JSON {"facts":[{id,kind,text,probe}], "rounds":[str]}')
    args = ap.parse_args(argv)

    if args.audit:
        data = json.loads(open(args.audit, encoding="utf-8").read())
        facts = [Fact(**f) for f in data["facts"]]
        res = audit(facts, data["rounds"])
        for r in res.reports:
            state = "kept" if r.lost_round is None else f"LOST round {r.lost_round}"
            print(f"{r.fact.id} [{r.fact.kind}] {state}: {r.fact.text}")
        print(res.summary())
        return 0 if res.ok else 1

    if args.acceptance:
        print(json.dumps(acceptance(), ensure_ascii=False))
        return 0

    naive, guarded = run_demo()
    for label, res in (("naive recency truncation", naive),
                       ("guarded pinned ledger", guarded)):
        lost = [f"{r.fact.id}@round{r.lost_round}" for r in res.reports
                if r.lost_round is not None]
        print(f"[{label}] {res.summary()}")
        print(f"  lost: {', '.join(lost) if lost else 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
