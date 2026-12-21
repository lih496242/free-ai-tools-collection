#!/usr/bin/env python3
"""rag-citation-guard — RAG 回答引用验真。

AI 答得头头是道，原文里根本没这句。知识库客服上线前最怕的不是答不上来，
是答得像真的、数字和日期却对不上原文。这个工具把回答拆成一句句声明，
逐句回原文找落点并对账：

1. 数字/日期/百分比对账：回答里出现的每个数字（含 3.5万、12%、2026-12-22
   这类写法归一化后）必须在原文里出现过，对不上直接标红——改数字、换日期
   是幻觉最常见的样子，也是最容易被机器抓住的样子。
2. 落点定位：用中文双字组 + 英文词的覆盖率，在原文句子里找最像的那句
   作为出处；覆盖率太低 = 查无此句（编造）。
3. 引号内专名对账：《》“” 里引用的名称必须在原文出现。
4. 否定翻转：回答说「不支持/没有/禁止」，出处句却没有否定词（或反过来），
   标为疑似翻转。

纯 Python 标准库、零依赖、纯本地分析，不联网、不调用任何模型。
判定是「拦截」不是「证明正确」：覆盖率过线只说明有出处，不保证语义没被
偷换——边界写在 README 里。

用法：
    python3 rag_guard.py check --source 原文.txt --answer 回答.txt
    python3 rag_guard.py demo          # 内置验收样本：埋错检出/误拦实测
退出码：有标红句 = 1，全部有出处 = 0（可直接挂 CI / 上线流水线）。
"""
import argparse
import json
import re
import sys
from dataclasses import dataclass, field

# ---------------------------------------------------------------- 归一化

_FULLWIDTH = str.maketrans("０１２３４５６７８９．，％：", "0123456789.,%:")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def normalize_text(text):
    return text.translate(_FULLWIDTH)


def _cn_number(s):
    """中文数字转数值：三百五十 / 一万二 / 十五。解析不了返回 None。"""
    if not s:
        return None
    total, section, digit = 0.0, 0.0, None
    units = {"十": 10, "百": 100, "千": 1000}
    big = {"万": 10000, "亿": 100000000}
    seen = False
    for ch in s:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
            seen = True
        elif ch in units:
            section += (digit if digit is not None else 1) * units[ch]
            digit = None
            seen = True
        elif ch in big:
            section = (section + (digit or 0)) * big[ch]
            total += section
            section, digit = 0.0, None
            seen = True
        else:
            return None
    if not seen:
        return None
    return total + section + (digit or 0)


# 数字：阿拉伯（含小数/千分位/万亿后缀/百分比）与中文数字（带量级才算，
# 避免把口语量词误判成事实数字；中文数字单独出现误报太多，
# 只认带十百千万亿的写法）。
_NUM_RE = re.compile(
    r"(?P<date>\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?|\d{4}\s*年\s*\d{1,2}\s*月|\d{1,2}\s*月\s*\d{1,2}\s*日)"
    r"|(?P<arabic>\d[\d,]*(?:\.\d+)?)\s*(?P<scale>万亿|亿|万)?\s*(?P<pct>%|％)?"
    r"|(?P<cn>[零一二两三四五六七八九][零一二两三四五六七八九十百千万亿]*[十百千万亿]"
    r"[零一二两三四五六七八九十百千万亿]*)"
)
_SCALE = {"万": 1e4, "亿": 1e8, "万亿": 1e12}


@dataclass
class Fact:
    raw: str
    value: float | None      # 归一化数值；日期为 None
    kind: str                # number / percent / date
    key: str                 # 对账键


def extract_facts(text):
    """抽出文本里的数字/百分比/日期事实，归一化成对账键。"""
    text = normalize_text(text)
    facts = []
    for m in _NUM_RE.finditer(text):
        if m.group("date"):
            d = re.sub(r"[-/年月日]", "-", m.group("date")).strip("-")
            parts = [int(p) for p in d.split("-") if p]
            key = "date:" + "-".join(str(p) for p in parts)
            facts.append(Fact(m.group("date"), None, "date", key))
        elif m.group("arabic"):
            v = float(m.group("arabic").replace(",", ""))
            if m.group("scale"):
                v *= _SCALE[m.group("scale")]
            kind = "percent" if m.group("pct") else "number"
            facts.append(Fact(m.group(0).strip(), v, kind, f"{kind}:{v:g}"))
        elif m.group("cn"):
            v = _cn_number(m.group("cn"))
            if v is not None and v >= 10:
                facts.append(Fact(m.group("cn"), v, "number", f"number:{v:g}"))
    return facts


# ---------------------------------------------------------------- 拆句与覆盖率

_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{1,}|\d+(?:\.\d+)?%?")
_STOP_BIGRAMS = {"的是", "了的", "是在", "我们", "你们", "他们", "这个", "那个",
                 "可以", "进行", "通过", "以及", "或者", "如果", "因为", "所以",
                 "但是", "已经", "还有", "就是", "一个", "一种", "一些", "什么"}


def split_sentences(text):
    parts = [p.strip(" \t\r\n-•·") for p in _SENT_SPLIT.split(normalize_text(text))]
    return [p for p in parts if len(p) >= 4]


def tokens(text):
    """中文双字组 + 英文/数字词，作为覆盖率计算的词袋。"""
    text = normalize_text(text).lower()
    toks = set()
    for run in re.findall(r"[一-鿿]+", text):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _STOP_BIGRAMS:
                toks.add(bg)
    # 纯数字不进覆盖率词袋：数字走对账通道，
    # 否则「30 天」会因为数字相同把备份句误认成试用期的出处
    for w in _WORD.findall(text):
        if not w[0].isdigit():
            toks.add(w)
    return toks


def coverage(claim_toks, source_toks):
    if not claim_toks:
        return 0.0
    return len(claim_toks & source_toks) / len(claim_toks)


# ---------------------------------------------------------------- 判定

NEGATIONS = ("不支持", "没有", "禁止", "不能", "不可", "无法", "不会",
             "不提供", "不允许")
_QUOTED = re.compile(r"[《“「]([^》”」]{2,30})[》”」]")


@dataclass
class ClaimVerdict:
    claim: str
    status: str              # supported / flagged
    reasons: list = field(default_factory=list)
    evidence: str | None = None     # 原文出处句
    coverage: float = 0.0


@dataclass
class Report:
    verdicts: list

    @property
    def flagged(self):
        return [v for v in self.verdicts if v.status == "flagged"]

    @property
    def ok(self):
        return not self.flagged

    def summary(self):
        return (f"共 {len(self.verdicts)} 句声明，"
                f"有出处 {len(self.verdicts) - len(self.flagged)} 句，"
                f"标红 {len(self.flagged)} 句")


def _has_negation(text):
    return any(n in text for n in NEGATIONS)


def check_answer(source, answer, *, min_coverage=0.30):
    """逐句核对 answer 是否能在 source 里找到出处。返回 Report。"""
    source_sents = split_sentences(source)
    source_tok_sets = [tokens(s) for s in source_sents]
    source_fact_keys = {f.key for f in extract_facts(source)}
    # 百分比与普通数字互认：原文写 12%，回答写 12 也算对上，反之亦然
    alt_keys = set()
    for k in source_fact_keys:
        if k.startswith("percent:"):
            alt_keys.add("number:" + k.split(":", 1)[1])
        elif k.startswith("number:"):
            alt_keys.add("percent:" + k.split(":", 1)[1])
    source_fact_keys |= alt_keys
    source_norm = normalize_text(source)

    # 每句原文的事实键（数字必须出现在出处上下文里，
    # 只在原文别处出现 = 张冠李戴，照样标红）
    sent_fact_keys = []
    for sent in source_sents:
        keys = {f.key for f in extract_facts(sent)}
        keys |= {("number:" if k.startswith("percent:") else "percent:")
                 + k.split(":", 1)[1] for k in list(keys)
                 if k.startswith(("percent:", "number:"))}
        sent_fact_keys.append(keys)

    verdicts = []
    for claim in split_sentences(answer):
        reasons = []

        # 先定位落点：按覆盖率给原文句排序，取前 4 句作出处上下文
        ctoks = tokens(claim)
        ranked = sorted(range(len(source_sents)),
                        key=lambda i: coverage(ctoks, source_tok_sets[i]),
                        reverse=True)
        best_i = ranked[0] if ranked else -1
        best_cov = coverage(ctoks, source_tok_sets[best_i]) if best_i >= 0 else 0.0
        context_keys = set()
        for i in ranked[:4]:
            if coverage(ctoks, source_tok_sets[i]) >= 0.20 or i == best_i:
                context_keys |= sent_fact_keys[i]

        # 1) 数字/日期对账（对出处上下文，不是对全文）
        for fact in extract_facts(claim):
            if fact.key not in context_keys:
                label = {"date": "日期", "percent": "百分比",
                         "number": "数字"}[fact.kind]
                if fact.key in source_fact_keys:
                    reasons.append(
                        f"{label}张冠李戴：{fact.raw} 在原文别处出现，"
                        f"出处句里没有")
                else:
                    reasons.append(f"{label}对不上原文：{fact.raw}")

        # 2) 引号专名对账
        for name in _QUOTED.findall(claim):
            if normalize_text(name) not in source_norm:
                reasons.append(f"引用的名称原文里没有：《{name}》")

        # 3) 落点定位（best_i/best_cov 已在对账前算好）
        evidence = source_sents[best_i] if best_i >= 0 else None
        if best_cov < min_coverage:
            reasons.append(f"查无此句：与原文最像的一句覆盖率只有 {best_cov:.0%}")

        # 4) 否定翻转（只在落点够像时判，避免误报）
        if evidence and best_cov >= 0.45:
            if _has_negation(claim) != _has_negation(evidence):
                reasons.append("疑似否定翻转：回答与出处句的否定说法不一致")

        verdicts.append(ClaimVerdict(
            claim=claim,
            status="flagged" if reasons else "supported",
            reasons=reasons,
            evidence=evidence,
            coverage=round(best_cov, 3),
        ))
    return Report(verdicts)


def format_report(report):
    lines = [report.summary()]
    for v in report.verdicts:
        mark = "🔴" if v.status == "flagged" else "🟢"
        lines.append(f"{mark} {v.claim}（覆盖率 {v.coverage:.0%}）")
        for r in v.reasons:
            lines.append(f"    ↳ {r}")
        if v.evidence:
            lines.append(f"    出处：{v.evidence}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 内置验收样本
# 验收标准：埋改数字/换日期/编造句各 5 条 + 10 条正确改写，
# 检出和误拦分开报，定位不到原文不许过。

DEMO_SOURCE = """星桥云客服产品说明（2026 版）。
星桥云客服支持微信、抖音和网页三个渠道接入，单账号最多绑定 5 个渠道。
基础版每月 299 元，包含 2000 次对话额度，超出后按每次 0.15 元计费。
企业版每月 1299 元，包含 20000 次对话额度，并提供专属客户经理。
知识库支持上传 PDF、Word 和 Excel 文件，单个文件上限 50 MB。
机器人回复延迟中位数为 1.8 秒，复杂问题转人工的平均等待时间是 45 秒。
试用期为 14 天，试用期间功能与基础版一致，不需要绑定银行卡。
数据存储在国内机房，备份保留 30 天，用户可以随时导出全部对话记录。
2026 年 3 月 1 日起，基础版对话额度从 1500 次提升到 2000 次。
退款政策：付费后 7 天内未使用超过 100 次对话的，可以全额退款。
客服工作台支持 20 名坐席同时在线，历史会话保留 180 天。
系统可用性承诺为 99.9%，低于承诺的月份按比例返还服务费。"""

# 10 条正确改写（数字日期都对得上原文，只是换了说法）
DEMO_GOOD = [
    "星桥云客服能在微信、抖音、网页三个渠道接入，一个账号最多绑 5 个渠道。",
    "基础版一个月 299 元，含 2000 次对话额度，超了每次收 0.15 元。",
    "企业版每月 1299 元，有 20000 次对话额度，还配专属客户经理。",
    "知识库可以传 PDF、Word、Excel，单个文件最大 50 MB。",
    "机器人回复延迟中位数 1.8 秒，转人工平均等 45 秒。",
    "可以免费试用 14 天，功能和基础版一样，不用绑银行卡。",
    "数据存在国内机房，备份留 30 天，对话记录能随时全部导出。",
    "从 2026 年 3 月 1 日开始，基础版额度从 1500 次涨到 2000 次。",
    "付费 7 天内、对话没用超过 100 次的，可以全额退款。",
    "工作台支持 20 名坐席同时在线，历史会话保留 180 天，可用性承诺 99.9%。",
]

# 5 条改数字
DEMO_BAD_NUMBER = [
    "基础版每月只要 199 元，包含 2000 次对话额度。",
    "企业版每月 1299 元，包含 50000 次对话额度。",
    "知识库单个文件上限是 200 MB，PDF 和 Word 都能传。",
    "机器人回复延迟中位数只有 0.3 秒，转人工平均等 45 秒。",
    "试用期长达 30 天，试用期间功能与基础版一致。",
]

# 5 条换日期/期限
DEMO_BAD_DATE = [
    "2026 年 6 月 1 日起，基础版对话额度提升到 2000 次。",
    "数据备份保留 90 天，用户可以随时导出全部对话记录。",
    "历史会话保留 365 天，客服工作台支持 20 名坐席同时在线。",
    "付费后 30 天内未使用超过 100 次对话的，可以全额退款。",
    "2025 年 3 月 1 日起，基础版对话额度从 1500 次提升到 2000 次。",
]

# 5 条编造句（原文根本没提）
DEMO_FABRICATED = [
    "星桥云客服已经通过了 ISO 27001 和等保三级认证，银行客户都在用。",
    "我们提供免费的私有化部署，工程师会上门帮您装好服务器。",
    "机器人支持粤语、闽南语和四川话语音对话，识别率行业第一。",
    "购买企业版赠送一台专用平板，坐席培训全部免费。",
    "系统可以自动生成销售话术，帮您把转化率提升一倍以上。",
]


def run_demo():
    groups = [("正确改写（应放行）", DEMO_GOOD, False),
              ("改数字（应拦截）", DEMO_BAD_NUMBER, True),
              ("换日期/期限（应拦截）", DEMO_BAD_DATE, True),
              ("编造句（应拦截）", DEMO_FABRICATED, True)]
    print("内置验收样本：原文 12 句产品说明，回答里埋错 15 条 + 正确改写 10 条\n")
    total_bad = caught = good = false_pos = 0
    for name, claims, should_flag in groups:
        report = check_answer(DEMO_SOURCE, "。".join(claims) + "。")
        flagged = len(report.flagged)
        print(f"【{name}】{len(claims)} 条，标红 {flagged} 条")
        for v in report.verdicts:
            if v.status == "flagged":
                print(f"  🔴 {v.claim} ↳ {'; '.join(v.reasons)}")
        if should_flag:
            total_bad += len(claims)
            caught += flagged
        else:
            good += len(claims)
            false_pos += flagged
        print()
    print(f"验收结果：埋错 {total_bad} 条检出 {caught} 条，"
          f"正确改写 {good} 条误拦 {false_pos} 条")
    return caught, total_bad, false_pos, good


def main(argv=None):
    ap = argparse.ArgumentParser(description="RAG 回答引用验真：逐句回原文对账")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="跑内置验收样本（埋错检出/误拦实测）")
    ck = sub.add_parser("check", help="核对一份回答")
    ck.add_argument("--source", required=True, help="原文文件（知识库文档）")
    ck.add_argument("--answer", required=True, help="AI 回答文件")
    ck.add_argument("--json", action="store_true", help="输出 JSON")
    ck.add_argument("--min-coverage", type=float, default=0.30,
                    help="落点覆盖率下限，低于判查无此句（默认 0.30）")
    args = ap.parse_args(argv)

    if args.cmd == "demo":
        caught, total, fp, good = run_demo()
        return 0 if caught == total and fp == 0 else 1

    with open(args.source, encoding="utf-8") as f:
        source = f.read()
    with open(args.answer, encoding="utf-8") as f:
        answer = f.read()
    report = check_answer(source, answer, min_coverage=args.min_coverage)
    if args.json:
        print(json.dumps({
            "ok": report.ok,
            "summary": report.summary(),
            "claims": [{"claim": v.claim, "status": v.status,
                        "reasons": v.reasons, "evidence": v.evidence,
                        "coverage": v.coverage} for v in report.verdicts],
        }, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
