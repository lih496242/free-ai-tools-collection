import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from rag_guard import (DEMO_BAD_DATE, DEMO_BAD_NUMBER, DEMO_FABRICATED,
                       DEMO_GOOD, DEMO_SOURCE, check_answer, extract_facts,
                       run_demo, split_sentences, tokens)


def flagged(source, claim):
    return check_answer(source, claim).flagged


class TestAcceptance(unittest.TestCase):
    """挑刺官验收：改数字/换日期/编造句各 5 条 + 正确改写 10 条。"""

    def test_good_paraphrases_pass(self):
        for claim in DEMO_GOOD:
            self.assertEqual(flagged(DEMO_SOURCE, claim), [], claim)

    def test_altered_numbers_caught(self):
        for claim in DEMO_BAD_NUMBER:
            self.assertTrue(flagged(DEMO_SOURCE, claim), claim)

    def test_altered_dates_caught(self):
        for claim in DEMO_BAD_DATE:
            self.assertTrue(flagged(DEMO_SOURCE, claim), claim)

    def test_fabricated_caught(self):
        for claim in DEMO_FABRICATED:
            self.assertTrue(flagged(DEMO_SOURCE, claim), claim)

    def test_demo_totals(self):
        caught, total, fp, good = run_demo()
        self.assertEqual((caught, total, fp, good), (15, 15, 0, 10))


class TestFacts(unittest.TestCase):
    def keys(self, text):
        return {f.key for f in extract_facts(text)}

    def test_wan_scale(self):
        self.assertIn("number:35000", self.keys("共 3.5 万次调用"))

    def test_thousands_separator(self):
        self.assertIn("number:20000", self.keys("额度 20,000 次"))

    def test_percent(self):
        self.assertIn("percent:99.9", self.keys("可用性 99.9%"))

    def test_fullwidth_digits(self):
        self.assertIn("number:299", self.keys("每月２９９元"))

    def test_date_formats_match(self):
        self.assertEqual(self.keys("2026-03-01 生效"),
                         self.keys("2026 年 3 月 1 日生效"))

    def test_chinese_number(self):
        self.assertIn("number:350", self.keys("三百五十元"))
        self.assertIn("number:20000", self.keys("两万次"))

    def test_small_chinese_number_ignored(self):
        # 「三天」这类口语量词不抽，避免误报
        self.assertEqual(self.keys("等三天再说"), set())


class TestChecks(unittest.TestCase):
    SRC = "基础版每月 299 元，试用期 14 天。数据备份保留 30 天。"

    def test_supported_claim_has_evidence(self):
        r = check_answer(self.SRC, "基础版一个月 299 元。")
        self.assertTrue(r.ok)
        self.assertIn("299", r.verdicts[0].evidence)

    def test_number_from_elsewhere_is_flagged(self):
        # 30 在原文出现过，但那是备份天数，不是试用期——张冠李戴
        r = check_answer(self.SRC, "试用期长达 30 天。")
        self.assertFalse(r.ok)
        self.assertIn("张冠李戴", r.flagged[0].reasons[0])

    def test_quoted_name_must_exist(self):
        r = check_answer(self.SRC, "我们推出了《星桥智答》功能，基础版每月 299 元。")
        self.assertFalse(r.ok)

    def test_quoted_name_present_passes(self):
        src = "《星桥智答》是基础版每月 299 元的附加功能。"
        r = check_answer(src, "《星桥智答》包含在基础版里，每月 299 元。")
        self.assertTrue(r.ok)

    def test_negation_flip_flagged(self):
        src = "企业版支持私有化部署，基础版每月 299 元。"
        r = check_answer(src, "企业版不支持私有化部署。")
        self.assertFalse(r.ok)

    def test_percent_number_interchangeable(self):
        src = "系统可用性承诺为 99.9%，低于承诺按比例返还。"
        r = check_answer(src, "可用性承诺是 99.9，低于承诺会返还服务费。")
        self.assertTrue(r.ok)

    def test_empty_answer_ok(self):
        self.assertTrue(check_answer(self.SRC, "").ok)

    def test_split_and_tokens(self):
        self.assertEqual(len(split_sentences("第一句。第二句！第三句？")), 3)
        self.assertIn("知识", tokens("知识库客服"))


if __name__ == "__main__":
    unittest.main()
