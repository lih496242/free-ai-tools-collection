#!/usr/bin/env python3
"""Migration rollback rehearsal guard.

Rehearse a schema migration on a copy of your database, inject a failure
at each dangerous moment (after ADD COLUMN, mid-backfill, while building
an index), roll back, and then *prove* the rollback worked:

  1. schema fingerprint identical to before the migration
  2. row checksum identical (no half-backfilled values left behind)
  3. foreign keys still pass
  4. the OLD application code can still read every row

"Rollback succeeded" printed by a migration tool only means the tool
stopped. The classic production surprise is a green checkmark on the
left and the old code crashing on the right because a renamed column,
a half-filled NOT NULL, or a leftover index/trigger stayed behind.

Guarded mode runs the whole migration in ONE transaction (SQLite DDL is
transactional) and verifies the four proofs after rollback; if any proof
fails it restores from a pre-migration snapshot file instead of trusting
the rollback. Naive mode autocommits each statement, the way hand-run
migration scripts usually do, so you can see what a mid-way failure
actually leaves behind.

Stdlib only. No network, no real credentials.

Usage:
  python3 rollback_guard.py --demo
  python3 rollback_guard.py --audit report.json   # exit 1 if any proof failed
"""
import argparse, hashlib, json, os, shutil, sqlite3, sys, tempfile

# ---------------------------------------------------------------- schema v1
V1_DDL = [
    "CREATE TABLE users(id INTEGER PRIMARY KEY, email TEXT NOT NULL, name TEXT)",
    "CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), amount_cents INTEGER NOT NULL)",
]
SEED_USERS = [(i, f"user{i}@example.com", f"User {i}") for i in range(1, 51)]
SEED_ORDERS = [(i, (i % 50) + 1, 1000 + i * 7) for i in range(1, 201)]

# The migration under rehearsal: add status, backfill it, rename email,
# build an index. Each step is a list of statements; failure can be
# injected after any step (and mid-backfill, see FAIL_POINTS).
MIGRATION = [
    ("add_column", ["ALTER TABLE users ADD COLUMN status TEXT"]),
    ("backfill", ["UPDATE users SET status='active' WHERE id<=25",
                  "UPDATE users SET status='invited' WHERE id>25"]),
    ("rename_email", ["ALTER TABLE users RENAME COLUMN email TO email_address"]),
    ("index", ["CREATE INDEX idx_users_status ON users(status)"]),
]
FAIL_POINTS = ["after_add_column", "mid_backfill", "after_rename", "during_index"]
FAIL_AFTER_STEP = {"after_add_column": 0, "mid_backfill": 1, "after_rename": 2, "during_index": 3}


def make_db(path):
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys=ON")
    for ddl in V1_DDL:
        con.execute(ddl)
    con.executemany("INSERT INTO users VALUES(?,?,?)", SEED_USERS)
    con.executemany("INSERT INTO orders VALUES(?,?,?)", SEED_ORDERS)
    con.commit(); con.close()


def schema_fingerprint(con):
    rows = con.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    ).fetchall()
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:16], rows


def row_checksum(con):
    h = hashlib.sha256()
    for tbl in ("users", "orders"):
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({tbl})")]
        # checksum over the v1 columns only, so a leftover new column is
        # caught by the schema fingerprint, not double-counted here
        v1 = [c for c in cols if c in ("id", "email", "name", "user_id", "amount_cents")]
        for row in con.execute(f"SELECT {','.join(v1)} FROM {tbl} ORDER BY id"):
            h.update(repr(row).encode())
    return h.hexdigest()[:16]


def old_code_reads(con):
    """What the previous release does on every request. Returns rows read."""
    try:
        n = con.execute("SELECT COUNT(*) FROM users WHERE email LIKE '%@example.com'").fetchone()[0]
        m = con.execute("SELECT COUNT(*) FROM orders o JOIN users u ON u.id=o.user_id").fetchone()[0]
        return n + m
    except sqlite3.Error:
        return -1


def proofs(con, before):
    fp, _ = schema_fingerprint(con)
    fk = con.execute("PRAGMA foreign_key_check").fetchall()
    reads = old_code_reads(con)
    return {
        "schema_same": fp == before["fingerprint"],
        "rows_same": row_checksum(con) == before["checksum"],
        "fk_ok": len(fk) == 0,
        "old_code_reads": reads,
        "old_code_ok": reads == before["old_reads"],
    }


def snapshot(con):
    fp, rows = schema_fingerprint(con)
    return {"fingerprint": fp, "checksum": row_checksum(con),
            "old_reads": old_code_reads(con), "objects": [r[1] for r in rows]}


def schema_diffs(con, before_objects):
    _, rows = schema_fingerprint(con)
    now = {r[1]: r[3] for r in rows}
    diffs = []
    for name in now:
        if name not in before_objects:
            diffs.append(f"leftover object: {name}")
    for name in before_objects:
        if name not in now:
            diffs.append(f"missing object: {name}")
    cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
    if "status" in cols:
        diffs.append("leftover column: users.status")
    if "email_address" in cols and "email" not in cols:
        diffs.append("column renamed away: users.email -> email_address (old code breaks)")
    return diffs


def run_migration(con, fail_point, guarded):
    """Apply MIGRATION, raising at fail_point. Guarded = one transaction."""
    fail_step = FAIL_AFTER_STEP[fail_point] if fail_point else None
    if guarded:
        con.execute("BEGIN")
    try:
        for i, (name, stmts) in enumerate(MIGRATION):
            for j, sql in enumerate(stmts):
                con.execute(sql)
                if fail_point == "mid_backfill" and name == "backfill" and j == 0:
                    raise RuntimeError("injected failure: mid_backfill")
                if not guarded:
                    con.commit()  # naive: every statement sticks immediately
            if fail_step is not None and i == fail_step and fail_point != "mid_backfill":
                raise RuntimeError(f"injected failure: {fail_point}")
        if guarded:
            con.commit()
        return None
    except RuntimeError as e:
        if guarded:
            con.rollback()
        return str(e)


def rehearse(fail_point, guarded, workdir):
    path = os.path.join(workdir, f"{'guarded' if guarded else 'naive'}-{fail_point or 'clean'}.db")
    make_db(path)
    con = sqlite3.connect(path)
    con.isolation_level = None  # we drive transactions explicitly
    con.execute("PRAGMA foreign_keys=ON")
    before = snapshot(con)
    # pre-migration snapshot file: the guard's last resort
    snap_path = path + ".snap"
    shutil.copyfile(path, snap_path)

    err = run_migration(con, fail_point, guarded)
    p = proofs(con, before)
    restored = False
    if guarded and err and not all([p["schema_same"], p["rows_same"], p["fk_ok"], p["old_code_ok"]]):
        con.close()
        shutil.copyfile(snap_path, path)  # rollback lied; restore snapshot
        con = sqlite3.connect(path); con.isolation_level = None
        p = proofs(con, before)
        restored = True
    diffs = schema_diffs(con, before["objects"]) if err else []
    con.close()
    return {"fail_point": fail_point, "guarded": guarded, "error": err,
            "proofs": p, "diffs": diffs, "restored_from_snapshot": restored,
            "clean": bool(err) and all([p["schema_same"], p["rows_same"], p["fk_ok"], p["old_code_ok"]])}


def demo():
    with tempfile.TemporaryDirectory() as td:
        print("迁移回滚演练：50 用户 / 200 订单，加列→回填→改名→建索引，四处注入失败\n")
        results = {}
        for guarded in (False, True):
            label = "🟢 守卫（单事务+四重证明+快照兜底）" if guarded else "🔴 无守卫（逐句 autocommit）"
            print(label)
            total_diffs = 0
            for fp in FAIL_POINTS:
                r = rehearse(fp, guarded, td)
                total_diffs += len(r["diffs"])
                p = r["proofs"]
                print(f"  {fp:18s} 回滚后 schema_same={p['schema_same']} rows_same={p['rows_same']} "
                      f"fk_ok={p['fk_ok']} 旧代码读={p['old_code_reads']} 残留差异={len(r['diffs'])}"
                      + (f" {r['diffs']}" if r["diffs"] else ""))
            results[guarded] = total_diffs
            print(f"  合计残留差异：{total_diffs}\n")
        clean = rehearse(None, True, td)
        print(f"干净迁移（不注入失败）：error={clean['error']}，新列/新名/索引全部落地，旧代码读={clean['proofs']['old_code_reads']}（改名后旧代码本就该升级，这是预期）")
        return results


def audit(report_path):
    data = json.load(open(report_path))
    bad = []
    for entry in data.get("rehearsals", []):
        p = entry.get("proofs", {})
        failed = [k for k in ("schema_same", "rows_same", "fk_ok", "old_code_ok") if not p.get(k)]
        if entry.get("error") and failed:
            bad.append({"fail_point": entry.get("fail_point"), "failed_proofs": failed,
                        "diffs": entry.get("diffs", [])})
    print(json.dumps({"unclean_rollbacks": bad, "count": len(bad)}, ensure_ascii=False, indent=2))
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--audit")
    a = ap.parse_args()
    if a.audit:
        sys.exit(audit(a.audit))
    demo()
