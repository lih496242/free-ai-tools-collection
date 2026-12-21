#!/usr/bin/env python3
"""phish-link-guard: local, offline lookalike-login / phishing-link detector.

Analyzes a URL and an optional saved HTML snapshot. It NEVER fetches the
URL, never submits anything, and never asks for credentials. The point is
evidence a human can re-check: which brand is being imitated, how the host
differs from the official domain, and where a password form would send data.

Usage:
    python3 phish_guard.py https://example.com/login
    python3 phish_guard.py --html snapshot.html https://example.com/login
    python3 phish_guard.py --demo          # 30 spoof + 20 legit local samples
"""
import argparse
import html as html_mod
import ipaddress
import json
import re
import sys
import unicodedata
from urllib.parse import urlparse

# brand -> official registrable domains (exact host or subdomain of these = ok)
BRANDS = {
    "telegram": ["telegram.org", "t.me"],
    "paypal": ["paypal.com"],
    "binance": ["binance.com"],
    "okx": ["okx.com"],
    "coinbase": ["coinbase.com"],
    "google": ["google.com", "accounts.google.com"],
    "apple": ["apple.com", "icloud.com"],
    "microsoft": ["microsoft.com", "live.com", "microsoftonline.com"],
    "amazon": ["amazon.com"],
    "facebook": ["facebook.com", "fb.com"],
    "instagram": ["instagram.com"],
    "whatsapp": ["whatsapp.com"],
    "netflix": ["netflix.com"],
    "steam": ["steampowered.com", "steamcommunity.com"],
    "metamask": ["metamask.io"],
    "trustwallet": ["trustwallet.com"],
    "tether": ["tether.to"],
    "usdt": [],
}
RISKY_TLDS = {"xyz", "top", "click", "link", "online", "site", "fun", "icu",
              "buzz", "live", "vip", "work", "monster", "quest", "rest"}
SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "goo.gl", "rb.gy", "cutt.ly",
              "is.gd", "s.id", "rebrand.ly"}
URGENCY = ["verify now", "account suspended", "account locked", "立即验证",
           "账户已被冻结", "账号异常", "马上验证", "urgent action",
           "confirm your identity", "安全验证", "登录异常"]
SECRET_ASK = ["seed phrase", "mnemonic", "private key", "助记词", "私钥",
              "recovery phrase", "login code", "验证码发给我", "把验证码"]

LEET = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s",
                      "7": "t", "@": "a", "$": "s"})


def normalize_label(label: str) -> str:
    """Fold leet/homoglyph-ish tricks so paypa1 / te1egram compare equal."""
    s = unicodedata.normalize("NFKD", label.lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.translate(LEET)
    s = s.replace("rn", "m").replace("vv", "w").replace("-", "").replace("_", "")
    return re.sub(r"[^a-z0-9]", "", s)


def edit_distance(a: str, b: str, cap: int = 2) -> int:
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
        if min(prev) > cap:
            return cap + 1
    return prev[-1]


def registrable(host: str) -> str:
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def is_official(host: str, brand: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in BRANDS[brand])


def analyze(url: str, page_html: str = "") -> dict:
    if "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    host = (p.hostname or "").lower().rstrip(".")
    findings = []  # (points, evidence)

    def add(points, evidence):
        findings.append((points, evidence))

    if not host:
        return {"url": url, "host": host, "score": 100, "verdict": "block",
                "findings": ["URL 里解析不出主机名"]}
    if p.scheme == "http":
        add(15, "明文 http：登录页用 http，密码在路上就是裸奔")
    if p.username or "@" in url.split("://", 1)[1].split("/")[0]:
        add(45, "URL 里藏了 @：@ 前面是幌子，浏览器真正去的是 @ 后面的主机")
    try:
        ipaddress.ip_address(host)
        add(30, f"主机是裸 IP {host}：正经品牌登录页不会用 IP 地址")
    except ValueError:
        pass
    if "xn--" in host:
        add(30, "域名是 punycode（xn--）：多半在用形近字符冒充品牌字母")
    if host in SHORTENERS:
        add(20, f"短链接 {host}：真实目的地被藏起来，先展开再判断")
    if p.port and p.port not in (80, 443):
        add(10, f"非标准端口 {p.port}：品牌登录页极少这样")
    labels = host.split(".")
    if len(labels) >= 5:
        add(10, f"子域名层级 {len(labels)} 层：层级越深越像把品牌名塞进子域名骗人")
    tld = labels[-1] if labels else ""
    if tld in RISKY_TLDS:
        add(8, f"高风险廉价后缀 .{tld}：仿冒站批量注册最爱")

    official_brand = next((b for b in BRANDS if is_official(host, b)), None)
    norm_labels = [normalize_label(x) for x in labels]
    joined = "".join(norm_labels[:-1])  # everything except TLD
    imitated = None
    if not official_brand:
        for brand in BRANDS:
            if brand in norm_labels[:-1]:
                # brand as subdomain/label but registrable domain is someone else
                if registrable(host) not in BRANDS[brand]:
                    add(45, f"品牌名 {brand} 出现在子域名里，但真正域名是 "
                            f"{registrable(host)}，不是官方域名")
                    imitated = brand
                    break
            if brand in joined:
                add(45, f"域名里拼进了品牌名 {brand}（{host}），"
                        f"官方域名是 {'/'.join(BRANDS[brand]) or '无（USDT 是币种名，正规发行方是 tether.to）'}")
                imitated = brand
                break
            for lab in norm_labels[:-1]:
                if len(brand) >= 5 and 0 < edit_distance(lab, brand) <= 1:
                    add(45, f"域名片段 {lab} 与品牌 {brand} 只差一个字母"
                            f"（形近仿冒），官方域名是 {'/'.join(BRANDS[brand])}")
                    imitated = brand
                    break
            if imitated:
                break

    if not official_brand:
        path_norm = normalize_label(p.path or "")
        for brand in BRANDS:
            if brand != "usdt" and brand in path_norm:
                add(25, f"链接路径里写着品牌 {brand}，但域名 {host} 不是官方域名"
                        f"（{'/'.join(BRANDS[brand])}）")
                imitated = imitated or brand
                break
        lure = [w for w in ("airdrop", "claim", "giveaway", "bonus", "freeusdt")
                if w in joined + path_norm]
        if lure:
            add(20, f"域名/路径带空投领奖话术（{'、'.join(lure)}）："
                    f"天上掉币先要你连钱包，基本是骗局")

    text = ""
    if page_html:
        text = html_mod.unescape(re.sub(r"<[^>]+>", " ", page_html)).lower()
        has_password = bool(re.search(
            r'<input[^>]+type\s*=\s*["\']?password', page_html, re.I))
        forms = re.findall(r'<form[^>]*action\s*=\s*["\']([^"\']*)["\']',
                           page_html, re.I)
        for action in forms:
            ap = urlparse(action)
            if ap.hostname and ap.hostname.lower() != host:
                add(40, f"表单把数据发到另一个域名 {ap.hostname}，"
                        f"和页面域名 {host} 对不上")
            if ap.scheme == "http":
                add(25, "表单用 http 提交：密码明文外发")
        if has_password and not official_brand:
            add(15, "页面有密码框，但域名不是任何品牌的官方域名")
        if not official_brand:
            for brand in BRANDS:
                if brand != "usdt" and brand in text:
                    add(30, f"页面文案自称 {brand}，但域名 {host} 不是官方域名")
                    imitated = imitated or brand
                    break
        for w in URGENCY:
            if w in text:
                add(10, f"文案在催你：出现「{w}」这类冻结/立即验证话术")
                break
        for w in SECRET_ASK:
            if w in text:
                add(40, f"页面索要「{w}」：正规平台永远不会要你的助记词/私钥/验证码")
                break
        if re.search(r'<iframe[^>]+(width|height)\s*=\s*["\']?[01]\b',
                     page_html, re.I):
            add(15, "页面藏了 0/1 像素的 iframe：常见于偷偷加载第三方内容")

    score = min(100, sum(pt for pt, _ in findings))
    verdict = "block" if score >= 40 else "warn" if score >= 20 else "ok"
    return {"url": url, "host": host, "score": score, "verdict": verdict,
            "imitated_brand": imitated,
            "findings": [e for _, e in sorted(findings, reverse=True)]}


# ---- local acceptance samples: 30 spoof + 20 legit, all constructed ----
def _spoof_samples():
    s = [
        "https://te1egram-login.xyz/verify",
        "https://telegram.org.evil-example.com/login",
        "https://telegram-verify.top/",
        "https://paypa1.com/signin",
        "https://paypal-secure-login.click/",
        "https://www.paypal.com@evil-example.net/login",
        "https://binance-verify.online/login",
        "https://binanc3.com/login",
        "https://okx-wallet-verify.site/",
        "https://coinbase-login-verify.xyz/",
        "https://accounts-google-verify.top/signin",
        "https://g00gle-login.xyz/",
        "https://apple-id-verify.icu/",
        "https://microsoft-login-verify.work/",
        "https://amazon-verify-account.buzz/",
        "https://facebook-login-verify.fun/",
        "https://instagram-verify-badge.xyz/",
        "https://whatsapp-verify-code.top/",
        "https://netflix-payment-verify.click/",
        "https://steamcommunity-login.xyz/",
        "https://metamask-verify-wallet.online/",
        "https://trustwallet-restore.site/",
        "https://xn--telegam-2ya.example.com/",
        "http://185.220.10.5/telegram/login",
        "https://login.telegram.verify-account.example.net/",
        "https://usdt-airdrop-claim.xyz/",
        "https://tether-usdt-verify.top/",
        "https://bit.ly/3xYzAbc",
        "https://secure-login.example.com:8443/paypal",
        "https://paypai.com/login",
    ]
    return s


def _legit_samples():
    return [
        "https://telegram.org/", "https://web.telegram.org/k/",
        "https://t.me/Hongshange", "https://www.paypal.com/signin",
        "https://www.binance.com/en/login", "https://www.okx.com/login",
        "https://accounts.google.com/signin", "https://www.google.com/",
        "https://appleid.apple.com/", "https://login.microsoftonline.com/",
        "https://www.amazon.com/", "https://www.facebook.com/login",
        "https://www.instagram.com/accounts/login/",
        "https://web.whatsapp.com/", "https://www.netflix.com/login",
        "https://store.steampowered.com/login/",
        "https://metamask.io/download/", "https://trustwallet.com/",
        "https://github.com/login", "https://example.com/about",
    ]


def demo() -> dict:
    spoof = _spoof_samples()
    legit = _legit_samples()
    caught = [u for u in spoof if analyze(u)["verdict"] in ("warn", "block")]
    missed = [u for u in spoof if u not in caught]
    false_pos = [u for u in legit if analyze(u)["verdict"] != "ok"]
    return {"spoof_total": len(spoof), "spoof_caught": len(caught),
            "missed": missed, "legit_total": len(legit),
            "false_positives": false_pos}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("url", nargs="?")
    ap.add_argument("--html", help="saved HTML snapshot to analyze locally")
    ap.add_argument("--demo", action="store_true",
                    help="run 30 spoof + 20 legit local acceptance samples")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.demo:
        r = demo()
        print(f"仿冒样本 {r['spoof_total']} 个，检出 {r['spoof_caught']} 个"
              f"（漏检 {r['missed'] or '无'}）")
        print(f"正常样本 {r['legit_total']} 个，误拦 "
              f"{len(r['false_positives'])} 个（{r['false_positives'] or '无'}）")
        return 0
    if not args.url:
        ap.error("给一个 URL，或用 --demo 跑验收样本")
    page = ""
    if args.html:
        with open(args.html, encoding="utf-8", errors="replace") as f:
            page = f.read()
    r = analyze(args.url, page)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        label = {"block": "⛔ 高风险，别输账号密码",
                 "warn": "⚠️ 可疑，先核对官方域名",
                 "ok": "✅ 未发现仿冒证据（不等于保证安全）"}[r["verdict"]]
        print(f"{label}  风险分 {r['score']}/100  主机 {r['host']}")
        for f in r["findings"]:
            print(f"  - {f}")
    return 0 if r["verdict"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
