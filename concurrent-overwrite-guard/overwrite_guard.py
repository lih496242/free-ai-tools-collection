#!/usr/bin/env python3
"""concurrent-overwrite-guard: stop lost updates when two editors save at once.

The classic lost-update bug: Alice and Bob both open order #7 (version 3).
Alice changes the address and saves -- success.  Bob, still looking at
version 3, changes the phone number and saves the whole form -- success.
Alice's address change is gone, and both of them saw a green tick.

Checking ``updated_at`` does not fix this (same-second saves, clock skew,
and it says nothing about *which* fields collided).  This guard does the
thing that actually works, in three layers:

1. **Optimistic locking (CAS).**  Every row carries a ``version``.  A save
   is ``UPDATE ... SET ..., version=version+1 WHERE id=? AND version=?`` --
   it only lands if nobody else saved since you loaded.  Zero rows changed
   means conflict, never a silent overwrite.
2. **Field-level rebase.**  A conflict is not automatically a dead end.
   If Alice changed ``address`` and Bob changed ``phone``, Bob's edit can
   be replayed onto the new version and both survive.  Only edits to the
   *same* field with different values are real conflicts, and those are
   reported field by field (yours / theirs / base) instead of guessed.
3. **Delete-vs-edit is a conflict too.**  Saving a stale copy of a row
   somebody deleted must not resurrect it, and deleting a row somebody
   just edited must not silently throw their edit away.

``audit_edits()`` replays a recorded edit log (who loaded which version,
who saved what) and locates every lost update in it, so you can prove the
bug exists in your current system before you change anything.  Exit code
1 when a lost update is found, for CI / cron.

Stdlib only (sqlite3).  The store here is SQLite, but the CAS statement is
the same shape in Postgres/MySQL: one UPDATE, version in the WHERE.
"""
import argparse
import json
import sqlite3
import sys
import threading
from dataclasses import dataclass, field as dc_field


@dataclass
class Conflict:
    field: str
    base: object = None
    yours: object = None
    theirs: object = None

    def as_dict(self):
        return {"field": self.field, "base": self.base,
                "yours": self.yours, "theirs": self.theirs}


@dataclass
class SaveResult:
    status: str                 # saved | rebased | conflict | deleted | missing
    version: int = 0            # version after save (or current version)
    conflicts: list = dc_field(default_factory=list)
    merged_fields: list = dc_field(default_factory=list)
    current: dict = dc_field(default_factory=dict)

    def as_dict(self):
        return {"status": self.status, "version": self.version,
                "conflicts": [c.as_dict() for c in self.conflicts],
                "merged_fields": self.merged_fields, "current": self.current}


class GuardedStore:
    """Rows are dicts; every row has an integer version starting at 1."""

    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()  # one connection, many editor threads
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS rows "
            "(id TEXT PRIMARY KEY, version INTEGER NOT NULL, data TEXT NOT NULL)")

    def _create(self, row_id, data):
        try:
            self.db.execute("INSERT INTO rows VALUES (?,?,?)",
                            (row_id, 1, json.dumps(data, ensure_ascii=False)))
            self.db.commit()
        except sqlite3.IntegrityError:
            return SaveResult("conflict", version=self._load(row_id)[1])
        return SaveResult("saved", version=1, current=dict(data))

    def _load(self, row_id):
        """Return (data, version) or (None, 0) when the row does not exist."""
        r = self.db.execute("SELECT version, data FROM rows WHERE id=?",
                            (row_id,)).fetchone()
        if r is None:
            return None, 0
        return json.loads(r[1]), r[0]

    def _save(self, row_id, base_data, base_version, changes):
        """Save ``changes`` made against (base_data, base_version).

        Fast path: nobody saved since you loaded -> CAS lands.
        Slow path: somebody did -> rebase field by field; disjoint fields
        merge, same-field different-value edits come back as conflicts
        and *nothing* is written.
        """
        cur_data, cur_version = self._load(row_id)
        if cur_data is None:
            # Deleted (or never existed) since you loaded: do not resurrect.
            return SaveResult("deleted" if base_version else "missing")
        if cur_version == base_version:
            new_data = dict(base_data)
            new_data.update(changes)
            return self._cas(row_id, base_version, new_data,
                             merged=sorted(changes))
        # Somebody saved in between: work out what they changed.
        theirs = {k: v for k, v in cur_data.items()
                  if base_data.get(k) != v}
        theirs.update({k: None for k in base_data if k not in cur_data})
        conflicts, merged = [], {}
        for k, v in changes.items():
            if k in theirs and theirs[k] != v:
                conflicts.append(Conflict(k, base_data.get(k), v, theirs[k]))
            elif k in theirs:
                pass                      # both made the same edit: fine
            else:
                merged[k] = v             # disjoint field: rebase it
        if conflicts:
            return SaveResult("conflict", version=cur_version,
                              conflicts=conflicts, current=dict(cur_data))
        if not merged:
            return SaveResult("rebased", version=cur_version,
                              current=dict(cur_data))
        new_data = dict(cur_data)
        new_data.update(merged)
        return self._cas(row_id, cur_version, new_data,
                         merged=sorted(merged), rebased=True)

    def create(self, row_id, data):
        with self._lock:
            return self._create(row_id, data)

    def load(self, row_id):
        with self._lock:
            return self._load(row_id)

    def save(self, row_id, base_data, base_version, changes):
        with self._lock:
            return self._save(row_id, base_data, base_version, changes)

    def delete(self, row_id, base_version):
        with self._lock:
            return self._delete(row_id, base_version)

    def _cas(self, row_id, expect_version, new_data, merged, rebased=False):
        cur = self.db.execute(
            "UPDATE rows SET version=version+1, data=? "
            "WHERE id=? AND version=?",
            (json.dumps(new_data, ensure_ascii=False), row_id, expect_version))
        self.db.commit()
        if cur.rowcount == 0:             # lost a race between load and CAS
            data, version = self._load(row_id)
            return SaveResult("conflict", version=version,
                              current=data or {})
        return SaveResult("rebased" if rebased else "saved",
                          version=expect_version + 1,
                          merged_fields=merged, current=dict(new_data))

    def _delete(self, row_id, base_version):
        """Delete only the version you actually saw."""
        cur_data, cur_version = self._load(row_id)
        if cur_data is None:
            return SaveResult("missing")
        if cur_version != base_version:
            return SaveResult("conflict", version=cur_version,
                              current=dict(cur_data))
        cur = self.db.execute(
            "DELETE FROM rows WHERE id=? AND version=?",
            (row_id, base_version))
        self.db.commit()
        if cur.rowcount == 0:
            data, version = self._load(row_id)
            return SaveResult("conflict", version=version, current=data or {})
        return SaveResult("deleted", version=cur_version)


def naive_save(store_data, changes):
    """The bug, for comparison: whole-form last-write-wins, no version."""
    out = dict(store_data)
    out.update(changes)
    return out


def audit_edits(events):
    """Replay an edit log and locate lost updates.

    Each event: {"actor", "row", "base_version", "saved_version",
    "fields": [names changed]}.  A save whose base_version is behind the
    row's current version overwrote whatever landed in between; the fields
    it clobbered are the ones changed by the intervening saves that it did
    not itself intend to change... plus, for whole-form saves, every field
    it carried.  We flag it when intervening fields exist.
    """
    findings = []
    current = {}      # row -> (version, {field: (actor, version)})
    for i, e in enumerate(events):
        row = e["row"]
        version, field_owner = current.get(row, (0, {}))
        if e["base_version"] < version:
            clobbered = sorted(
                f for f, (actor, v) in field_owner.items()
                if v > e["base_version"] and actor != e["actor"])
            if clobbered:
                findings.append({
                    "index": i, "actor": e["actor"], "row": row,
                    "base_version": e["base_version"],
                    "current_version": version,
                    "clobbered_fields": clobbered,
                    "overwrote": sorted({field_owner[f][0]
                                         for f in clobbered}),
                })
        new_version = max(version, e.get("saved_version", version + 1))
        for f in e.get("fields", []):
            field_owner[f] = (e["actor"], new_version)
        current[row] = (new_version, field_owner)
    return findings


def simulate(editors=2, fields_per_editor=1):
    """Deterministic demo numbers: N editors load v1, all save in turn.

    Naive whole-form saves: every editor after the first clobbers the
    previous ones' fields.  Guarded: disjoint fields all rebase through,
    so nothing is lost; same-field edits surface as conflicts instead.
    """
    base = {f"f{i}": "base" for i in range(editors * fields_per_editor)}
    # naive: each editor saves their whole (stale) copy + their change
    naive = dict(base)
    for e in range(editors):
        stale = dict(base)
        for j in range(fields_per_editor):
            stale[f"f{e * fields_per_editor + j}"] = f"editor{e}"
        naive = naive_save(naive, stale)
    naive_kept = sum(1 for v in naive.values() if v != "base")
    # guarded
    store = GuardedStore()
    store.create("row", base)
    statuses = []
    for e in range(editors):
        changes = {f"f{e * fields_per_editor + j}": f"editor{e}"
                   for j in range(fields_per_editor)}
        r = store.save("row", base, 1, changes)
        statuses.append(r.status)
    final, version = store.load("row")
    guard_kept = sum(1 for v in final.values() if v != "base")
    total = editors * fields_per_editor
    return {"editors": editors, "fields": total,
            "naive_kept": naive_kept, "naive_lost": total - naive_kept,
            "guard_kept": guard_kept, "guard_lost": total - guard_kept,
            "guard_statuses": statuses, "final_version": version}


def demo():
    print("两个人都保存成功，内容却没了？")
    store = GuardedStore()
    store.create("order-7", {"address": "旧地址", "phone": "13800000000",
                             "note": ""})
    alice_base, alice_v = store.load("order-7")
    bob_base, bob_v = store.load("order-7")
    r1 = store.save("order-7", alice_base, alice_v, {"address": "新地址A"})
    print(f"小A 改地址保存: {r1.status} -> v{r1.version}")
    r2 = store.save("order-7", bob_base, bob_v, {"phone": "13911111111"})
    print(f"小B 改电话保存(基于旧版): {r2.status} -> v{r2.version} "
          f"合并字段 {r2.merged_fields}")
    data, v = store.load("order-7")
    print(f"最终 v{v}: {data}  <- 两个人的修改都在")
    # same field, different values: a real conflict, reported not guessed
    carol_base, carol_v = store.load("order-7")
    store.save("order-7", carol_base, carol_v, {"address": "地址C"})
    r3 = store.save("order-7", bob_base, bob_v, {"address": "地址B"})
    print(f"小B 又拿旧版改地址: {r3.status} "
          f"{[c.as_dict() for c in r3.conflicts]}")
    for n in (2, 5, 10):
        s = simulate(editors=n)
        print(f"{n} 人同改一张单(各改1字段): 无守卫丢 {s['naive_lost']}/{s['fields']} "
              f"守卫丢 {s['guard_lost']}/{s['fields']}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--demo", action="store_true")
    p.add_argument("--audit", metavar="FILE",
                   help="JSON list of edit events; exit 1 if a lost "
                        "update is found")
    args = p.parse_args(argv)
    if args.audit:
        with open(args.audit, encoding="utf-8") as fh:
            events = json.load(fh)
        findings = audit_edits(events)
        for f in findings:
            print(f"LOST UPDATE row={f['row']} actor={f['actor']} "
                  f"base v{f['base_version']} < current v{f['current_version']} "
                  f"clobbered {f['clobbered_fields']} "
                  f"(was {f['overwrote']}'s edit)")
        print(f"{len(findings)} lost update(s) in {len(events)} saves")
        return 1 if findings else 0
    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
