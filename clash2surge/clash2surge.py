#!/usr/bin/env python3
"""Convert the `proxies:` section of a Clash (Meta) YAML config into a
Surge configuration.

Supported protocols (converted):
    Trojan, Shadowsocks (ss), AnyTLS, VMess, Hysteria2 (hy2)

Explicitly NOT supported by Surge, therefore skipped with a warning:
    VLESS  -- Surge has no VLESS implementation. Nodes using it cannot be
              converted; they are reported by name and counted, never
              silently dropped or rewritten as another protocol.

Any other protocol type is likewise skipped with a warning.

Usage:
    python3 clash2surge.py input.yaml output.conf
    python3 clash2surge.py input.yaml -            # write to stdout
    cat input.yaml | python3 clash2surge.py - output.conf
    python3 clash2surge.py input.yaml output.conf --proxy-only

The input is a local file you already have (e.g. a Clash profile YAML).
This tool never fetches subscription URLs and needs no network access.

YAML parsing uses PyYAML when available and falls back to a small
built-in parser for the common block-style `proxies:` layout, so the
tool also runs with a bare Python 3.9+ standard library.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field

SUPPORTED_TYPES = {"trojan", "ss", "shadowsocks", "anytls", "vmess",
                   "hysteria2", "hy2"}

# Names providers use for account-info pseudo-nodes rather than real
# servers (remaining traffic, expiry date, ...). Filtered by default;
# pass --keep-info to keep them.
INFO_NAME_RE = re.compile(
    r"剩余|到期|流量|官网|套餐|重置|expire|traffic|remaining", re.IGNORECASE)


@dataclass
class ConvertResult:
    lines: list[str] = field(default_factory=list)          # Surge proxy lines
    names: list[str] = field(default_factory=list)          # converted names
    skipped_vless: list[str] = field(default_factory=list)  # VLESS node names
    skipped_other: list[tuple[str, str]] = field(default_factory=list)
    filtered_info: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Input parsing
# --------------------------------------------------------------------------

def parse_clash(text: str, force_fallback: bool = False) -> list[dict]:
    """Return the list of proxy dicts from Clash YAML text."""
    if not force_fallback:
        try:
            import yaml  # type: ignore
        except ImportError:
            pass
        else:
            data = yaml.safe_load(text)
            if not isinstance(data, dict) or not isinstance(
                    data.get("proxies"), list):
                raise ValueError("no 'proxies:' list found in the YAML")
            return [p for p in data["proxies"] if isinstance(p, dict)]
    return _parse_proxies_fallback(text)


def _parse_proxies_fallback(text: str) -> list[dict]:
    """Minimal parser for block-style `proxies:` entries (no PyYAML).

    Handles the flat `key: value` pairs most providers emit. Nested
    mappings (ws-opts, plugin-opts) are flattened with dotted keys,
    e.g. ``ws-opts.path``. Flow-style ``- {name: ..., type: ...}``
    entries are not supported here; install PyYAML for those.
    """
    match = re.search(r"^proxies:\s*\n(.*?)(?=^\S|\Z)", text, re.S | re.M)
    if not match:
        raise ValueError("no 'proxies:' section found in the YAML")
    proxies: list[dict] = []
    current: dict | None = None
    parent_key: str | None = None
    for raw in match.group(1).splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        item = re.match(r"^(\s*)-\s+(.*)$", raw)
        if item:
            current = {}
            proxies.append(current)
            parent_key = None
            raw = item.group(2)
            if not raw.strip():
                continue
        if current is None:
            continue
        pair = re.match(r"^(\s*)([\w-]+):\s*(.*?)\s*$", raw)
        if not pair:
            continue
        indent, key, value = len(pair.group(1)), pair.group(2), pair.group(3)
        value = value.strip("'\"")
        if value == "":
            parent_key = key  # nested mapping follows
            continue
        if parent_key and indent >= 6:
            current[f"{parent_key}.{key}"] = value
        else:
            parent_key = None
            current[key] = value
    return [p for p in proxies if p]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "yes", "1")


def _get(proxy: dict, *keys, default=None):
    """Fetch a field, tolerating dotted keys from the fallback parser."""
    for key in keys:
        if key in proxy and proxy[key] not in (None, ""):
            return proxy[key]
        # nested dict form, e.g. ws-opts: {headers: {Host: example.com}}
        if "." in key:
            node = proxy
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    node = None
                    break
                node = node[part]
            if node not in (None, ""):
                return node
    return default


def _clean_name(name: str) -> str:
    """Surge proxy names must not contain ',' or '='."""
    cleaned = re.sub(r"[,=]", " ", str(name)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "unnamed"


def _sni(proxy: dict) -> str | None:
    sni = _get(proxy, "sni", "servername")
    return str(sni) if sni else None


def _tls_params(proxy: dict) -> list[str]:
    params = []
    if _sni(proxy):
        params.append(f"sni={_sni(proxy)}")
    if _truthy(proxy.get("skip-cert-verify", False)):
        params.append("skip-cert-verify=true")
    return params


def _udp_param(proxy: dict) -> list[str]:
    # Clash defaults vary by client; relay UDP unless explicitly off.
    if "udp" in proxy and not _truthy(proxy["udp"]):
        return []
    return ["udp-relay=true"]


def _ws_params(proxy: dict) -> list[str] | None:
    """WebSocket transport params, or None if the transport is one we
    cannot express in Surge (grpc, h2, ...)."""
    network = str(proxy.get("network", "tcp")).lower()
    if network in ("tcp", ""):
        return []
    if network != "ws":
        return None
    params = ["ws=true"]
    path = _get(proxy, "ws-opts.path", "ws-path")
    if path:
        params.append(f"ws-path={path}")
    host = _get(proxy, "ws-opts.headers.Host", "ws-opts.headers.host")
    if host:
        params.append(f"ws-headers=Host:{host}")
    return params


# --------------------------------------------------------------------------
# Per-protocol conversion. Each returns a Surge line, or raises
# ValueError with the reason the node cannot be converted.
# --------------------------------------------------------------------------

def _require(proxy: dict, key: str, label: str | None = None) -> str:
    value = proxy.get(key)
    if value in (None, ""):
        raise ValueError(f"missing required field '{label or key}'")
    return str(value)


def _convert_trojan(name: str, p: dict) -> str:
    ws = _ws_params(p)
    if ws is None:
        raise ValueError(f"unsupported transport '{p.get('network')}'")
    params = [f"password={_require(p, 'password')}"] + _tls_params(p) \
        + ws + _udp_param(p)
    return f"{name} = trojan, {p['server']}, {p['port']}, " + ", ".join(params)


def _convert_anytls(name: str, p: dict) -> str:
    params = [f"password={_require(p, 'password')}"] + _tls_params(p) \
        + _udp_param(p)
    return f"{name} = anytls, {p['server']}, {p['port']}, " + ", ".join(params)


def _convert_ss(name: str, p: dict) -> str:
    params = [f"encrypt-method={_require(p, 'cipher')}",
              f"password={_require(p, 'password')}"]
    plugin = str(p.get("plugin", "")).lower()
    if plugin == "obfs":
        mode = _get(p, "plugin-opts.mode", default="http")
        params.append(f"obfs={mode}")
        host = _get(p, "plugin-opts.host")
        if host:
            params.append(f"obfs-host={host}")
    elif plugin:
        raise ValueError(f"unsupported ss plugin '{plugin}'")
    params += _udp_param(p)
    return f"{name} = ss, {p['server']}, {p['port']}, " + ", ".join(params)


def _convert_vmess(name: str, p: dict) -> str:
    ws = _ws_params(p)
    if ws is None:
        raise ValueError(f"unsupported transport '{p.get('network')}'")
    tls = _truthy(p.get("tls", False))
    params = [f"username={_require(p, 'uuid')}",
              f"tls={'true' if tls else 'false'}"]
    if tls:
        params += _tls_params(p)
    params += ws + ["vmess-aead=true"] + _udp_param(p)
    return f"{name} = vmess, {p['server']}, {p['port']}, " + ", ".join(params)


def _convert_hysteria2(name: str, p: dict) -> str:
    params = [f"password={_require(p, 'password')}"] + _tls_params(p)
    down = _get(p, "down")
    bandwidth = None
    if down:
        m = re.search(r"\d+", str(down))
        if m:
            bandwidth = m.group(0)
    # Surge requires a download-bandwidth estimate for Hysteria2.
    params.append(f"download-bandwidth={bandwidth or 100}")
    return (f"{name} = hysteria2, {p['server']}, {p['port']}, "
            + ", ".join(params))


_CONVERTERS = {
    "trojan": _convert_trojan,
    "anytls": _convert_anytls,
    "ss": _convert_ss,
    "shadowsocks": _convert_ss,
    "vmess": _convert_vmess,
    "hysteria2": _convert_hysteria2,
    "hy2": _convert_hysteria2,
}


def convert_proxies(proxies: list[dict],
                    keep_info: bool = False) -> ConvertResult:
    result = ConvertResult()
    seen: dict[str, int] = {}
    for proxy in proxies:
        raw_name = str(proxy.get("name", "")).strip()
        if not raw_name:
            result.skipped_other.append(("(unnamed)", "missing 'name'"))
            continue
        if not keep_info and INFO_NAME_RE.search(raw_name):
            result.filtered_info.append(raw_name)
            continue
        ptype = str(proxy.get("type", "")).lower()
        if ptype == "vless":
            # Surge does not implement VLESS. Say so, count it, skip it.
            result.skipped_vless.append(raw_name)
            continue
        converter = _CONVERTERS.get(ptype)
        if converter is None:
            result.skipped_other.append(
                (raw_name, f"unsupported protocol '{ptype or '?'}'"))
            continue
        if not proxy.get("server") or not proxy.get("port"):
            result.skipped_other.append((raw_name, "missing 'server'/'port'"))
            continue
        name = _clean_name(raw_name)
        if name in seen:  # Surge names must be unique
            seen[name] += 1
            name = f"{name}-{seen[name]}"
        else:
            seen[name] = 1
        try:
            line = converter(name, proxy)
        except ValueError as exc:
            result.skipped_other.append((raw_name, str(exc)))
            continue
        result.lines.append(line)
        result.names.append(name)
    return result


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def build_config(result: ConvertResult, proxy_only: bool = False,
                 group_name: str = "Proxy") -> str:
    proxy_section = "[Proxy]\nDIRECT = direct\n" + "\n".join(result.lines)
    if proxy_only:
        return proxy_section + "\n"
    members = ", ".join(result.names)
    return f"""[General]
loglevel = notify
dns-server = system, 223.5.5.5, 8.8.8.8
skip-proxy = 127.0.0.1, localhost, *.local
tun-excluded-routes = 192.168.0.0/16, 10.0.0.0/8, 172.16.0.0/12

{proxy_section}

[Proxy Group]
{group_name} = select, {members}

[Rule]
GEOIP,CN,DIRECT
FINAL,{group_name}
"""


def report(result: ConvertResult, stream) -> None:
    print(f"Converted {len(result.lines)} node(s).", file=stream)
    if result.skipped_vless:
        print(f"WARNING: skipped {len(result.skipped_vless)} VLESS node(s) "
              f"-- Surge does not support VLESS: "
              f"{', '.join(result.skipped_vless)}", file=stream)
    for name, reason in result.skipped_other:
        print(f"WARNING: skipped '{name}': {reason}", file=stream)
    if result.filtered_info:
        print(f"Filtered {len(result.filtered_info)} account-info "
              f"pseudo-node(s): {', '.join(result.filtered_info)}",
              file=stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert Clash YAML proxies to a Surge configuration. "
                    "VLESS nodes are skipped with a warning (Surge does "
                    "not support VLESS).")
    parser.add_argument("input", help="Clash YAML file, or '-' for stdin")
    parser.add_argument("output", help="Surge .conf file to write, "
                                       "or '-' for stdout")
    parser.add_argument("--proxy-only", action="store_true",
                        help="emit only the [Proxy] section")
    parser.add_argument("--keep-info", action="store_true",
                        help="keep account-info pseudo-nodes "
                             "(remaining traffic / expiry entries)")
    parser.add_argument("--group-name", default="Proxy",
                        help="name of the select group (default: Proxy)")
    args = parser.parse_args(argv)

    try:
        text = (sys.stdin.read() if args.input == "-"
                else open(args.input, encoding="utf-8",
                          errors="ignore").read())
    except OSError as exc:
        print(f"error: cannot read input: {exc}", file=sys.stderr)
        return 2
    try:
        proxies = parse_clash(text)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    result = convert_proxies(proxies, keep_info=args.keep_info)
    report(result, sys.stderr)
    if not result.lines:
        print("error: no convertible nodes. If every node is VLESS, this "
              "subscription cannot be used in Surge -- ask the provider "
              "for Trojan/Shadowsocks/AnyTLS/VMess/Hysteria2 nodes.",
              file=sys.stderr)
        return 1

    config = build_config(result, proxy_only=args.proxy_only,
                          group_name=args.group_name)
    if args.output == "-":
        sys.stdout.write(config)
    else:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(config)
        print(f"Wrote {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
