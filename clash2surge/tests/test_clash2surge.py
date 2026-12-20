"""Unit tests for clash2surge. All nodes are fictional; no network use.

Run from the project root:
    python3 -m unittest discover -s tests -v
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import clash2surge as c2s  # noqa: E402

SAMPLE_YAML = """
proxies:
  - name: "Example Trojan"
    type: trojan
    server: trojan.example.com
    port: 443
    password: "example-trojan-password"
    sni: trojan.example.com
  - name: "Example VLESS"
    type: vless
    server: vless.example.com
    port: 443
    uuid: 00000000-1111-2222-3333-555555555555
"""


def convert_one(proxy, **kwargs):
    return c2s.convert_proxies([proxy], **kwargs)


class TestProtocols(unittest.TestCase):
    def test_trojan(self):
        r = convert_one({
            "name": "T1", "type": "trojan", "server": "t.example.com",
            "port": 443, "password": "pw-example", "sni": "t.example.com"})
        self.assertEqual(
            r.lines,
            ["T1 = trojan, t.example.com, 443, password=pw-example, "
             "sni=t.example.com, udp-relay=true"])

    def test_trojan_skip_cert_verify_and_no_sni(self):
        r = convert_one({
            "name": "T2", "type": "trojan", "server": "t.example.com",
            "port": 8443, "password": "pw", "skip-cert-verify": True,
            "udp": False})
        self.assertEqual(
            r.lines,
            ["T2 = trojan, t.example.com, 8443, password=pw, "
             "skip-cert-verify=true"])

    def test_shadowsocks(self):
        r = convert_one({
            "name": "S1", "type": "ss", "server": "s.example.com",
            "port": 8388, "cipher": "aes-256-gcm", "password": "pw"})
        self.assertEqual(
            r.lines,
            ["S1 = ss, s.example.com, 8388, encrypt-method=aes-256-gcm, "
             "password=pw, udp-relay=true"])

    def test_shadowsocks_obfs_plugin(self):
        r = convert_one({
            "name": "S2", "type": "shadowsocks", "server": "s.example.com",
            "port": 8388, "cipher": "chacha20-ietf-poly1305",
            "password": "pw", "plugin": "obfs",
            "plugin-opts": {"mode": "tls", "host": "cdn.example.com"}})
        self.assertIn("obfs=tls", r.lines[0])
        self.assertIn("obfs-host=cdn.example.com", r.lines[0])

    def test_shadowsocks_unsupported_plugin_skipped(self):
        r = convert_one({
            "name": "S3", "type": "ss", "server": "s.example.com",
            "port": 8388, "cipher": "aes-128-gcm", "password": "pw",
            "plugin": "v2ray-plugin"})
        self.assertEqual(r.lines, [])
        self.assertIn("v2ray-plugin", r.skipped_other[0][1])

    def test_anytls(self):
        r = convert_one({
            "name": "A1", "type": "anytls", "server": "a.example.com",
            "port": 443, "password": "pw", "sni": "a.example.com"})
        self.assertEqual(
            r.lines,
            ["A1 = anytls, a.example.com, 443, password=pw, "
             "sni=a.example.com, udp-relay=true"])

    def test_vmess_ws_tls(self):
        r = convert_one({
            "name": "V1", "type": "vmess", "server": "v.example.com",
            "port": 443, "uuid": "00000000-1111-2222-3333-444444444444",
            "tls": True, "servername": "v.example.com", "network": "ws",
            "ws-opts": {"path": "/ws-example",
                        "headers": {"Host": "v.example.com"}}})
        self.assertEqual(
            r.lines,
            ["V1 = vmess, v.example.com, 443, "
             "username=00000000-1111-2222-3333-444444444444, tls=true, "
             "sni=v.example.com, ws=true, ws-path=/ws-example, "
             "ws-headers=Host:v.example.com, vmess-aead=true, "
             "udp-relay=true"])

    def test_vmess_grpc_skipped_with_reason(self):
        r = convert_one({
            "name": "V2", "type": "vmess", "server": "v.example.com",
            "port": 443, "uuid": "00000000-1111-2222-3333-444444444444",
            "network": "grpc"})
        self.assertEqual(r.lines, [])
        self.assertIn("grpc", r.skipped_other[0][1])

    def test_hysteria2_with_down_bandwidth(self):
        r = convert_one({
            "name": "H1", "type": "hysteria2", "server": "h.example.com",
            "port": 443, "password": "pw", "sni": "h.example.com",
            "down": "200 Mbps"})
        self.assertEqual(
            r.lines,
            ["H1 = hysteria2, h.example.com, 443, password=pw, "
             "sni=h.example.com, download-bandwidth=200"])

    def test_hy2_alias_default_bandwidth(self):
        r = convert_one({
            "name": "H2", "type": "hy2", "server": "h.example.com",
            "port": 443, "password": "pw"})
        self.assertIn("download-bandwidth=100", r.lines[0])


class TestSkipping(unittest.TestCase):
    def test_vless_skipped_and_counted(self):
        r = c2s.convert_proxies([
            {"name": "VL1", "type": "vless", "server": "x.example.com",
             "port": 443, "uuid": "00000000-1111-2222-3333-555555555555"},
            {"name": "VL2", "type": "vless", "server": "y.example.com",
             "port": 443, "uuid": "00000000-1111-2222-3333-666666666666"},
            {"name": "T1", "type": "trojan", "server": "t.example.com",
             "port": 443, "password": "pw"},
        ])
        self.assertEqual(r.skipped_vless, ["VL1", "VL2"])
        self.assertEqual(len(r.lines), 1)
        self.assertNotIn("vless", r.lines[0])

    def test_unknown_protocol_skipped(self):
        r = convert_one({"name": "X1", "type": "snell",
                         "server": "x.example.com", "port": 443})
        self.assertEqual(r.lines, [])
        self.assertIn("snell", r.skipped_other[0][1])

    def test_missing_password_skipped_not_broken_line(self):
        r = convert_one({"name": "T9", "type": "trojan",
                         "server": "t.example.com", "port": 443})
        self.assertEqual(r.lines, [])
        self.assertIn("password", r.skipped_other[0][1])

    def test_info_pseudo_node_filtered_by_default(self):
        proxy = {"name": "剩余流量 100 GB", "type": "trojan",
                 "server": "info.example.com", "port": 443,
                 "password": "pw"}
        self.assertEqual(convert_one(proxy).filtered_info,
                         ["剩余流量 100 GB"])
        self.assertEqual(len(convert_one(proxy, keep_info=True).lines), 1)

    def test_duplicate_names_deduped_and_commas_cleaned(self):
        node = {"name": "Node, A", "type": "trojan",
                "server": "t.example.com", "port": 443, "password": "pw"}
        r = c2s.convert_proxies([dict(node), dict(node)])
        self.assertEqual(r.names, ["Node A", "Node A-2"])


class TestParsingAndCli(unittest.TestCase):
    def test_parse_yaml_sample(self):
        proxies = c2s.parse_clash(SAMPLE_YAML)
        self.assertEqual([p["name"] for p in proxies],
                         ["Example Trojan", "Example VLESS"])

    def test_fallback_parser_without_pyyaml(self):
        proxies = c2s.parse_clash(SAMPLE_YAML, force_fallback=True)
        self.assertEqual(len(proxies), 2)
        r = c2s.convert_proxies(proxies)
        self.assertEqual(len(r.lines), 1)
        self.assertEqual(r.skipped_vless, ["Example VLESS"])

    def test_no_proxies_section_raises(self):
        with self.assertRaises(ValueError):
            c2s.parse_clash("port: 7890\n", force_fallback=True)

    def test_build_config_full_and_proxy_only(self):
        r = c2s.convert_proxies(c2s.parse_clash(SAMPLE_YAML))
        full = c2s.build_config(r)
        self.assertIn("[Proxy]", full)
        self.assertIn("Proxy = select, Example Trojan", full)
        self.assertIn("FINAL,Proxy", full)
        only = c2s.build_config(r, proxy_only=True)
        self.assertTrue(only.startswith("[Proxy]"))
        self.assertNotIn("[Rule]", only)

    def test_cli_all_vless_exits_nonzero_with_warning(self):
        import tempfile
        with tempfile.NamedTemporaryFile(
                "w", suffix=".yaml", delete=False) as fh:
            fh.write("proxies:\n  - name: Only VLESS\n    type: vless\n"
                     "    server: v.example.com\n    port: 443\n"
                     "    uuid: 00000000-1111-2222-3333-555555555555\n")
            path = fh.name
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                code = c2s.main([path, "-"])
        finally:
            os.unlink(path)
        self.assertEqual(code, 1)
        self.assertIn("skipped 1 VLESS", err.getvalue())
        self.assertIn("Surge does not support VLESS", err.getvalue())

    def test_cli_stdout_output(self):
        import tempfile
        with tempfile.NamedTemporaryFile(
                "w", suffix=".yaml", delete=False) as fh:
            fh.write(SAMPLE_YAML)
            path = fh.name
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = c2s.main([path, "-", "--proxy-only"])
        finally:
            os.unlink(path)
        self.assertEqual(code, 0)
        self.assertIn("Example Trojan = trojan", out.getvalue())
        self.assertIn("skipped 1 VLESS", err.getvalue())


if __name__ == "__main__":
    unittest.main()
