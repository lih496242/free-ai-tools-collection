#!/usr/bin/env python3
"""deploy-version-guard — 刚发布完，一半用户报错。

滚动发布时线上永远混跑：浏览器缓存里的老前端、新前端、还没下线的老
后端实例、新后端实例。只测「新前端+新后端」一格，另外三格全是盲区。

守卫做 2x2 兼容矩阵：老/新前端 x 老/新后端，四格全过才许发布；
不过的格子定位到具体字段（请求少了必填、响应字段被删/改名、类型变了、
枚举值被删）。expand-contract 兼容层（旧字段别名+新必填给默认值）能把
红格子变绿。audit 模式读契约 JSON，退出码 1 可挂 CI 发布门禁。

契约格式（examples/contracts.json）：
  frontends: {name: {sends: {field: type}, needs: {field: type},
                      expects_enum: {field: [values...]}}}
  backends:  {name: {accepts: {field: type}, required: [field...],
                      returns: {field: type}, enums: {field: [values...]}}}
"""
import argparse
import json
import sys


def check_pair(frontend, backend):
    """One cell of the matrix. Returns list of incompatibilities."""
    problems = []
    sends = frontend.get("sends", {})
    accepts = backend.get("accepts", {})
    for field in backend.get("required", []):
        if field not in sends:
            problems.append(f"request missing required field '{field}'")
    for field, ftype in sends.items():
        if field in accepts and accepts[field] != ftype:
            problems.append(
                f"request field '{field}' type {ftype} != backend {accepts[field]}")
    returns = backend.get("returns", {})
    for field, ftype in frontend.get("needs", {}).items():
        if field not in returns:
            problems.append(f"response missing field '{field}' frontend reads")
        elif returns[field] != ftype:
            problems.append(
                f"response field '{field}' type {returns[field]} != frontend {ftype}")
    for field, values in frontend.get("expects_enum", {}).items():
        have = backend.get("enums", {}).get(field)
        if have is not None:
            for v in values:
                if v not in have:
                    problems.append(f"enum '{field}' value '{v}' removed by backend")
    return problems


def matrix(frontends, backends):
    """{(fe, be): [problems]} for every combination that can meet in prod."""
    return {(fe, be): check_pair(f, b)
            for fe, f in frontends.items() for be, b in backends.items()}


def simulate(frontends, backends, traffic):
    """traffic: {(fe, be): requests}. Returns (failed, total, per-cell)."""
    m = matrix(frontends, backends)
    failed = 0
    total = 0
    per_cell = {}
    for cell, n in traffic.items():
        total += n
        bad = n if m[cell] else 0
        failed += bad
        per_cell[cell] = {"requests": n, "failed": bad, "problems": m[cell]}
    return failed, total, per_cell


# ---- demo scenario -------------------------------------------------------
# Checkout API v2: backend renames total_cents -> amount_cents and adds a
# required currency field. Old frontend is still in browser caches.
FE_OLD = {"sends": {"sku": "string", "qty": "int"},
          "needs": {"order_id": "string", "total_cents": "int"},
          "expects_enum": {"status": ["paid", "pending", "refunded"]}}
FE_NEW = {"sends": {"sku": "string", "qty": "int", "currency": "string"},
          "needs": {"order_id": "string", "amount_cents": "int"},
          "expects_enum": {"status": ["paid", "pending", "refunded"]}}
BE_OLD = {"accepts": {"sku": "string", "qty": "int"},
          "required": ["sku", "qty"],
          "returns": {"order_id": "string", "total_cents": "int"},
          "enums": {"status": ["paid", "pending", "refunded"]}}
# naive v2: rename + new required, no compatibility layer
BE_NEW_NAIVE = {"accepts": {"sku": "string", "qty": "int", "currency": "string"},
                "required": ["sku", "qty", "currency"],
                "returns": {"order_id": "string", "amount_cents": "int"},
                "enums": {"status": ["paid", "pending", "refunded"]}}
# guarded v2 (expand-contract): keep old field as alias, default currency,
# accept and return both names until old frontend traffic is gone.
BE_NEW_GUARDED = {"accepts": {"sku": "string", "qty": "int", "currency": "string"},
                  "required": ["sku", "qty"],
                  "returns": {"order_id": "string", "total_cents": "int",
                              "amount_cents": "int"},
                  "enums": {"status": ["paid", "pending", "refunded"]}}
# guarded new frontend also tolerates old backend during rollback window:
# it reads amount_cents OR total_cents -> modelled as needing only order_id
# plus a fallback, so its hard needs drop amount_cents.
FE_NEW_TOLERANT = {"sends": {"sku": "string", "qty": "int", "currency": "string"},
                   "needs": {"order_id": "string"},
                   "expects_enum": {"status": ["paid", "pending", "refunded"]}}


def demo():
    # 1000 requests during rolling deploy: 30% cached old frontend,
    # backend instances half old / half new.
    traffic = {("fe_old", "be_old"): 150, ("fe_old", "be_new"): 150,
               ("fe_new", "be_old"): 350, ("fe_new", "be_new"): 350}
    naive_fe = {"fe_old": FE_OLD, "fe_new": FE_NEW}
    naive_be = {"be_old": BE_OLD, "be_new": BE_NEW_NAIVE}
    guard_fe = {"fe_old": FE_OLD, "fe_new": FE_NEW_TOLERANT}
    guard_be = {"be_old": BE_OLD, "be_new": BE_NEW_GUARDED}
    nf, nt, ncells = simulate(naive_fe, naive_be, traffic)
    gf, gt, gcells = simulate(guard_fe, guard_be, traffic)
    return {"naive": {"failed": nf, "total": nt,
                      "cells": {f"{k[0]}x{k[1]}": v for k, v in ncells.items()}},
            "guarded": {"failed": gf, "total": gt,
                        "cells": {f"{k[0]}x{k[1]}": v for k, v in gcells.items()}}}


def audit(spec):
    m = matrix(spec["frontends"], spec["backends"])
    bad = {f"{fe}x{be}": p for (fe, be), p in m.items() if p}
    return bad


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--audit", metavar="CONTRACTS_JSON")
    args = ap.parse_args(argv)
    if args.audit:
        with open(args.audit, encoding="utf-8") as fh:
            spec = json.load(fh)
        bad = audit(spec)
        if bad:
            print("INCOMPATIBLE cells (deploy blocked):")
            for cell, problems in sorted(bad.items()):
                for p in problems:
                    print(f"  {cell}: {p}")
            return 1
        print("all frontend x backend cells compatible")
        return 0
    r = demo()
    print(json.dumps(r, ensure_ascii=False, indent=2))
    print(f"naive deploy:   {r['naive']['failed']}/{r['naive']['total']} requests fail")
    print(f"guarded deploy: {r['guarded']['failed']}/{r['guarded']['total']} requests fail")
    return 0


if __name__ == "__main__":
    sys.exit(main())
