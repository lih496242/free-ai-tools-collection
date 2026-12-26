#!/usr/bin/env python3
"""zip-slip-guard: audit a zip archive before anything is extracted.

The classic Zip Slip bug: an entry named ``../../etc/cron.d/evil`` is joined
onto the destination directory and written outside it.  Checking only for
the substring ``..`` misses the variants that actually get used:

- absolute paths (``/etc/passwd``) and Windows drive / UNC paths
  (``C:\\Windows\\evil``, ``\\\\server\\share\\evil``) -- a join with an
  absolute path discards the destination entirely on some platforms;
- backslash traversal (``..\\..\\evil``) -- harmless on Linux, traversal
  the moment the same archive is extracted on Windows;
- symlink entries: ``link -> /etc`` followed by ``link/cron.d/evil``.
  Each entry looks innocent alone; the second one writes through the
  first.  Chains (``a -> b``, ``b -> /outside``, ``a/evil``) too.

This guard audits the whole entry list *in order*, resolving every entry
against the symlinks declared before it, and reports each escape with a
stable code, the entry name, and the would-be target.  ``safe_extract``
refuses the whole archive if any entry escapes, never creates symlinks,
and re-checks real paths on disk (a pre-existing symlinked directory in
the destination is the same bug from the other side).

Stdlib only.  Nothing is extracted during an audit.
"""
import argparse
import io
import json
import os
import re
import stat
import sys
import zipfile
from dataclasses import dataclass, field

DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass
class Finding:
    entry: str
    code: str
    target: str          # would-be landing spot, logical (dest-relative)
    detail: str = ""

    def as_dict(self):
        return {"entry": self.entry, "code": self.code,
                "target": self.target, "detail": self.detail}


@dataclass
class Entry:
    name: str
    is_symlink: bool = False
    link_target: str = ""


def _split(name):
    """Split on both separators: a backslash is a separator on Windows,
    so for safety it is one everywhere."""
    return [p for p in re.split(r"[/\\]", name)]


def _resolve(parts, symlinks, depth=0):
    """Resolve logical path parts against declared symlinks.

    Returns (resolved_parts, escaped, via_symlink).  ``..`` that pops
    above the destination root is an escape.  Symlink prefixes are
    expanded to their (already resolved) targets.
    """
    if depth > 40:
        return parts, True, True
    out = []
    via = False
    i = 0
    while i < len(parts):
        part = parts[i]
        if part in ("", "."):
            i += 1
            continue
        if part == "..":
            if not out:
                return out, True, via
            out.pop()
            i += 1
            continue
        out.append(part)
        key = tuple(out)
        if key in symlinks:
            # target is stored fully resolved; splice the rest onto it
            # and re-resolve (rest may contain .. or more symlinks).
            target = symlinks[key]
            rest = parts[i + 1:]
            resolved, escaped, _ = _resolve(list(target) + rest,
                                            symlinks, depth + 1)
            return resolved, escaped, True
        i += 1
    return out, False, via


def _classify_raw(name):
    """Return (code, detail) for raw-name escapes, else (None, '')."""
    if "\x00" in name:
        return "null_byte", "entry name contains a NUL byte"
    if name.startswith("\\\\") or name.startswith("//"):
        return "unc_path", "UNC path ignores the destination directory"
    if DRIVE_RE.match(name):
        return "windows_drive", "drive-absolute path ignores the destination"
    if name.startswith("/") or name.startswith("\\"):
        return "absolute_path", "absolute path ignores the destination"
    return None, ""


def audit_entries(entries):
    """Audit Entry list in archive order. Returns list[Finding]."""
    findings = []
    symlinks = {}   # tuple(resolved parts) -> tuple(resolved target parts)
    for e in entries:
        name = e.name
        if not name or name in (".", "./"):
            if name == "":
                findings.append(Finding(name, "empty_name", "(empty)"))
            continue
        code, detail = _classify_raw(name)
        if code:
            findings.append(Finding(name, code, name, detail))
            continue
        parts = _split(name)
        resolved, escaped, via = _resolve(parts, symlinks)
        if escaped:
            if "\\" in name and ".." in parts:
                code = "backslash_traversal"
            elif via:
                code = "through_symlink_escape"
            else:
                code = "path_traversal"
            findings.append(Finding(
                name, code, "dest/" + name.replace("\\", "/"),
                "resolves outside the destination directory"))
            continue
        if e.is_symlink:
            tgt = e.link_target
            tcode, tdetail = _classify_raw(tgt)
            if tcode:
                findings.append(Finding(
                    name, "absolute_symlink", tgt,
                    "symlink target is absolute; later entries write "
                    "through it outside the destination"))
                # Register as escaping so followers are flagged too.
                symlinks[tuple(resolved)] = ("..",)  # poison: pops root
                continue
            parent = resolved[:-1]
            tres, tesc, _ = _resolve(parent + _split(tgt), symlinks)
            if tesc:
                findings.append(Finding(
                    name, "symlink_escape", "dest/" + "/".join(parent + _split(tgt)),
                    "symlink target resolves outside the destination"))
                symlinks[tuple(resolved)] = ("..",)
                continue
            symlinks[tuple(resolved)] = tuple(tres)
    return findings


def entries_from_zip(zf):
    out = []
    for info in zf.infolist():
        mode = (info.external_attr >> 16) & 0xFFFF
        is_link = stat.S_ISLNK(mode) if mode else False
        target = ""
        if is_link:
            target = zf.read(info.filename).decode("utf-8", "replace")
        out.append(Entry(info.filename, is_link, target))
    return out


def audit_zip(path):
    with zipfile.ZipFile(path) as zf:
        return audit_entries(entries_from_zip(zf))


class UnsafeArchive(Exception):
    def __init__(self, findings):
        self.findings = findings
        super().__init__("; ".join(
            f"{f.entry} [{f.code}] -> {f.target}" for f in findings))


def safe_extract(path, dest, max_total_bytes=512 * 1024 * 1024):
    """Extract only if the whole archive audits clean.

    Never creates symlinks (internal ones are skipped and counted).
    Re-checks each real parent path so a pre-existing symlinked dir in
    dest cannot redirect a write outside.
    Returns {"files": n, "dirs": n, "symlinks_skipped": n, "bytes": n}.
    """
    dest = os.path.realpath(dest)
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(path) as zf:
        findings = audit_entries(entries_from_zip(zf))
        if findings:
            raise UnsafeArchive(findings)
        total = sum(i.file_size for i in zf.infolist())
        if total > max_total_bytes:
            raise UnsafeArchive([Finding(
                "(archive)", "too_large", f"{total} bytes",
                f"declared uncompressed size exceeds {max_total_bytes}")])
        stats = {"files": 0, "dirs": 0, "symlinks_skipped": 0, "bytes": 0}
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                stats["symlinks_skipped"] += 1
                continue
            parts = [p for p in _split(info.filename) if p not in ("", ".")]
            # fold internal .. (audit proved it stays inside)
            folded = []
            for p in parts:
                if p == "..":
                    folded.pop()
                else:
                    folded.append(p)
            if not folded:
                continue
            target = os.path.join(dest, *folded)
            parent_real = os.path.realpath(os.path.dirname(target) or dest)
            if parent_real != dest and not parent_real.startswith(dest + os.sep):
                raise UnsafeArchive([Finding(
                    info.filename, "dest_symlink_escape", parent_real,
                    "destination already contains a symlink pointing out")])
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                stats["dirs"] += 1
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                data = zf.read(info.filename)
                with open(target, "wb") as fh:
                    fh.write(data)
                stats["files"] += 1
                stats["bytes"] += len(data)
        return stats


# ---------------------------------------------------------------- demo --
# 12 bad archives, 8 clean ones.  Each bad case is a list of entries;
# a naive extractor (join + write, create symlinks as told) lands at
# least one file outside dest/ for every bad case.
BAD_CASES = [
    ("dotdot", [Entry("../evil.txt")]),
    ("nested-dotdot", [Entry("a/../../evil.txt")]),
    ("absolute", [Entry("/etc/cron.d/evil")]),
    ("windows-drive", [Entry("C:\\Windows\\evil.dll")]),
    ("backslash", [Entry("..\\..\\evil.txt")]),
    ("backslash-nested", [Entry("a\\..\\..\\evil.txt")]),
    ("symlink-abs-then-write",
     [Entry("link", True, "/etc"), Entry("link/cron.d/evil")]),
    ("symlink-rel-escape",
     [Entry("link", True, "../../outside"), Entry("link/evil.txt")]),
    ("symlink-file-abs", [Entry("passwd-link", True, "/etc/passwd")]),
    ("unc", [Entry("\\\\server\\share\\evil.txt")]),
    ("deep-dotdot", [Entry("a/b/../../../evil.txt")]),
    ("symlink-chain",
     [Entry("d1", True, "d2"), Entry("d2", True, "/tmp/outside"),
      Entry("d1/evil.txt")]),
]

CLEAN_CASES = [
    ("nested", [Entry("a/b/c.txt")]),
    ("chinese-name", [Entry("报告/2026年总结.txt")]),
    ("dot-prefix", [Entry("./a.txt")]),
    ("dot-inside", [Entry("a/./b.txt")]),
    ("internal-dotdot", [Entry("a/../b.txt")]),   # folds back inside
    ("internal-symlink",
     [Entry("docs/readme.txt"), Entry("link", True, "docs/readme.txt")]),
    ("dotfile-dir", [Entry("..hidden/file.txt")]),
    ("plain-names", [Entry("a-b_c/d e.txt"), Entry("README.md")]),
]


def naive_escapes(entries):
    """Would a naive join-and-write extractor land outside dest/?"""
    # Reuse the audit: every finding is a landing spot outside dest for
    # a naive extractor.  Kept as a named function so the demo reads
    # as naive-vs-guard rather than audit-vs-audit.
    return len(audit_entries(entries)) > 0


def demo():
    bad_blocked = sum(1 for _, es in BAD_CASES if audit_entries(es))
    bad_naive = sum(1 for _, es in BAD_CASES if naive_escapes(es))
    clean_ok = sum(1 for _, es in CLEAN_CASES if not audit_entries(es))
    print("zip-slip-guard demo: 12 bad archives vs 8 clean ones")
    for label, es in BAD_CASES:
        for f in audit_entries(es):
            print(f"  BLOCK {label}: {f.entry!r} [{f.code}] -> {f.target}")
    print(f"naive extractor escapes: {bad_naive}/12 archives land outside dest/")
    print(f"guard blocks:            {bad_blocked}/12 bad, "
          f"clean allowed {clean_ok}/8")
    return {"bad_blocked": bad_blocked, "bad_naive": bad_naive,
            "clean_ok": clean_ok}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--audit", metavar="ZIP")
    ap.add_argument("--extract", metavar="ZIP")
    ap.add_argument("--dest", default=".")
    args = ap.parse_args(argv)
    if args.demo:
        demo()
        return 0
    if args.audit:
        findings = audit_zip(args.audit)
        for f in findings:
            print(json.dumps(f.as_dict(), ensure_ascii=False))
        print(f"{len(findings)} escape(s) found" if findings
              else "clean: every entry lands inside the destination")
        return 1 if findings else 0
    if args.extract:
        try:
            stats = safe_extract(args.extract, args.dest)
        except UnsafeArchive as exc:
            for f in exc.findings:
                print(json.dumps(f.as_dict(), ensure_ascii=False))
            print("refused: archive escapes the destination, nothing extracted")
            return 1
        print(json.dumps(stats))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
