import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redirect_guard import (  # noqa: E402
    BAD_TARGETS, CLEAN_TARGETS, DEMO_ALLOWED_HOSTS, audit,
    inspect_target, main, naive_prefix_check, safe_next,
)

ALLOWED = ("trusted.example",)


def reason(target, allowed=ALLOWED):
    return inspect_target(target, allowed)["reason"]


class TestBadTargets(unittest.TestCase):
    def test_twelve_bad_all_blocked_with_reasons(self):
        findings = audit(BAD_TARGETS, DEMO_ALLOWED_HOSTS)
        self.assertEqual(len(findings), 12)
        for f in findings:
            self.assertTrue(f["reason"], f)
            self.assertTrue(f["detail"], f)
            self.assertEqual(
                safe_next(f["target"], DEMO_ALLOWED_HOSTS), "/")

    def test_naive_prefix_check_lets_eight_through(self):
        let = [t for t in BAD_TARGETS if naive_prefix_check(t)]
        self.assertEqual(len(let), 8)

    def test_absolute_url_other_host(self):
        self.assertEqual(reason("https://evil.example/phish"),
                         "absolute_url_other_host")
        # Even our own host is blocked until it is explicitly allowed:
        # the guard cannot guess which host is "us".
        self.assertEqual(reason("https://trusted.example/x", ()),
                         "absolute_url_other_host")

    def test_protocol_relative(self):
        for t in ("//evil.example/phish", "///evil.example/phish",
                  "//trusted.example/phish"):
            self.assertEqual(reason(t), "protocol_relative", t)

    def test_backslash_variants(self):
        for t in ("/\\evil.example", "\\/evil.example",
                  "\\\\evil.example\\phish", "\\evil.example"):
            self.assertEqual(reason(t), "backslash_redirect", t)

    def test_percent_encoded_slashes(self):
        self.assertEqual(reason("%2f%2fevil.example"),
                         "percent_encoded_slash")
        self.assertEqual(reason("/%2fevil.example"),
                         "percent_encoded_slash")
        self.assertEqual(reason("/%2Fevil.example"),
                         "percent_encoded_slash")
        self.assertEqual(reason("/%252fevil.example"),
                         "double_percent_encoding")
        self.assertEqual(reason("/%5cevil.example"),
                         "percent_encoded_backslash")
        self.assertEqual(reason("https%3a%2f%2fevil.example"),
                         "percent_encoded_scheme")
        self.assertEqual(reason("/%09/evil.example"),
                         "percent_encoded_control")

    def test_at_confusion_real_host_wins(self):
        self.assertEqual(reason("https://trusted.example@evil.example/"),
                         "userinfo_confusion")
        self.assertEqual(reason("//trusted.example@evil.example/"),
                         "userinfo_confusion")
        # Userinfo is rejected even when the real host is allowed.
        self.assertEqual(reason("https://user@trusted.example/"),
                         "userinfo_confusion")
        self.assertEqual(
            safe_next("https://trusted.example@evil.example/", ALLOWED),
            "/")

    def test_whitespace_and_control_smuggling(self):
        self.assertEqual(reason("  //evil.example"),
                         "whitespace_smuggling")
        self.assertEqual(reason("\t//evil.example"),
                         "control_char_smuggling")
        self.assertEqual(reason("/\t/evil.example"),
                         "control_char_smuggling")
        self.assertEqual(reason("java\tscript:alert(1)"),
                         "control_char_smuggling")
        self.assertEqual(reason("\nhttps://evil.example"),
                         "control_char_smuggling")

    def test_dangerous_and_unsupported_schemes(self):
        for t in ("javascript:alert(1)", "JaVaScRiPt:alert(1)",
                  "data:text/html,<script>alert(1)</script>",
                  "vbscript:msgbox(1)"):
            self.assertEqual(reason(t), "dangerous_scheme", t)
        self.assertEqual(reason("file:///etc/passwd"),
                         "unsupported_scheme")
        self.assertEqual(reason("https:evil.example"),
                         "malformed_absolute_url")

    def test_unicode_lookalikes(self):
        self.assertEqual(reason("／／evil.example"), "unicode_lookalike")
        self.assertEqual(reason("/／evil.example"), "unicode_lookalike")
        self.assertEqual(reason("／\\evil.example"), "unicode_lookalike")

    def test_empty_and_unrooted(self):
        for t in ("", None, "   "):
            self.assertEqual(reason(t), "empty_target", repr(t))
            self.assertEqual(safe_next(t, ALLOWED), "/")
        self.assertEqual(reason("dashboard"), "unrooted_relative")
        self.assertEqual(reason("evil.example/phish"),
                         "unrooted_relative")


class TestCleanTargets(unittest.TestCase):
    def test_eight_clean_all_pass(self):
        self.assertEqual(audit(CLEAN_TARGETS, DEMO_ALLOWED_HOSTS), [])
        for t in CLEAN_TARGETS:
            self.assertTrue(inspect_target(t, DEMO_ALLOWED_HOSTS)["ok"], t)

    def test_relative_paths_and_normalisation(self):
        self.assertEqual(safe_next("/dashboard"), "/dashboard")
        self.assertEqual(safe_next("/orders?id=7"), "/orders?id=7")
        self.assertEqual(safe_next("/a/../b"), "/b")
        self.assertEqual(safe_next("/a/./b/"), "/a/b/")
        self.assertEqual(safe_next("/../etc"), "/etc")
        self.assertEqual(safe_next("/%2e%2e/admin"), "/admin")
        self.assertEqual(safe_next("/settings/profile#security"),
                         "/settings/profile#security")
        self.assertEqual(safe_next("?tab=billing"), "?tab=billing")
        self.assertEqual(safe_next("#top"), "#top")

    def test_encoded_data_inside_query_is_not_authority(self):
        self.assertEqual(safe_next("/search?q=%2Fhelp%20center"),
                         "/search?q=%2Fhelp%20center")
        self.assertEqual(safe_next("/files/a%2Fb"), "/files/a%2Fb")
        self.assertEqual(safe_next("/redirect?next=%2f%2fevil.example"),
                         "/redirect?next=%2f%2fevil.example")

    def test_allowed_hosts_exact_and_wildcard(self):
        self.assertEqual(
            safe_next("https://trusted.example/dashboard", ALLOWED),
            "https://trusted.example/dashboard")
        # Subdomain of an exact entry: not allowed.
        self.assertEqual(
            safe_next("https://app.trusted.example/x", ALLOWED), "/")
        wild = ("*.example.com",)
        self.assertEqual(
            safe_next("https://app.example.com/x", wild),
            "https://app.example.com/x")
        # The wildcard does not cover the apex itself.
        self.assertEqual(safe_next("https://example.com/x", wild), "/")
        # Lookalike suffix is not a subdomain.
        self.assertEqual(
            safe_next("https://badexample.com/x", wild), "/")
        self.assertEqual(
            safe_next("https://example.com.evil.example/x", wild), "/")

    def test_allowed_host_ports(self):
        self.assertEqual(
            safe_next("https://trusted.example:443/x", ALLOWED),
            "https://trusted.example:443/x")
        self.assertEqual(
            reason("https://trusted.example:8443/x"), "unallowed_port")
        self.assertEqual(
            safe_next("https://trusted.example:8443/x",
                      ("trusted.example:8443",)),
            "https://trusted.example:8443/x")

    def test_custom_and_unsafe_default(self):
        self.assertEqual(
            safe_next("//evil.example", ALLOWED, default="/home"),
            "/home")
        # An unsafe default is itself replaced, never honoured.
        self.assertEqual(
            safe_next("//evil.example", ALLOWED,
                      default="//evil.example"),
            "/")


class TestAuditAndCli(unittest.TestCase):
    def _write(self, data):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(data, fh)
        fh.close()
        self.addCleanup(os.unlink, fh.name)
        return fh.name

    def test_audit_exit_codes(self):
        bad = self._write({"allowed_hosts": ["trusted.example"],
                           "targets": BAD_TARGETS})
        clean = self._write({"allowed_hosts": ["trusted.example"],
                             "targets": CLEAN_TARGETS})
        plain_list = self._write(["/dashboard", "//evil.example"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--audit", bad]), 1)
            self.assertEqual(main(["--audit", clean]), 0)
            self.assertEqual(main(["--audit", plain_list]), 1)

    def test_check_exit_codes(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                main(["--check", "/dashboard"]), 0)
            self.assertEqual(
                main(["--check", "//evil.example"]), 1)
            self.assertEqual(
                main(["--check", "https://trusted.example/x",
                      "--allowed-host", "trusted.example"]), 0)
        self.assertIn("protocol_relative", out.getvalue())

    def test_demo_numbers(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--demo"]), 0)
        text = out.getvalue()
        self.assertIn("放行 8/12", text)
        self.assertIn("拦截 12/12", text)
        self.assertIn("放行 8/8", text)


if __name__ == "__main__":
    unittest.main()
