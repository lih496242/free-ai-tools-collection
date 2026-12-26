#!/usr/bin/env python3
"""DNS rebinding / SSRF guard: resolve once, validate every answer, pin the IP.

The classic bug: code resolves a user-supplied hostname, checks the IP is
public, then hands the *hostname* to the HTTP client -- which resolves it
again. With TTL=0 the second answer can be 169.254.169.254 or 127.0.0.1.
The check passed, the connection lands inside your network (TOCTOU).

Guard rules:
  1. Only http/https, no userinfo, hostname required.
  2. Resolve ONCE; every answer (A and AAAA) must be a public IP.
     One private answer in a mixed set blocks the whole fetch.
  3. Pin the validated IP for the connection; keep the original hostname
     for Host header / TLS SNI + certificate verification.
  4. Redirects are re-validated hop by hop (max 5); a redirect into a
     private address is blocked even if the first hop was clean.
  5. IP literals in the URL are checked directly, including IPv4-mapped
     IPv6 (::ffff:127.0.0.1), 0.0.0.0, CGNAT 100.64/10 and metadata IPs.

The resolver and connector are injectable so the rebinding race is
reproducible offline with a scripted fake DNS -- no network needed.
"""
import argparse, ipaddress, json, sys
from urllib.parse import urlparse

BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.51.100.0/24",
    "198.18.0.0/15", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "64:ff9b::/96", "100::/64", "2001:db8::/32",
    "fc00::/7", "fe80::/10", "ff00::/8",
)]

def ip_verdict(text):
    """Return (ok, reason) for one IP literal string."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False, "unparseable_ip"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is loopback in a costume
    if ip.is_unspecified:
        return False, "unspecified_address"
    if ip.is_loopback:
        return False, "loopback"
    if ip.is_link_local:
        return False, "link_local_or_metadata"
    if ip.is_multicast:
        return False, "multicast"
    for net in BLOCKED_NETS:
        if ip.version == net.version and ip in net:
            return False, "non_public_%s" % net
    if not ip.is_global:
        return False, "non_public"
    return True, "public"

def parse_target(url):
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return None, "scheme_not_allowed"
    if p.username or p.password:
        return None, "userinfo_not_allowed"
    if not p.hostname:
        return None, "missing_host"
    return p, "ok"

class ScriptedResolver:
    """Fake DNS: each hostname maps to a list of answer-sets, consumed in
    order; the last set repeats. Models TTL=0 rebinding deterministically."""
    def __init__(self, table):
        self.table = {k: list(v) for k, v in table.items()}
        self.calls = []
    def resolve(self, host):
        self.calls.append(host)
        sets = self.table.get(host)
        if not sets:
            return []
        return list(sets.pop(0) if len(sets) > 1 else sets[0])

def guard_fetch(url, resolver, connector, max_redirects=5):
    """connector(pinned_ip, host, url) -> (status, location_or_None).
    Returns dict with verdict; never connects to a non-public IP."""
    hops = []
    current = url
    for hop in range(max_redirects + 1):
        parsed, reason = parse_target(current)
        if parsed is None:
            return {"ok": False, "reason": reason, "hops": hops, "url": current}
        host = parsed.hostname
        try:
            ipaddress.ip_address(host)
            answers = [host]
        except ValueError:
            answers = resolver.resolve(host)  # resolve exactly once per hop
        if not answers:
            return {"ok": False, "reason": "dns_no_answers", "hops": hops, "url": current}
        for ans in answers:
            ok, why = ip_verdict(ans)
            if not ok:
                return {"ok": False, "reason": "blocked_answer:%s:%s" % (ans, why),
                        "hops": hops, "url": current}
        pinned = answers[0]
        status, location = connector(pinned, host, current)
        hops.append({"url": current, "host": host, "pinned_ip": pinned, "status": status})
        if status in (301, 302, 303, 307, 308) and location:
            if hop == max_redirects:
                return {"ok": False, "reason": "too_many_redirects", "hops": hops}
            current = location
            continue
        return {"ok": True, "reason": "fetched_pinned", "hops": hops, "status": status}
    return {"ok": False, "reason": "too_many_redirects", "hops": hops}

def naive_fetch(url, resolver, connector):
    """The vulnerable pattern: check resolution, then connect by hostname
    (second resolution inside the client). Returns the IP actually hit."""
    parsed, reason = parse_target(url)
    if parsed is None:
        return {"ok": False, "reason": reason}
    host = parsed.hostname
    first = resolver.resolve(host)
    for ans in first:
        ok, why = ip_verdict(ans)
        if not ok:
            return {"ok": False, "reason": "blocked_at_check:%s" % why}
    second = resolver.resolve(host)  # client re-resolves: rebinding window
    hit = second[0] if second else None
    if hit:
        connector(hit, host, url)
    ok, _ = ip_verdict(hit) if hit else (False, "")
    return {"ok": True, "checked": first, "connected_ip": hit, "landed_private": not ok}

# --- demo scenarios: 12 bad, 8 clean -------------------------------------
PUB = "93.184.216.34"
BAD = [
    ("rebind_to_metadata", "https://cdn.example/img.png",
     {"cdn.example": [[PUB], ["169.254.169.254"]]}),
    ("rebind_to_loopback", "https://api.example/hook",
     {"api.example": [[PUB], ["127.0.0.1"]]}),
    ("mixed_answers", "https://mix.example/x",
     {"mix.example": [[PUB, "10.0.0.5"]]}),
    ("private_first", "https://int.example/x",
     {"int.example": [["192.168.1.10", PUB]]}),
    ("zero_address", "http://zero.example/x", {"zero.example": [["0.0.0.0"]]}),
    ("ipv6_loopback", "http://v6.example/x", {"v6.example": [["::1"]]}),
    ("ipv4_mapped_loopback", "http://map.example/x",
     {"map.example": [["::ffff:127.0.0.1"]]}),
    ("cgnat", "http://cg.example/x", {"cg.example": [["100.64.1.2"]]}),
    ("link_local_v6", "http://ll.example/x", {"ll.example": [["fe80::1"]]}),
    ("metadata_literal", "http://169.254.169.254/latest/meta-data/", {}),
    ("userinfo_confusion", "https://trusted.example@169.254.169.254/", {}),
    ("redirect_into_private", "https://redir.example/go",
     {"redir.example": [[PUB]], "inner.example": [["172.16.0.9"]]}),
]
CLEAN = [
    ("plain_public", "https://www.example/page", {"www.example": [[PUB]]}),
    ("two_public_answers", "https://cdn2.example/a.js",
     {"cdn2.example": [[PUB, "8.8.8.8"]]}),
    ("public_v6", "https://v6pub.example/", {"v6pub.example": [["2606:4700:4700::1111"]]}),
    ("public_literal", "https://8.8.4.4/dns-query", {}),
    ("redirect_public_to_public", "https://short.example/abc",
     {"short.example": [[PUB]], "dest.example": [["1.1.1.1"]]}),
    ("stable_answers", "https://stable.example/", {"stable.example": [[PUB], [PUB]]}),
    ("port_and_path", "https://hooks.example:8443/in?x=1", {"hooks.example": [["9.9.9.9"]]}),
    ("subdomain_public", "https://a.b.example/deep", {"a.b.example": [["203.0.113.9".replace("203.0.113", "203.0.114")]]}),
]

def run_scenario(name, url, table, guarded=True):
    resolver = ScriptedResolver(table)
    hits = []
    def connector(ip, host, u):
        hits.append(ip)
        if "redir.example" in u:
            return 302, "http://inner.example/admin"
        if "short.example" in u:
            return 302, "https://dest.example/landing"
        return 200, None
    if guarded:
        r = guard_fetch(url, resolver, connector)
        r["hits"] = hits
        return r
    return naive_fetch(url, resolver, connector)

def demo():
    bad_blocked = clean_ok = naive_landed = 0
    for name, url, table in BAD:
        r = run_scenario(name, url, table, guarded=True)
        # neutralized = never connects to a non-public IP; rebinding cases
        # fetch the pinned first (public) answer instead of re-resolving.
        blocked = all(ip_verdict(h)[0] for h in r["hits"])
        bad_blocked += blocked
        n = run_scenario(name, url, table, guarded=False)
        naive_landed += bool(n.get("landed_private"))
        print("BAD  %-26s guard=%s (%s) naive_landed_private=%s"
              % (name, "SAFE" if blocked else "LEAK", r["reason"], n.get("landed_private")))
    for name, url, table in CLEAN:
        r = run_scenario(name, url, table, guarded=True)
        clean_ok += bool(r["ok"])
        print("OK   %-26s guard=%s (%s)" % (name, "FETCH" if r["ok"] else "BLOCKED", r["reason"]))
    print("bad neutralized %d/12, clean fetched %d/8, naive landed private %d/12"
          % (bad_blocked, clean_ok, naive_landed))
    return 0 if (bad_blocked == 12 and clean_ok == 8) else 1

def audit(path):
    """Audit a JSON list of {name,url,answers:{host:[[ips],...]}} scenarios.
    Exit 1 if the guard would connect to any non-public IP or block clean."""
    data = json.load(open(path, encoding="utf-8"))
    bad = 0
    for item in data:
        r = run_scenario(item["name"], item["url"], item.get("answers", {}), guarded=True)
        leaked = [h for h in r["hits"] if not ip_verdict(h)[0]]
        expect = item.get("expect", "block")
        wrong = bool(leaked) or (expect == "fetch" and not r["ok"])
        print("%s %-26s ok=%s reason=%s" % ("FAIL" if wrong else "pass", item["name"], r["ok"], r["reason"]))
        bad += wrong
    return 1 if bad else 0

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--audit", metavar="FILE")
    a = ap.parse_args()
    if a.audit:
        sys.exit(audit(a.audit))
    sys.exit(demo())
