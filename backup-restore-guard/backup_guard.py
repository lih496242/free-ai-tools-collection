#!/usr/bin/env python3
"""backup-restore-guard: a green "backup succeeded" log proves nothing.

The only proof a backup works is restoring it somewhere isolated and
checking the restored copy against a manifest taken from the source:
schema fingerprint, per-table row counts, per-table content checksums,
foreign keys, integrity, and key business queries (e.g. paid-order sum).

Stdlib only (sqlite3). For other databases keep the same manifest shape
and swap the restore step; this file deliberately does not pretend a
SQLite drill covers Postgres/MySQL.
"""
import argparse, hashlib, json, shutil, sqlite3, sys, tempfile
from pathlib import Path


def _tables(conn):
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _schema_fingerprint(conn):
    rows = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
    norm = "\n".join("|".join("" if c is None else " ".join(str(c).split())
                               for c in r) for r in rows)
    return hashlib.sha256(norm.encode()).hexdigest()


def _table_checksum(conn, table):
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    order = ", ".join(f'"{c}"' for c in cols)
    h = hashlib.sha256()
    n = 0
    for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY {order}'):
        h.update(repr(row).encode()); h.update(b"\n"); n += 1
    return n, h.hexdigest()


def make_manifest(db_path, key_queries=None):
    """Snapshot what a correct restore must reproduce. Store this NEXT TO
    the backup (or better: somewhere the backup job cannot rewrite)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = {}
        for t in _tables(conn):
            n, digest = _table_checksum(conn, t)
            tables[t] = {"rows": n, "sha256": digest}
        queries = {}
        for name, sql in (key_queries or {}).items():
            queries[name] = {"sql": sql, "value": conn.execute(sql).fetchone()[0]}
        return {"schema_sha256": _schema_fingerprint(conn),
                "tables": tables, "key_queries": queries}
    finally:
        conn.close()


def backup_db(src_path, dst_path):
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close(); src.close()


def verify_restore(backup_path, manifest):
    """Restore = copy to an isolated temp file and interrogate THAT copy.
    Returns (ok, issues) where each issue is a stable machine code."""
    issues = []
    backup_path = Path(backup_path)
    if not backup_path.exists() or backup_path.stat().st_size == 0:
        return False, ["backup_missing_or_empty"]
    with tempfile.TemporaryDirectory() as td:
        restored = Path(td) / "restored.db"
        shutil.copyfile(backup_path, restored)
        try:
            conn = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
            try:
                integrity = [r[0] for r in conn.execute("PRAGMA integrity_check")]
                if integrity != ["ok"]:
                    issues.append("integrity_check_failed")
                if conn.execute("PRAGMA foreign_key_check").fetchall():
                    issues.append("foreign_key_broken")
                present = set(_tables(conn))
                expected = set(manifest["tables"])
                for t in sorted(expected - present):
                    issues.append(f"table_missing:{t}")
                for t in sorted(present - expected):
                    issues.append(f"table_unexpected:{t}")
                if present == expected and \
                        _schema_fingerprint(conn) != manifest["schema_sha256"]:
                    issues.append("schema_mismatch")
                for t in sorted(expected & present):
                    n, digest = _table_checksum(conn, t)
                    want = manifest["tables"][t]
                    if n != want["rows"]:
                        issues.append(f"row_count_mismatch:{t}:{n}!={want['rows']}")
                    elif digest != want["sha256"]:
                        issues.append(f"checksum_mismatch:{t}")
                for name, q in manifest.get("key_queries", {}).items():
                    try:
                        got = conn.execute(q["sql"]).fetchone()[0]
                    except sqlite3.Error:
                        issues.append(f"key_query_failed:{name}"); continue
                    if got != q["value"]:
                        issues.append(f"key_query_mismatch:{name}:{got}!={q['value']}")
            finally:
                conn.close()
        except sqlite3.DatabaseError:
            issues.append("not_a_database_or_corrupt")
    return not issues, issues


def log_only_check(backup_path):
    """What most teams actually check: file exists and is non-empty.
    Kept here so the demo can show how often it says green on garbage."""
    p = Path(backup_path)
    return p.exists() and p.stat().st_size > 0


KEY_QUERIES = {
    "paid_order_total_cents":
        "SELECT COALESCE(SUM(amount_cents),0) FROM orders WHERE status='paid'",
    "active_users":
        "SELECT COUNT(*) FROM users WHERE active=1",
}


def build_demo_db(path, users=50, orders=200):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT, active INTEGER);
        CREATE TABLE orders(id INTEGER PRIMARY KEY,
            user_id INTEGER REFERENCES users(id),
            amount_cents INTEGER, status TEXT);
    """)
    conn.executemany("INSERT INTO users VALUES (?,?,?)",
                     [(i, f"user-{i}", 1 if i % 5 else 0)
                      for i in range(1, users + 1)])
    conn.executemany("INSERT INTO orders VALUES (?,?,?,?)",
                     [(i, (i % users) + 1, 100 + (i * 37) % 9000,
                       "paid" if i % 3 else "pending")
                      for i in range(1, orders + 1)])
    conn.commit(); conn.close()


def _mutate(path, sql):
    conn = sqlite3.connect(path); conn.execute(sql); conn.commit(); conn.close()


def demo_scenarios(workdir):
    """12 ways a backup can be green in the log and useless on restore,
    plus the clean backup. Returns list of (name, path, manifest)."""
    workdir = Path(workdir); workdir.mkdir(parents=True, exist_ok=True)
    src = workdir / "prod.db"; build_demo_db(src)
    manifest = make_manifest(src, KEY_QUERIES)
    good = workdir / "good.db"; backup_db(src, good)
    cases = [("clean", good)]

    def variant(name, fn):
        p = workdir / f"{name}.db"; shutil.copyfile(good, p); fn(p)
        cases.append((name, p))

    variant("empty_tables", lambda p: (_mutate(p, "DELETE FROM orders"),
                                       _mutate(p, "DELETE FROM users")))
    variant("missing_table", lambda p: _mutate(p, "DROP TABLE orders"))
    variant("rows_deleted", lambda p: _mutate(p, "DELETE FROM orders WHERE id>150"))
    variant("amount_tampered", lambda p: _mutate(
        p, "UPDATE orders SET amount_cents=amount_cents+1 WHERE id=7"))
    variant("status_flipped", lambda p: _mutate(
        p, "UPDATE orders SET status='paid' WHERE status='pending'"))
    variant("schema_drift", lambda p: _mutate(
        p, "ALTER TABLE users ADD COLUMN nickname TEXT"))
    variant("fk_broken", lambda p: _mutate(
        p, "INSERT INTO orders VALUES (9999, 424242, 500, 'paid')"))
    variant("stale_backup", lambda p: _mutate(
        p, "DELETE FROM orders WHERE id>100"))  # yesterday's copy, today's manifest

    trunc = workdir / "truncated.db"
    trunc.write_bytes(good.read_bytes()[: len(good.read_bytes()) // 3])
    cases.append(("truncated", trunc))
    garbage = workdir / "garbage.db"
    garbage.write_bytes(b"backup ok\n" * 512)
    cases.append(("garbage_bytes", garbage))
    empty = workdir / "zero_byte.db"; empty.write_bytes(b"")
    cases.append(("zero_byte", empty))
    header_only = workdir / "header_only.db"
    _c = sqlite3.connect(header_only)
    _c.execute("CREATE TABLE _t(x)"); _c.execute("DROP TABLE _t")
    _c.commit(); _c.close()  # valid sqlite file, zero tables
    cases.append(("valid_but_no_tables", header_only))
    return cases, manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--make-manifest", metavar="DB")
    ap.add_argument("--verify", nargs=2, metavar=("BACKUP", "MANIFEST_JSON"))
    args = ap.parse_args(argv)
    if args.make_manifest:
        print(json.dumps(make_manifest(args.make_manifest, KEY_QUERIES),
                         indent=1, ensure_ascii=False)); return 0
    if args.verify:
        manifest = json.loads(Path(args.verify[1]).read_text())
        ok, issues = verify_restore(args.verify[0], manifest)
        print("RESTORE OK" if ok else "RESTORE FAILED: " + ", ".join(issues))
        return 0 if ok else 1
    # demo
    with tempfile.TemporaryDirectory() as td:
        cases, manifest = demo_scenarios(td)
        bad = [c for c in cases if c[0] != "clean"]
        log_green = sum(1 for _, p in bad if log_only_check(p))
        caught = 0
        for name, p in cases:
            ok, issues = verify_restore(p, manifest)
            if name != "clean" and not ok:
                caught += 1
            print(f"{name:22s} log-check={'GREEN' if log_only_check(p) else 'red  '} "
                  f"restore={'OK' if ok else 'FAILED ' + ','.join(issues[:3])}")
        print(f"\nbad backups: {len(bad)}, log-only check called {log_green} of them "
              f"GREEN, restore drill caught {caught}/{len(bad)}, "
              f"clean backup passed: {verify_restore(cases[0][1], manifest)[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
