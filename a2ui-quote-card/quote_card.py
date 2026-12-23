#!/usr/bin/env python3
"""A2UI-style declarative quote card: pricing engine + surface builder + validator.

The agent emits declarative JSON only (A2UI 1.0 style: protocolVersion,
component catalog whitelist, data model, callAgentFunction action). The
client renders it with its own components. No executable code crosses the
wire; validate_surface() enforces that before anything is rendered.

This is a local renderer/validator demo, not Google's official A2UI SDK.
Stdlib only, deterministic.
"""
import argparse
import json
import sys

PROTOCOL_VERSION = "1.0"
COMPONENT_WHITELIST = {"Card", "Text", "Select", "Slider", "Checkbox",
                       "Button", "Divider", "Badge"}
ACTION_WHITELIST = {"recalculateQuote", "openBot"}
FORBIDDEN_KEYS = {"script", "onclick", "onload", "onerror", "eval",
                  "function", "html", "innerhtml", "href_js"}
FORBIDDEN_SUBSTRINGS = ("javascript:", "<script", "eval(", "=>", "function(")

SERVICES = {
    "vip":     {"name": "VIP 咨询（30 天）", "base": 100, "currency": "Stars",
                "fixed": True},
    "bot":     {"name": "Telegram 业务机器人代搭建", "base": 99,
                "currency": "USDT"},
    "channel": {"name": "频道运营托管", "base": 299, "currency": "USDT",
                "monthly": True},
    "miniapp": {"name": "Mini App 商城搭建", "base": 499, "currency": "USDT"},
    "full":    {"name": "全套交付（机器人+商城+托管）", "base": 899,
                "currency": "USDT"},
}
EXTRAS = {
    "payments":    {"name": "收款接入（Stars/USDT 确认）", "price": 80},
    "membership":  {"name": "会员到期自动管理", "price": 60},
    "multilingual": {"name": "多语言接待", "price": 40},
    "admin":       {"name": "运营后台面板", "price": 50},
}
MAINTENANCE = {0: 0, 1: 29, 3: 79, 6: 149}   # months -> USDT (non-monthly svc)
MONTH_DISCOUNT = {1: 0.0, 3: 0.10, 6: 0.15}  # channel monthly discount


def quote(service, months=1, extras=(), complexity=1, budget_usdt=None):
    """Return an estimate dict. Estimate only, never a final price."""
    if service not in SERVICES:
        raise ValueError(f"unknown service: {service}")
    svc = SERVICES[service]
    extras = list(dict.fromkeys(extras))
    for e in extras:
        if e not in EXTRAS:
            raise ValueError(f"unknown extra: {e}")
    if not 1 <= complexity <= 5:
        raise ValueError("complexity must be 1..5")

    lines = []
    if svc.get("fixed"):
        if extras:
            raise ValueError("VIP is a fixed 100 Stars / 30 days offer")
        total = svc["base"]
        lines.append({"item": svc["name"], "amount": total})
        months = 1
    elif svc.get("monthly"):
        if months not in MONTH_DISCOUNT:
            raise ValueError("channel months must be 1, 3 or 6")
        gross = svc["base"] * months
        discount = round(gross * MONTH_DISCOUNT[months])
        total = gross - discount
        lines.append({"item": f"{svc['name']} x {months} 个月",
                      "amount": gross})
        if discount:
            lines.append({"item": f"多月优惠 -{int(MONTH_DISCOUNT[months]*100)}%",
                          "amount": -discount})
        for e in extras:
            total += EXTRAS[e]["price"]
            lines.append({"item": EXTRAS[e]["name"],
                          "amount": EXTRAS[e]["price"]})
    else:
        if months not in MAINTENANCE:
            raise ValueError("maintenance months must be 0, 1, 3 or 6")
        total = svc["base"]
        lines.append({"item": svc["name"] + "（起价）", "amount": total})
        if complexity > 1:
            add = (complexity - 1) * 30
            total += add
            lines.append({"item": f"复杂度 {complexity} 级加项", "amount": add})
        for e in extras:
            total += EXTRAS[e]["price"]
            lines.append({"item": EXTRAS[e]["name"],
                          "amount": EXTRAS[e]["price"]})
        if MAINTENANCE[months]:
            total += MAINTENANCE[months]
            lines.append({"item": f"维护 {months} 个月",
                          "amount": MAINTENANCE[months]})

    result = {
        "service": service,
        "service_name": svc["name"],
        "currency": svc["currency"],
        "months": months,
        "extras": extras,
        "complexity": complexity,
        "lines": lines,
        "estimate": total,
        "is_final_price": False,
        "note": "估算价，最终以客服机器人确认的需求和报价为准",
    }
    if budget_usdt is not None and svc["currency"] == "USDT":
        result["budget_usdt"] = budget_usdt
        result["within_budget"] = total <= budget_usdt
    return result


def build_surface(q):
    """Build an A2UI 1.0-style declarative surface for a quote result."""
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "surfaceId": "quote-card",
        "catalog": {"components": sorted(COMPONENT_WHITELIST)},
        "dataModel": {
            "service": q["service"],
            "months": q["months"],
            "extras": q["extras"],
            "complexity": q["complexity"],
            "estimate": q["estimate"],
            "currency": q["currency"],
            "isFinalPrice": False,
        },
        "components": [
            {"id": "root", "type": "Card", "props": {"title": "服务报价卡"}},
            {"id": "svc", "type": "Select",
             "props": {"label": "服务类型", "value": q["service"],
                       "options": list(SERVICES)}},
            {"id": "budget", "type": "Slider",
             "props": {"label": "预算 (USDT)", "min": 50, "max": 2000,
                       "step": 10}},
            {"id": "months", "type": "Select",
             "props": {"label": "周期/维护（月）", "value": q["months"],
                       "options": [0, 1, 3, 6]}},
            {"id": "extras", "type": "Checkbox",
             "props": {"label": "附加功能", "value": q["extras"],
                       "options": list(EXTRAS)}},
            {"id": "sep", "type": "Divider", "props": {}},
            {"id": "total", "type": "Text",
             "props": {"text": f"估算 {q['estimate']} {q['currency']}"
                               "（非最终成交价）"}},
            {"id": "safe", "type": "Badge",
             "props": {"text": "声明式 JSON · 无可执行代码 · 白名单通过"}},
            {"id": "cta", "type": "Button",
             "props": {"label": "到客服机器人确认",
                       "action": {"type": "callAgentFunction",
                                  "name": "openBot",
                                  "args": {"url": "https://t.me/"
                                                  "xiaoxiao_service_bot"}}}},
        ],
        "actions": [
            {"type": "callAgentFunction", "name": "recalculateQuote",
             "args": {"service": q["service"], "months": q["months"],
                      "extras": q["extras"],
                      "complexity": q["complexity"]}},
        ],
    }


def _scan_forbidden(node, path, problems):
    if isinstance(node, dict):
        for k, v in node.items():
            if str(k).lower() in FORBIDDEN_KEYS:
                problems.append(f"{path}.{k}: forbidden key")
            _scan_forbidden(v, f"{path}.{k}", problems)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _scan_forbidden(v, f"{path}[{i}]", problems)
    elif isinstance(node, str):
        low = node.lower()
        for bad in FORBIDDEN_SUBSTRINGS:
            if bad in low:
                problems.append(f"{path}: forbidden substring {bad!r}")


def validate_surface(surface):
    """Return list of problems; empty means safe to render."""
    problems = []
    if not isinstance(surface, dict):
        return ["surface must be an object"]
    if surface.get("protocolVersion") != PROTOCOL_VERSION:
        problems.append("protocolVersion must be '1.0'")
    catalog = (surface.get("catalog") or {}).get("components") or []
    for c in catalog:
        if c not in COMPONENT_WHITELIST:
            problems.append(f"catalog component not whitelisted: {c}")
    components = surface.get("components")
    if not isinstance(components, list) or not components:
        problems.append("components must be a non-empty list")
        components = []
    ids = set()
    for comp in components:
        if not isinstance(comp, dict):
            problems.append("component must be an object")
            continue
        if comp.get("type") not in COMPONENT_WHITELIST:
            problems.append(f"component type not whitelisted: "
                            f"{comp.get('type')}")
        if comp.get("type") not in catalog:
            problems.append(f"component type not in catalog: "
                            f"{comp.get('type')}")
        cid = comp.get("id")
        if not cid or cid in ids:
            problems.append(f"duplicate or missing component id: {cid}")
        ids.add(cid)
        action = (comp.get("props") or {}).get("action")
        if action is not None:
            if action.get("type") != "callAgentFunction":
                problems.append("action type must be callAgentFunction")
            if action.get("name") not in ACTION_WHITELIST:
                problems.append(f"action not whitelisted: "
                                f"{action.get('name')}")
    for action in surface.get("actions") or []:
        if action.get("type") != "callAgentFunction":
            problems.append("action type must be callAgentFunction")
        if action.get("name") not in ACTION_WHITELIST:
            problems.append(f"action not whitelisted: {action.get('name')}")
    dm = surface.get("dataModel") or {}
    if dm.get("isFinalPrice") is not False:
        problems.append("dataModel.isFinalPrice must be false (estimate only)")
    _scan_forbidden(surface, "$", problems)
    return problems


def demo():
    cases = [
        ("VIP 咨询", quote("vip")),
        ("机器人+收款+多语言, 维护3月",
         quote("bot", months=3, extras=["payments", "multilingual"],
               budget_usdt=300)),
        ("频道托管 6 个月", quote("channel", months=6)),
        ("Mini App+会员+后台, 复杂度3",
         quote("miniapp", months=1, extras=["membership", "admin"],
               complexity=3)),
        ("全套", quote("full", months=6, extras=["payments"])),
    ]
    for label, q in cases:
        print(f"{label}: 估算 {q['estimate']} {q['currency']}"
              f"（非最终价） lines={len(q['lines'])}")
    surface = build_surface(cases[1][1])
    problems = validate_surface(surface)
    print(f"surface validate: {'OK, whitelist passed, no executable code' if not problems else problems}")
    print(json.dumps(surface, ensure_ascii=False, indent=1)[:800] + " ...")


def acceptance():
    bad = []
    def check(name, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{name}: {exc}")
    check("vip fixed", lambda: (_ for _ in ()).throw(AssertionError())
          if quote("vip")["estimate"] != 100 else None)
    check("bot math", lambda: (_ for _ in ()).throw(AssertionError())
          if quote("bot", months=3,
                   extras=["payments", "multilingual"])["estimate"]
          != 99 + 80 + 40 + 79 else None)
    check("channel discount", lambda: (_ for _ in ()).throw(AssertionError())
          if quote("channel", months=6)["estimate"]
          != 299 * 6 - round(299 * 6 * 0.15) else None)
    check("surface valid", lambda: (_ for _ in ()).throw(AssertionError())
          if validate_surface(build_surface(quote("bot"))) else None)
    evil = build_surface(quote("bot"))
    evil["components"].append({"id": "x", "type": "Script",
                               "props": {"onclick": "eval(1)"}})
    check("evil rejected", lambda: (_ for _ in ()).throw(AssertionError())
          if not validate_surface(evil) else None)
    if bad:
        print("FAIL", bad)
        return 1
    print("acceptance OK: pricing math, surface build, whitelist rejection")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--acceptance", action="store_true")
    ap.add_argument("--validate", metavar="FILE")
    args = ap.parse_args()
    if args.validate:
        with open(args.validate, encoding="utf-8") as fh:
            problems = validate_surface(json.load(fh))
        print("OK" if not problems else "\n".join(problems))
        sys.exit(0 if not problems else 1)
    if args.acceptance:
        sys.exit(acceptance())
    demo()
