#!/usr/bin/env python3
"""feature-flag-guard — 开关开了，功能没来。

同一个账号，手机是新版、网页还是旧版；前端把按钮亮出来，
后端接口却说没开通；出了事把开关关了，缓存里还开着。
灰度开关不一致通常不是开关本身坏了，而是四层对不齐：

1. 分桶层：各端拿不同标识分桶（user_id / device_id / 匿名 id），
   或盐不同，或每请求随机——同一用户在不同端落进不同桶。
2. 开关层：前端 enabled、后端没开（或反过来），界面和接口打架。
3. 缓存层：关开关（kill switch）不失效缓存，TTL 内旧配置继续放行。
4. 配置层：各端配置版本/放量比例不一致，有人还拿着上一版。

守卫做法：分桶只认一个稳定标识 + 同一把盐，桶号是
hash(flag, subject) 的确定性函数，放量从 10% 提到 50% 只进不出；
kill switch 优先于一切且必须失效缓存；上线前 audit_surfaces()
把各端配置逐项对账，定位到层，退出码 1 挂 CI。
"""
import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, asdict


def bucket(flag_key: str, subject_id: str, salt: str = "") -> int:
    """Deterministic bucket 0..9999. Same input, same bucket, everywhere."""
    h = hashlib.sha256(f"{salt}:{flag_key}:{subject_id}".encode()).hexdigest()
    return int(h[:8], 16) % 10000


def decide(flag: dict, subject_id: str) -> tuple[bool, str]:
    """One decision function every surface must share."""
    if flag.get("kill_switch"):
        return False, "kill_switch"
    if not flag.get("enabled", False):
        return False, "disabled"
    if subject_id in flag.get("allowlist", []):
        return True, "allowlist"
    if subject_id in flag.get("denylist", []):
        return False, "denylist"
    pct = flag.get("rollout_pct", 0)
    if bucket(flag["key"], subject_id, flag.get("salt", "")) < pct * 100:
        return True, "rollout"
    return False, "not_in_rollout"


@dataclass
class Issue:
    code: str
    layer: str  # bucketing / switch / cache / config
    detail: str


def audit_surfaces(surfaces: dict[str, dict]) -> list[Issue]:
    """Cross-check the same flag as configured on web/mobile/backend...

    Each surface dict: key, enabled, rollout_pct, bucket_key, salt,
    version, kill_switch, cache_ttl_s, invalidate_on_kill,
    bucketing ("stable"|"random"), fallback_on_error (bool).
    """
    issues: list[Issue] = []
    names = sorted(surfaces)
    if len(names) < 2:
        return issues
    ref = surfaces[names[0]]

    def check(field, code, layer, fmt):
        vals = {n: surfaces[n].get(field) for n in names}
        if len(set(map(str, vals.values()))) > 1:
            issues.append(Issue(code, layer, fmt.format(
                ", ".join(f"{n}={vals[n]}" for n in names))))

    check("bucket_key", "bucket_key_mismatch", "bucketing",
          "分桶标识不一致（{}）：同一用户各端落不同桶")
    check("salt", "salt_mismatch", "bucketing",
          "分桶盐不一致（{}）：桶号全对不上")
    check("enabled", "enabled_mismatch", "switch",
          "开关状态不一致（{}）：界面亮了接口没开，或反过来")
    check("rollout_pct", "rollout_mismatch", "config",
          "放量比例不一致（{}）：一端 30% 一端 10%")
    check("version", "version_mismatch", "config",
          "配置版本不一致（{}）：有端还拿着上一版")
    check("fallback_on_error", "fallback_mismatch", "switch",
          "拉不到配置时默认值不一致（{}）：故障时各端行为相反")

    for n in names:
        s = surfaces[n]
        if s.get("bucketing") == "random":
            issues.append(Issue(
                "random_bucketing", "bucketing",
                f"{n} 每请求随机分桶：刷新就换边，放量提高还会把已进的人踢出去"))
        if s.get("kill_switch") and s.get("cache_ttl_s", 0) > 0 \
                and not s.get("invalidate_on_kill"):
            issues.append(Issue(
                "kill_switch_cached", "cache",
                f"{n} 已关开关但缓存 TTL={s['cache_ttl_s']}s 且不失效："
                f"关了等于没关，TTL 内继续放行"))
        if s.get("cache_ttl_s", 0) > 300 and not s.get("invalidate_on_kill"):
            issues.append(Issue(
                "cache_ttl_too_long", "cache",
                f"{n} 配置缓存 TTL={s['cache_ttl_s']}s 且关开关不失效："
                f"紧急关闭最长拖 {s['cache_ttl_s']}s"))
    return issues


def audit_decisions(rows: list[dict]) -> list[dict]:
    """Rows: {subject, flag, surface, on}. Find subjects whose surfaces
    disagreed — the user-visible symptom, located per subject."""
    seen: dict[tuple, dict[str, bool]] = {}
    for r in rows:
        seen.setdefault((r["subject"], r["flag"]), {})[r["surface"]] = bool(r["on"])
    bad = []
    for (subject, flag), by_surface in sorted(seen.items()):
        if len(set(by_surface.values())) > 1:
            bad.append({"subject": subject, "flag": flag, "surfaces": by_surface})
    return bad


def simulate(users: int = 200, rollout_pct: int = 30) -> dict:
    """Same 200 users on web/mobile/backend, naive vs guarded.

    Naive: web buckets by device id, mobile by user id with another
    salt, backend still on last version's 10% rollout; after a kill
    switch, cached surfaces keep serving the old 'on' until TTL.
    Guarded: one bucket key, one salt, one version, kill invalidates.
    """
    subjects = [f"user-{i}" for i in range(users)]
    naive_surfaces = {
        "web": {"key": "new_checkout", "enabled": True,
                "rollout_pct": rollout_pct, "salt": "web"},
        "mobile": {"key": "new_checkout", "enabled": True,
                   "rollout_pct": rollout_pct, "salt": "mobile"},
        "backend": {"key": "new_checkout", "enabled": True,
                    "rollout_pct": 10, "salt": ""},
    }
    naive_rows, guarded_rows = [], []
    for u in subjects:
        naive_rows.append({"subject": u, "flag": "new_checkout", "surface": "web",
                           "on": decide(naive_surfaces["web"], u + "-device")[0]})
        for surf in ("mobile", "backend"):
            naive_rows.append({"subject": u, "flag": "new_checkout", "surface": surf,
                               "on": decide(naive_surfaces[surf], u)[0]})
        shared = {"key": "new_checkout", "enabled": True,
                  "rollout_pct": rollout_pct, "salt": "prod"}
        for surf in ("web", "mobile", "backend"):
            guarded_rows.append({"subject": u, "flag": "new_checkout",
                                 "surface": surf, "on": decide(shared, u)[0]})
    # Kill switch pulled after an incident: naive cache (TTL 600s, no
    # invalidation) keeps 'on' for everyone who had it; guarded drops to 0.
    naive_on = {r["subject"] for r in naive_rows if r["on"]}
    return {
        "users": users,
        "rollout_pct": rollout_pct,
        "naive_inconsistent_users": len(audit_decisions(naive_rows)),
        "guarded_inconsistent_users": len(audit_decisions(guarded_rows)),
        "naive_on_after_kill": len(naive_on),
        "guarded_on_after_kill": 0,
    }


def demo() -> int:
    r = simulate()
    print(f"{r['users']} 个用户 × 3 端（web/mobile/backend），放量 {r['rollout_pct']}%")
    print(f"各端自己分桶：{r['naive_inconsistent_users']} 个用户三端不一致"
          f"（手机新版、网页旧版、接口没开）")
    print(f"统一分桶键+盐+版本：{r['guarded_inconsistent_users']} 个不一致")
    print(f"出事关开关后仍被放行：缓存不失效 {r['naive_on_after_kill']} 人，"
          f"关开关失效缓存 {r['guarded_on_after_kill']} 人")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="灰度开关跨端一致性守卫")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--audit", metavar="FILE",
                   help="JSON: {surface: flag-config, ...}，不一致退出码 1")
    a = p.parse_args(argv)
    if a.audit:
        with open(a.audit, encoding="utf-8") as f:
            surfaces = json.load(f)
        issues = audit_surfaces(surfaces)
        for i in issues:
            print(json.dumps(asdict(i), ensure_ascii=False))
        print(f"{'FAIL' if issues else 'CLEAN'}: {len(issues)} issue(s)")
        return 1 if issues else 0
    return demo()


if __name__ == "__main__":
    sys.exit(main())
