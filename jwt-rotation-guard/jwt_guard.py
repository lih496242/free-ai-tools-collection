#!/usr/bin/env python3
"""JWT key-rotation rehearsal guard.

Real HS256 sign/verify (stdlib hmac), then replay a rotation plan:
tokens are issued every `step_min` minutes across the switch, each is
verified at several ages while still valid, against the verifier's
keyring as it exists at that moment (JWKS publish / retire times).
A still-valid token that fails verification is a misrejection — the
"rotated the key, kicked everyone offline" failure, located by kid,
reason and time window before you ship the rotation.

Times are minutes relative to the issuer switch (t=0 starts signing
with the new kid). Demo secrets only; never put real keys in a plan.
"""
import argparse, base64, hashlib, hmac, json, sys

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

def b64u_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

def sign_jwt(payload: dict, secret: bytes, kid: str, alg: str = "HS256") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    seg = b64u(json.dumps(header, separators=(",", ":")).encode()) + "." + \
          b64u(json.dumps(payload, separators=(",", ":")).encode())
    if alg == "none":
        return seg + "."
    sig = hmac.new(secret, seg.encode(), hashlib.sha256).digest()
    return seg + "." + b64u(sig)

class Reject(Exception):
    def __init__(self, reason): self.reason = reason

def verify_jwt(token: str, keyring: dict, now_min: float,
               leeway_min: float = 0, allowed_algs=("HS256",)) -> dict:
    """keyring: kid -> secret bytes, as the verifier knows it right now."""
    try:
        h_seg, p_seg, s_seg = token.split(".")
        header = json.loads(b64u_decode(h_seg))
        payload = json.loads(b64u_decode(p_seg))
    except Exception:
        raise Reject("malformed")
    if header.get("alg") not in allowed_algs:
        raise Reject("alg_not_allowed:" + str(header.get("alg")))
    kid = header.get("kid")
    if kid not in keyring:
        raise Reject("unknown_kid:" + str(kid))
    expect = hmac.new(keyring[kid], (h_seg + "." + p_seg).encode(),
                      hashlib.sha256).digest()
    try:
        got = b64u_decode(s_seg)
    except Exception:
        raise Reject("bad_signature")
    if not hmac.compare_digest(expect, got):
        raise Reject("bad_signature")
    if payload.get("exp") is not None and now_min > payload["exp"] + leeway_min:
        raise Reject("expired")
    if payload.get("nbf") is not None and now_min + leeway_min < payload["nbf"]:
        raise Reject("not_yet_valid")
    return payload

OLD_SECRET = b"demo-old-secret-do-not-use-in-prod"
NEW_SECRET = b"demo-new-secret-do-not-use-in-prod"

def verifier_keyring(plan: dict, t: float) -> dict:
    ring = {}
    if t < plan["old_retire_min"]:
        ring["key-old"] = OLD_SECRET
    if t >= plan["new_publish_min"]:
        ring["key-new"] = NEW_SECRET
    return ring

def audit_rotation(plan: dict) -> dict:
    """Replay issuance+verification; report misrejected valid tokens."""
    ttl = plan["token_ttl_min"]; step = plan.get("step_min", 5)
    skew = plan.get("verifier_clock_skew_min", 0)   # verifier clock ahead by this
    leeway = plan.get("leeway_min", 0)
    start = plan.get("start_min", -ttl)
    horizon = plan.get("horizon_min", max(plan["old_retire_min"], plan["new_publish_min"]) + ttl)
    ages = [0, ttl / 2, ttl - 1]
    bad_tokens, windows = {}, {}
    issued = checked = 0
    t = start
    while t <= horizon:
        kid = "key-old" if t < 0 else "key-new"
        secret = OLD_SECRET if kid == "key-old" else NEW_SECRET
        token = sign_jwt({"sub": "user-1", "iat": t, "exp": t + ttl}, secret, kid)
        issued += 1
        for age in ages:
            vt = t + age
            if vt > horizon + ttl:
                continue
            checked += 1
            try:
                verify_jwt(token, verifier_keyring(plan, vt), vt + skew, leeway)
            except Reject as r:
                if r.reason == "expired" and skew > leeway:
                    reason = "clock_skew_expired:" + kid
                elif r.reason.startswith("unknown_kid"):
                    reason = r.reason
                else:
                    reason = r.reason + ":" + kid
                bad_tokens.setdefault(t, reason)
                w = windows.setdefault(reason, {"kid": kid, "first_verify_min": vt,
                                                "last_verify_min": vt, "checks": 0})
                w["first_verify_min"] = min(w["first_verify_min"], vt)
                w["last_verify_min"] = max(w["last_verify_min"], vt)
                w["checks"] += 1
        t += step
    findings = [{"reason": k, **v} for k, v in sorted(windows.items())]
    return {"issued": issued, "checks": checked,
            "misrejected_tokens": len(bad_tokens), "findings": findings,
            "safe": not bad_tokens,
            "advice": advice(plan)}

def advice(plan: dict) -> list:
    out = []
    if plan["new_publish_min"] > 0:
        out.append(f"新 kid 晚发布 {plan['new_publish_min']} 分钟：先把新公钥进 JWKS 并等缓存刷新，再切换签发")
    earliest_retire = plan["token_ttl_min"] + plan.get("leeway_min", 0) + abs(plan.get("verifier_clock_skew_min", 0))
    if plan["old_retire_min"] < earliest_retire:
        out.append(f"旧 kid 退役太早：至少等到切换后 {earliest_retire} 分钟（token TTL+leeway+时钟偏差），现在是 {plan['old_retire_min']}")
    if not out:
        out.append("重叠窗口足够：新钥先发布、旧钥等存量 token 全部过期再退役")
    return out

BAD_PLANS = [
    {"name": "retire_at_switch", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 0},
    {"name": "retire_30m", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 30},
    {"name": "retire_90m", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 90},
    {"name": "publish_30m_late", "token_ttl_min": 120, "new_publish_min": 30, "old_retire_min": 180},
    {"name": "publish_5m_late", "token_ttl_min": 60, "new_publish_min": 5, "old_retire_min": 120},
    {"name": "both_late_and_early", "token_ttl_min": 120, "new_publish_min": 30, "old_retire_min": 30},
    {"name": "long_ttl_retire_early", "token_ttl_min": 1440, "new_publish_min": -60, "old_retire_min": 720},
    {"name": "skew_10m_no_leeway", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 180,
     "verifier_clock_skew_min": 10, "leeway_min": 0},
    {"name": "skew_beats_leeway", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 180,
     "verifier_clock_skew_min": 10, "leeway_min": 5},
    {"name": "jwks_cache_1h", "token_ttl_min": 30, "new_publish_min": 60, "old_retire_min": 90},
    {"name": "retire_before_publish", "token_ttl_min": 120, "new_publish_min": 60, "old_retire_min": 30},
    {"name": "short_ttl_still_early", "token_ttl_min": 15, "new_publish_min": -10, "old_retire_min": 5},
]
CLEAN_PLANS = [
    {"name": "textbook", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 180},
    {"name": "publish_at_switch", "token_ttl_min": 120, "new_publish_min": 0, "old_retire_min": 120},
    {"name": "long_overlap", "token_ttl_min": 1440, "new_publish_min": -1440, "old_retire_min": 2880},
    {"name": "skew_covered_by_leeway", "token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 180,
     "verifier_clock_skew_min": 5, "leeway_min": 10},
    {"name": "short_ttl", "token_ttl_min": 15, "new_publish_min": -15, "old_retire_min": 30},
    {"name": "exact_boundary", "token_ttl_min": 60, "new_publish_min": -1, "old_retire_min": 60},
    {"name": "publish_day_before", "token_ttl_min": 480, "new_publish_min": -1440, "old_retire_min": 960},
    {"name": "generous_leeway", "token_ttl_min": 120, "new_publish_min": -30, "old_retire_min": 240,
     "verifier_clock_skew_min": 3, "leeway_min": 15},
]

def acceptance() -> dict:
    bad = [(p["name"], audit_rotation(p)["misrejected_tokens"]) for p in BAD_PLANS]
    clean = [(p["name"], audit_rotation(p)["misrejected_tokens"]) for p in CLEAN_PLANS]
    return {"bad_detected": sum(1 for _, n in bad if n > 0), "bad_total": len(bad),
            "clean_false_alarms": sum(1 for _, n in clean if n > 0),
            "clean_total": len(clean), "bad": bad, "clean": clean}

DEMO_BAD = {"token_ttl_min": 120, "new_publish_min": 30, "old_retire_min": 30}
DEMO_SAFE = {"token_ttl_min": 120, "new_publish_min": -60, "old_retire_min": 180}

def main(argv=None):
    ap = argparse.ArgumentParser(description="JWT 密钥轮换演练守卫")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--acceptance", action="store_true")
    ap.add_argument("--audit", metavar="PLAN_JSON")
    a = ap.parse_args(argv)
    if a.acceptance:
        r = acceptance()
        print(f"坏轮换检出 {r['bad_detected']}/{r['bad_total']}，干净计划误拦 {r['clean_false_alarms']}/{r['clean_total']}")
        for name, n in r["bad"]:
            print(f"  [bad] {name}: 误拒 {n} 个有效 token")
        return 0 if r["bad_detected"] == r["bad_total"] and r["clean_false_alarms"] == 0 else 1
    if a.audit:
        plan = json.load(open(a.audit, encoding="utf-8"))
        r = audit_rotation(plan)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r["safe"] else 1
    for label, plan in [("坏轮换（新钥晚发布30分、旧钥30分就退役）", DEMO_BAD),
                        ("安全轮换（新钥提前60分发布、旧钥180分退役）", DEMO_SAFE)]:
        r = audit_rotation(plan)
        print(f"[{label}] 发行 {r['issued']} 个 token，误拒有效 token {r['misrejected_tokens']} 个")
        for f in r["findings"]:
            print(f"  🔴 {f['reason']} 验证时刻 {f['first_verify_min']}~{f['last_verify_min']} 分钟，共 {f['checks']} 次")
        for s in r["advice"]:
            print("  →", s)
    return 0

if __name__ == "__main__":
    sys.exit(main())
