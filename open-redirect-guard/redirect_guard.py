#!/usr/bin/env python3
"""open-redirect-guard: login succeeded, then you land on a fake site.

The classic open redirect: ``/login?next=https://evil.example`` -- the
victim really logs in on the real site, then gets bounced to a pixel
perfect copy that asks them to "log in again".  The usual fix people
write is a prefix check, ``target.startswith('/')``, on the theory that
a leading slash means "same site".  It does not.  Browsers also treat
``//evil.example``, ``/\\evil.example``, ``/%2fevil.example``,
``/\\t/evil.example`` and friends as "go to evil.example", and every
one of those starts with ``/``.

This guard decides by *where the browser will actually end up*, not by
what the string starts with:

1. **Only two shapes are allowed.**  A rooted same-site path
   (``/dashboard``, ``/orders?id=7``, ``?tab=billing``, ``#top``), or
   an absolute ``http(s)://`` URL whose host is explicitly in
   ``allowed_hosts`` (exact match; subdomains only when listed with a
   ``*.`` prefix).  Everything else falls back to a safe default.
2. **Smuggling is decoded before it is judged.**  Percent-encoding
   (including double-encoding), backslashes, tabs/newlines the browser
   silently strips, leading whitespace, ``@`` userinfo confusion
   (``https://trusted.example@evil.example`` really goes to
   evil.example) and fullwidth slash lookalikes (``／／evil.example``)
   are all unwrapped first, then rejected with a reason code that
   names the attack class.
3. **Clean paths are not collateral damage.**  ``/a/../b`` normalises
   to ``/b`` and stays; an encoded slash inside a query value
   (``/search?q=%2Fhelp``) is data, not an authority, and stays.
   Only the authority position is policed.
4. **Audit before you refactor.**  ``audit()`` / ``--audit`` run over a
   recorded list of ``next`` values (access logs, referrer params) and
   locate every unsafe one with its reason.  Exit code 1 when any is
   found, for CI / cron.

Stdlib only.  ``safe_next()`` is the drop-in for a login handler::

    return redirect(safe_next(request.args.get("next"),
                              allowed_hosts=("app.example.com",)))
"""
import argparse
import json
import re
import sys
import unicodedata
from urllib.parse import unquote, urlsplit

# Reason codes, one per attack class, so an audit says *how* each
# target tried to leave the site, not just that it did.
OK_RELATIVE = "ok_relative"
OK_ALLOWED_HOST = "ok_allowed_host"
EMPTY_TARGET = "empty_target"
WHITESPACE_SMUGGLING = "whitespace_smuggling"
CONTROL_CHAR_SMUGGLING = "control_char_smuggling"
UNICODE_LOOKALIKE = "unicode_lookalike"
PERCENT_ENCODED_SLASH = "percent_encoded_slash"
PERCENT_ENCODED_BACKSLASH = "percent_encoded_backslash"
PERCENT_ENCODED_CONTROL = "percent_encoded_control"
PERCENT_ENCODED_SCHEME = "percent_encoded_scheme"
PERCENT_ENCODED_AUTHORITY = "percent_encoded_authority"
DOUBLE_PERCENT_ENCODING = "double_percent_encoding"
BACKSLASH_REDIRECT = "backslash_redirect"
PROTOCOL_RELATIVE = "protocol_relative"
USERINFO_CONFUSION = "userinfo_confusion"
ABSOLUTE_URL_OTHER_HOST = "absolute_url_other_host"
UNALLOWED_PORT = "unallowed_port"
MALFORMED_ABSOLUTE_URL = "malformed_absolute_url"
DANGEROUS_SCHEME = "dangerous_scheme"
UNSUPPORTED_SCHEME = "unsupported_scheme"
UNROOTED_RELATIVE = "unrooted_relative"

_DANGEROUS_SCHEMES = {"javascript", "data", "vbscript"}
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
# Slash/backslash lookalikes some stacks NFKC-normalise into real
# separators: fullwidth solidus/reverse solidus, division slash, etc.
_LOOKALIKES = "／＼∕⧵╲∖ﹳ﹪"
_DEFAULT_PORTS = {"http": 80, "https": 443}

DEMO_ALLOWED_HOSTS = ("trusted.example",)

# 12 bad targets.  8 of them start with "/" -- that is the point:
# a startswith('/') check waves those 8 straight through.
BAD_TARGETS = [
    "//evil.example/phish",                    # protocol-relative
    "/\\evil.example/phish",                   # backslash after slash
    "/%2fevil.example/phish",                  # encoded second slash
    "/%5cevil.example/phish",                  # encoded backslash
    "/%252fevil.example/phish",                # double-encoded slash
    "//trusted.example@evil.example/phish",    # @ confusion, no scheme
    "https://trusted.example@evil.example/phish",  # @ confusion
    "https://evil.example/phish",              # plain other host
    "\\\\evil.example\\phish",                 # UNC-style backslashes
    "/\t/evil.example/phish",                  # tab the browser strips
    "javascript:alert(document.domain)",       # dangerous scheme
    "/／evil.example/phish",                   # fullwidth slash
]

CLEAN_TARGETS = [
    "/dashboard",
    "/orders?id=7",
    "/a/../b",
    "/settings/profile#security",
    "?tab=billing",
    "#top",
    "https://trusted.example/dashboard",
    "/search?q=%2Fhelp%20center",
]


def naive_prefix_check(target):
    """The bug, for comparison: a leading slash means same-site."""
    return isinstance(target, str) and target.startswith("/")


# ---------------------------------------------------------------- hosts

def _normalise_host(host):
    host = (host or "").strip().lower().rstrip(".")
    if host and not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except (UnicodeError, ValueError):
            pass
    return host


def _parse_allowed(entry):
    """'example.com' / '*.example.com' / 'example.com:8443' -> tuple."""
    entry = str(entry).strip()
    if "://" in entry:
        entry = urlsplit(entry).netloc
    entry = entry.split("/")[0].rsplit("@", 1)[-1]
    wildcard = entry.startswith("*.")
    if wildcard:
        entry = entry[2:]
    port = None
    if entry.startswith("["):                      # [::1]:8443
        host, _, rest = entry[1:].partition("]")
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
    elif entry.count(":") == 1:
        host, _, p = entry.partition(":")
        if p.isdigit():
            port = int(p)
        else:
            host = entry
    else:
        host = entry
    return wildcard, _normalise_host(host), port


def _host_verdict(host, port, scheme, allowed_hosts):
    """Return 'ok', 'port' (host matches, port does not) or 'no'."""
    host = _normalise_host(host)
    verdict = "no"
    for entry in allowed_hosts or ():
        wildcard, base, allowed_port = _parse_allowed(entry)
        if not base:
            continue
        if wildcard:
            host_ok = host != base and host.endswith("." + base)
        else:
            host_ok = host == base
        if not host_ok:
            continue
        if allowed_port is not None:
            if port == allowed_port:
                return "ok"
            verdict = "port"
        elif port is None or port == _DEFAULT_PORTS.get(scheme):
            return "ok"
        else:
            verdict = "port"
    return verdict


# ------------------------------------------------------------- normalise

def _normalise_path(path):
    """Resolve '.' / '..' segments (incl. %2e spellings), stay rooted."""
    stack = []
    for seg in path.split("/"):
        decoded = unquote(seg)
        if seg == "" or decoded == ".":
            continue
        if decoded == "..":
            if stack:
                stack.pop()
            continue
        stack.append(seg)
    out = "/" + "/".join(stack)
    last = unquote(path.rsplit("/", 1)[-1])
    if (path.endswith("/") or last in (".", "..")) and not out.endswith("/"):
        out += "/"
    return out


def _rebuild(scheme, host, port, parts):
    host = _normalise_host(host)
    if ":" in host:                                # IPv6 literal
        host = f"[{host}]"
    netloc = host + (f":{port}" if port else "")
    out = f"{scheme}://{netloc}{_normalise_path(parts.path or '/')}"
    if parts.query:
        out += "?" + parts.query
    if parts.fragment:
        out += "#" + parts.fragment
    return out.replace(" ", "%20")


# -------------------------------------------------------------- classify

def _result(target, ok, reason, detail, safe=None):
    return {"target": target, "ok": ok, "reason": reason,
            "detail": detail, "safe": safe}


def inspect_target(target, allowed_hosts=()):
    """Judge one redirect target.

    Returns a dict: ok (bool), reason (stable code naming the attack
    class, or ok_relative / ok_allowed_host), detail (human readable,
    names the real destination host where there is one), and safe
    (the normalised value to redirect to, or None when unsafe).
    """
    if not isinstance(target, str) or target.strip() == "":
        return _result(target, False, EMPTY_TARGET, "empty target")

    # Browsers strip leading C0 controls / spaces and remove every
    # tab / LF / CR anywhere in the URL before parsing it.
    stripped = target.lstrip("".join(chr(c) for c in range(0x21)) + "\x7f")
    if stripped != target:
        prefix = target[:len(target) - len(stripped)]
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in prefix):
            return _result(target, False, CONTROL_CHAR_SMUGGLING,
                           "leading control characters are stripped "
                           "by the browser before parsing")
        return _result(target, False, WHITESPACE_SMUGGLING,
                       "leading whitespace is stripped by the browser "
                       "before parsing")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in target):
        return _result(target, False, CONTROL_CHAR_SMUGGLING,
                       "embedded tab/newline/control character: the "
                       "browser removes it, so the parsed URL differs "
                       "from the checked string")

    # Fullwidth / lookalike separators in the authority position, and
    # anything else NFKC normalisation would turn into an authority
    # or a scheme (fullwidth 'javascript：', '％2f％2f...', ...).
    if any(c in _LOOKALIKES for c in target[:3]):
        return _result(target, False, UNICODE_LOOKALIKE,
                       "unicode slash/backslash lookalike in the "
                       "authority position")
    nfkc = unicodedata.normalize("NFKC", target)
    if nfkc != target:
        probe = nfkc.lstrip(" \t\n\r")
        if (probe.startswith(("//", "/\\", "\\\\", "\\/"))
                or _SCHEME_RE.match(probe)
                or re.match(r"(?i)/?%(?:2f|5c)", probe)):
            return _result(target, False, UNICODE_LOOKALIKE,
                           "unicode lookalikes normalise (NFKC) into "
                           "an authority or scheme")

    # Percent-decoding: unwrap up to 3 layers and judge what a
    # downstream decoder / browser would see.  Only the authority
    # position counts -- %2F inside a query value is just data.
    decoded, layers = target, 0
    while layers < 3:
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded, layers = nxt, layers + 1
    if layers and decoded != target:
        probe = decoded.replace("\t", "").replace("\n", "") \
                       .replace("\r", "").lstrip(" ")
        raw_is_plain = target.startswith(("//", "/\\", "\\\\", "\\/")) \
            or _SCHEME_RE.match(target)
        decoded_is_authority = probe.startswith(
            ("//", "/\\", "\\\\", "\\/", "\\")) or _SCHEME_RE.match(probe)
        if decoded_is_authority and not raw_is_plain:
            head = target.split("?")[0].split("#")[0].lower()
            if layers >= 2:
                code = DOUBLE_PERCENT_ENCODING
            elif re.search(r"%(?:09|0a|0d|00)", head):
                code = PERCENT_ENCODED_CONTROL
            elif re.match(r"/?%5c", head):
                code = PERCENT_ENCODED_BACKSLASH
            elif _SCHEME_RE.match(probe):
                code = PERCENT_ENCODED_SCHEME
            else:
                code = PERCENT_ENCODED_SLASH
            return _result(target, False, code,
                           f"percent-decoding reveals {probe!r}, "
                           "which leaves this site")

    scheme_match = _SCHEME_RE.match(target)
    scheme = scheme_match.group(1).lower() if scheme_match else None
    if scheme in _DANGEROUS_SCHEMES:
        return _result(target, False, DANGEROUS_SCHEME,
                       f"{scheme}: URLs execute / embed content, "
                       "they are never a login destination")
    if scheme and scheme not in ("http", "https"):
        return _result(target, False, UNSUPPORTED_SCHEME,
                       f"scheme {scheme}: is not http(s)")

    # Browsers treat backslash as slash in special-scheme URLs, so
    # /\evil, \/evil and \\evil all mean //evil.  No legitimate login
    # target contains a backslash before the query string.
    path_part = target.split("?")[0].split("#")[0]
    if "\\" in path_part:
        return _result(target, False, BACKSLASH_REDIRECT,
                       "backslash in the path: browsers read it as "
                       "'/', turning this into another host")

    if target.startswith("//"):
        authority = re.split(r"[/?#]", target[2:], maxsplit=1)[0]
        if "@" in authority:
            real_host = authority.rsplit("@", 1)[-1]
            return _result(target, False, USERINFO_CONFUSION,
                           f"looks like {authority.split('@')[0]} but "
                           f"the real host is {real_host}")
        if "%" in authority:
            return _result(target, False, PERCENT_ENCODED_AUTHORITY,
                           "percent-encoding inside the authority")
        host = authority or re.split(r"[/?#]",
                                     target.lstrip("/"), maxsplit=1)[0]
        return _result(target, False, PROTOCOL_RELATIVE,
                       f"protocol-relative URL to host {host!r}; "
                       "use an explicit https:// URL for a trusted "
                       "host instead")

    if scheme in ("http", "https"):
        if not target[scheme_match.end():].startswith("//"):
            return _result(target, False, MALFORMED_ABSOLUTE_URL,
                           f"{scheme}: without '//host' is parsed "
                           "inconsistently across browsers")
        parts = urlsplit(target)
        try:
            port = parts.port
        except ValueError:
            return _result(target, False, MALFORMED_ABSOLUTE_URL,
                           "invalid port in authority")
        if parts.username is not None or parts.password is not None:
            return _result(target, False, USERINFO_CONFUSION,
                           f"userinfo before '@' is decoration; the "
                           f"real host is {parts.hostname!r}")
        if "%" in parts.netloc:
            return _result(target, False, PERCENT_ENCODED_AUTHORITY,
                           "percent-encoding inside the authority")
        if not parts.hostname:
            return _result(target, False, MALFORMED_ABSOLUTE_URL,
                           "absolute URL with no host")
        verdict = _host_verdict(parts.hostname, port, scheme,
                                allowed_hosts)
        if verdict == "port":
            return _result(target, False, UNALLOWED_PORT,
                           f"host {parts.hostname!r} is allowed but "
                           f"port {port} is not")
        if verdict != "ok":
            return _result(target, False, ABSOLUTE_URL_OTHER_HOST,
                           f"absolute URL to host "
                           f"{parts.hostname!r}, which is not in "
                           "allowed_hosts")
        return _result(target, True, OK_ALLOWED_HOST,
                       f"host {parts.hostname!r} is in allowed_hosts",
                       safe=_rebuild(scheme, parts.hostname, port, parts))

    if target.startswith("/"):
        parts = urlsplit(target)
        safe = _normalise_path(parts.path)
        if parts.query:
            safe += "?" + parts.query
        if parts.fragment:
            safe += "#" + parts.fragment
        return _result(target, True, OK_RELATIVE, "rooted same-site path",
                       safe=safe.replace(" ", "%20"))

    if target.startswith(("?", "#")):
        return _result(target, True, OK_RELATIVE,
                       "query/fragment on the current page",
                       safe=target.replace(" ", "%20"))

    return _result(target, False, UNROOTED_RELATIVE,
                   "bare relative path: pass a rooted '/path' so the "
                   "destination cannot be reinterpreted")


def safe_next(target, allowed_hosts=(), default="/"):
    """Return a redirect target that cannot leave the trusted site.

    ``target`` is the untrusted ``next`` value.  ``allowed_hosts``
    lists hosts an absolute URL may point at (exact match; a
    ``*.example.com`` entry allows subdomains of example.com, not
    example.com itself; an entry without a port allows only the
    scheme's default port).  Anything unsafe -- or a default that is
    itself unsafe -- falls back to ``default`` / ``"/"``.
    """
    verdict = inspect_target(target, allowed_hosts)
    if verdict["ok"]:
        return verdict["safe"]
    fallback = inspect_target(default, allowed_hosts)
    return fallback["safe"] if fallback["ok"] else "/"


def audit(targets, allowed_hosts=()):
    """Findings for every unsafe target: index, target, reason, detail."""
    findings = []
    for i, target in enumerate(targets):
        verdict = inspect_target(target, allowed_hosts)
        if not verdict["ok"]:
            findings.append({"index": i, "target": target,
                             "reason": verdict["reason"],
                             "detail": verdict["detail"]})
    return findings


# ------------------------------------------------------------------- CLI

def demo():
    print("登录成功，却被送去假网站？朴素前缀检查 vs 守卫")
    print(f"(allowed_hosts={list(DEMO_ALLOWED_HOSTS)})\n")
    naive_let, guard_blocked = 0, 0
    print("12 组坏跳转:")
    for target in BAD_TARGETS:
        naive = naive_prefix_check(target)
        verdict = inspect_target(target, DEMO_ALLOWED_HOSTS)
        naive_let += naive
        guard_blocked += not verdict["ok"]
        print(f"  {target!r:52} 前缀检查={'放行' if naive else '拦截'}  "
              f"守卫={'放行' if verdict['ok'] else '拦截'}"
              f"[{verdict['reason']}]")
    naive_false_block, guard_clean = 0, 0
    print("8 组站内干净路径:")
    for target in CLEAN_TARGETS:
        naive = naive_prefix_check(target)
        verdict = inspect_target(target, DEMO_ALLOWED_HOSTS)
        naive_false_block += not naive
        guard_clean += verdict["ok"]
        print(f"  {target!r:52} 前缀检查={'放行' if naive else '拦截'}  "
              f"守卫={'放行' if verdict['ok'] else '拦截'}"
              f" -> {verdict['safe']!r}")
    print(f"\n朴素 startswith('/') 检查: 坏跳转放行 "
          f"{naive_let}/{len(BAD_TARGETS)}, 干净路径误拦 "
          f"{naive_false_block}/{len(CLEAN_TARGETS)}")
    print(f"守卫: 坏跳转拦截 {guard_blocked}/{len(BAD_TARGETS)}"
          f"(逐条定位原因), 干净路径放行 "
          f"{guard_clean}/{len(CLEAN_TARGETS)}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--demo", action="store_true")
    p.add_argument("--audit", metavar="FILE",
                   help="JSON list of targets, or "
                        "{\"allowed_hosts\": [...], \"targets\": [...]}; "
                        "exit 1 if any target is unsafe")
    p.add_argument("--check", metavar="URL",
                   help="print the verdict for one target; "
                        "exit 1 if unsafe")
    p.add_argument("--allowed-host", action="append", default=[],
                   metavar="HOST",
                   help="trusted host for absolute URLs "
                        "(repeatable, '*.example.com' for subdomains)")
    args = p.parse_args(argv)

    if args.audit:
        with open(args.audit, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            targets = data.get("targets", [])
            allowed = list(data.get("allowed_hosts", [])) \
                + args.allowed_host
        else:
            targets, allowed = data, args.allowed_host
        findings = audit(targets, allowed)
        for f in findings:
            print(f"UNSAFE [{f['index']}] {f['target']!r} "
                  f"{f['reason']}: {f['detail']}")
        print(f"{len(findings)} unsafe redirect(s) in "
              f"{len(targets)} targets")
        return 1 if findings else 0

    if args.check is not None:
        verdict = inspect_target(args.check, args.allowed_host)
        if verdict["ok"]:
            print(f"SAFE {args.check!r} [{verdict['reason']}] "
                  f"-> {verdict['safe']!r}")
            return 0
        print(f"UNSAFE {args.check!r} [{verdict['reason']}] "
              f"{verdict['detail']}; fallback "
              f"{safe_next(args.check, args.allowed_host)!r}")
        return 1

    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
