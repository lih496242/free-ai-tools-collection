import json, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from dns_guard import (BAD, CLEAN, ScriptedResolver, guard_fetch, ip_verdict,
                       naive_fetch, run_scenario)

def test_bad_scenarios_never_connect_private():
    for name, url, table in BAD:
        r = run_scenario(name, url, table, guarded=True)
        assert all(ip_verdict(h)[0] for h in r["hits"]), name

def test_clean_scenarios_fetch():
    for name, url, table in CLEAN:
        assert run_scenario(name, url, table, guarded=True)["ok"], name

def test_naive_rebind_lands_on_metadata():
    n = run_scenario(*BAD[0], guarded=False)
    assert n["landed_private"] and n["connected_ip"] == "169.254.169.254"

def test_guard_resolves_exactly_once_per_hop():
    resolver = ScriptedResolver({"cdn.example": [["93.184.216.34"], ["169.254.169.254"]]})
    r = guard_fetch("https://cdn.example/img.png", resolver, lambda ip, h, u: (200, None))
    assert r["ok"] and resolver.calls == ["cdn.example"]
    assert r["hops"][0]["pinned_ip"] == "93.184.216.34"

def test_mixed_answers_blocked_even_if_first_public():
    r = run_scenario("m", "https://mix.example/x",
                     {"mix.example": [["93.184.216.34", "10.0.0.5"]]}, guarded=True)
    assert not r["ok"] and r["hits"] == []

def test_ipv4_mapped_loopback_blocked():
    assert ip_verdict("::ffff:127.0.0.1") == (False, "loopback")
    assert ip_verdict("::ffff:8.8.8.8")[0]

def test_metadata_and_link_local_blocked():
    assert not ip_verdict("169.254.169.254")[0]
    assert not ip_verdict("fe80::1")[0]

def test_cgnat_and_documentation_blocked():
    assert not ip_verdict("100.64.1.2")[0]
    assert not ip_verdict("192.0.2.10")[0]

def test_zero_and_unspecified_blocked():
    assert not ip_verdict("0.0.0.0")[0]
    assert not ip_verdict("::")[0]

def test_public_ips_allowed():
    for ip in ("93.184.216.34", "8.8.8.8", "2606:4700:4700::1111"):
        assert ip_verdict(ip)[0], ip

def test_redirect_into_private_blocked_at_second_hop():
    r = run_scenario(*BAD[-1], guarded=True)
    assert not r["ok"] and "172.16.0.9" in r["reason"] and len(r["hits"]) == 1

def test_redirect_loop_capped():
    resolver = ScriptedResolver({"loop.example": [["93.184.216.34"]]})
    r = guard_fetch("https://loop.example/", resolver,
                    lambda ip, h, u: (302, "https://loop.example/"))
    assert not r["ok"] and r["reason"] == "too_many_redirects"

def test_userinfo_and_scheme_rejected():
    for url in ("https://a.example@8.8.8.8/", "file:///etc/passwd", "gopher://x.example/"):
        r = guard_fetch(url, ScriptedResolver({}), lambda *a: (200, None))
        assert not r["ok"], url

def test_no_dns_answers_blocked():
    r = guard_fetch("https://gone.example/", ScriptedResolver({}), lambda *a: (200, None))
    assert not r["ok"] and r["reason"] == "dns_no_answers"

def test_host_preserved_for_sni_while_ip_pinned():
    seen = {}
    def connector(ip, host, url):
        seen.update(ip=ip, host=host); return 200, None
    guard_fetch("https://hooks.example/in", ScriptedResolver({"hooks.example": [["9.9.9.9"]]}), connector)
    assert seen == {"ip": "9.9.9.9", "host": "hooks.example"}

def test_audit_cli_exit_codes(tmp_path):
    root = pathlib.Path(__file__).parent.parent
    for fname, code in (("scenarios-bad.json", 0), ("scenarios-clean.json", 0)):
        r = subprocess.run([sys.executable, str(root / "dns_guard.py"), "--audit",
                            str(root / "examples" / fname)], capture_output=True, text=True)
        assert r.returncode == code, r.stdout
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps([{"name": "x", "url": "https://www.example/",
                                   "answers": {"www.example": [["93.184.216.34"]]},
                                   "expect": "fetch"}]))
    # a fetch-expectation that actually fetches passes; flip host to private
    broken.write_text(json.dumps([{"name": "x", "url": "https://www.example/",
                                   "answers": {"www.example": [["10.0.0.1"]]},
                                   "expect": "fetch"}]))
    r = subprocess.run([sys.executable, str(root / "dns_guard.py"), "--audit",
                        str(broken)], capture_output=True, text=True)
    assert r.returncode == 1
