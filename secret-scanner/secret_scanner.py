#!/usr/bin/env python3
"""secret-scanner: catch hardcoded API keys/tokens before you commit them.

AI writes code fast, and it happily pastes a real key into the source.
This scans files (or only the staged diff, for a pre-commit hook) for
known key formats and suspicious assignments, prints a REDACTED report
(head/tail only, never the full secret), and exits 1 so the commit is
blocked. Pure standard library, no network.

Usage:
    python3 secret_scanner.py [paths...]          # scan files/dirs (default: .)
    python3 secret_scanner.py --staged            # scan `git diff --cached` added lines
    python3 secret_scanner.py --json .            # machine-readable report
    python3 secret_scanner.py --write-env-example .   # also emit .env.example
    python3 secret_scanner.py install-hook        # write .git/hooks/pre-commit

False positives are suppressed for placeholders (your-..., xxx, <...>,
${...}, changeme), obvious test fakes (test/fake/dummy/sample), values
read from the environment, UUIDs and bare hex hashes. A line can opt out
with a trailing comment:  # secret-scan: allow
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass

# ---------------------------------------------------------------- detectors
# (name, regex, group holding the secret). Patterns target formats with a
# distinctive prefix/shape so plain hashes and UUIDs do not match.
DETECTORS: list[tuple[str, re.Pattern, int]] = [
    ("anthropic-api-key", re.compile(r"\b(sk-ant-[A-Za-z0-9_-]{20,})"), 1),
    ("openai-api-key", re.compile(r"\b(sk-(?:proj-)?[A-Za-z0-9_-]{32,})"), 1),
    ("github-token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,})"), 1),
    ("github-fine-grained-pat", re.compile(r"\b(github_pat_[A-Za-z0-9_]{40,})"), 1),
    ("aws-access-key-id", re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"), 1),
    ("google-api-key", re.compile(r"\b(AIza[0-9A-Za-z_-]{35})"), 1),
    ("slack-token", re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{10,})"), 1),
    ("telegram-bot-token", re.compile(r"\b(\d{8,10}:AA[A-Za-z0-9_-]{30,})"), 1),
    ("stripe-secret-key", re.compile(r"\b([sr]k_(?:live|test)_[A-Za-z0-9]{16,})"), 1),
    ("jwt", re.compile(r"\b(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"), 1),
    ("private-key", re.compile(r"(-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----)"), 1),
]

# name = "value" / name: 'value' where the name smells like a credential.
ASSIGNMENT = re.compile(
    r"""(?ix)
    \b(?P<name>[A-Za-z0-9_]*(?:api[_-]?key|secret|token|password|passwd|credential)[A-Za-z0-9_]*)
    \s*[:=]\s*
    (?P<quote>['"])(?P<value>[^'"]{8,})(?P=quote)
    """
)

PLACEHOLDER = re.compile(
    r"(?i)(your[-_ ]|xxx+|example|changeme|placeholder|replace[-_ ]?me|"
    r"not[-_ ]a[-_ ]real|fictional|made[-_ ]up|"
    r"test|fake|dummy|sample|demo|redacted|\.\.\.|<[^>]+>|\$\{[^}]+\}|"
    r"^\*+$|^0+$|^1{4,}$)"
)
ENV_READ = re.compile(r"(?i)(environ|getenv|process\.env|os\.getenv)")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
HEX_HASH = re.compile(r"^[0-9a-f]{32,64}$", re.I)
ALLOW = "secret-scan: allow"

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".zip",
                 ".gz", ".mp3", ".mp4", ".ico", ".woff", ".woff2", ".pyc"}
MAX_BYTES = 1_000_000


@dataclass
class Finding:
    file: str
    line: int
    kind: str
    redacted: str
    variable: str = ""


def redact(secret: str) -> str:
    """Head/tail only -- the report itself must never leak the secret."""
    if len(secret) <= 8:
        return secret[:2] + "***"
    return f"{secret[:4]}...{secret[-4:]} (len={len(secret)})"


def shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def is_placeholder(value: str) -> bool:
    return bool(PLACEHOLDER.search(value)) or bool(UUID.match(value)) or bool(HEX_HASH.match(value))


def scan_line(file: str, lineno: int, line: str) -> list[Finding]:
    if ALLOW in line:
        return []
    findings: list[Finding] = []
    matched_spans: list[tuple[int, int]] = []
    for kind, pattern, group in DETECTORS:
        for m in pattern.finditer(line):
            secret = m.group(group)
            if is_placeholder(secret):
                continue
            findings.append(Finding(file, lineno, kind, redact(secret)))
            matched_spans.append(m.span(group))
    for m in ASSIGNMENT.finditer(line):
        value = m.group("value")
        if any(s <= m.start("value") < e for s, e in matched_spans):
            continue  # already reported by a specific detector
        if is_placeholder(value) or ENV_READ.search(line):
            continue
        # A hardcoded credential is long, high-entropy and has no spaces;
        # a human label or hint phrase ("mother maiden") is none of those.
        if " " in value or len(value) < 12 or shannon_entropy(value) < 3.0:
            continue
        findings.append(Finding(file, lineno, "hardcoded-credential",
                                redact(value), m.group("name")))
    return findings


def iter_files(paths: list[str]):
    for path in paths:
        if os.path.isfile(path):
            yield path
        elif os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for name in sorted(files):
                    if os.path.splitext(name)[1].lower() not in SKIP_SUFFIXES:
                        yield os.path.join(root, name)


def scan_paths(paths: list[str]) -> list[Finding]:
    findings: list[Finding] = []
    for path in iter_files(paths):
        try:
            if os.path.getsize(path) > MAX_BYTES:
                continue
            with open(path, encoding="utf-8", errors="strict") as fh:
                lines = fh.readlines()
        except (OSError, UnicodeDecodeError):
            continue  # binary or unreadable: not our job to guess
        for i, line in enumerate(lines, 1):
            findings.extend(scan_line(path, i, line.rstrip("\n")))
    return findings


def scan_staged() -> list[Finding]:
    """Only added lines in the index -- what a pre-commit hook must judge."""
    diff = subprocess.run(
        ["git", "diff", "--cached", "--unified=0", "--no-color"],
        capture_output=True, text=True, check=False,
    ).stdout
    findings: list[Finding] = []
    current_file, lineno = "", 0
    for raw in diff.splitlines():
        if raw.startswith("+++ b/"):
            current_file = raw[6:]
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) if m else 0
        elif raw.startswith("+") and not raw.startswith("+++"):
            findings.extend(scan_line(current_file, lineno, raw[1:]))
            lineno += 1
        elif not raw.startswith("-"):
            lineno += 1
    return findings


def env_example(findings: list[Finding]) -> str:
    names = sorted({f.variable.upper() for f in findings if f.variable})
    if not names:
        return ""
    lines = ["# Generated by secret-scanner: set real values in .env (never commit .env)"]
    lines += [f"{name}=" for name in names]
    return "\n".join(lines) + "\n"


def install_hook() -> int:
    git_dir = subprocess.run(["git", "rev-parse", "--git-dir"],
                             capture_output=True, text=True, check=False).stdout.strip()
    if not git_dir:
        print("error: not inside a git repository", file=sys.stderr)
        return 2
    hook_path = os.path.join(git_dir, "hooks", "pre-commit")
    script = os.path.abspath(__file__)
    body = (f"#!/bin/sh\n# Installed by secret-scanner: block commits with hardcoded secrets.\n"
            f'exec python3 "{script}" --staged\n')
    if os.path.exists(hook_path):
        with open(hook_path, encoding="utf-8", errors="ignore") as fh:
            if "secret-scanner" not in fh.read():
                print(f"error: {hook_path} already exists and is not ours; "
                      "add this line to it manually:\n"
                      f'  python3 "{script}" --staged', file=sys.stderr)
                return 2
    os.makedirs(os.path.dirname(hook_path), exist_ok=True)
    with open(hook_path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(hook_path, 0o755)
    print(f"installed {hook_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", default=["."])
    parser.add_argument("--staged", action="store_true",
                        help="scan only staged (git diff --cached) added lines")
    parser.add_argument("--json", action="store_true", help="JSON report")
    parser.add_argument("--write-env-example", action="store_true",
                        help="write .env.example with detected variable names")
    args = parser.parse_args(argv)

    if args.paths == ["install-hook"]:
        return install_hook()

    findings = scan_staged() if args.staged else scan_paths(args.paths or ["."])

    if args.write_env_example:
        content = env_example(findings)
        if content:
            with open(".env.example", "w", encoding="utf-8") as fh:
                fh.write(content)
            print("wrote .env.example", file=sys.stderr)

    if args.json:
        print(json.dumps([asdict(f) for f in findings], ensure_ascii=False, indent=2))
    elif findings:
        print(f"BLOCKED: {len(findings)} possible hardcoded secret(s) found "
              "(values redacted):")
        for f in findings:
            var = f" [{f.variable}]" if f.variable else ""
            print(f"  {f.file}:{f.line}  {f.kind}{var}  {f.redacted}")
        print("Move them to environment variables, rotate anything already "
              "pushed, or mark a false positive with:  # secret-scan: allow")
    else:
        print("OK: no hardcoded secrets found.")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
