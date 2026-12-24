import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import version_guard as vg


def fe(sends=None, needs=None, enums=None):
    return {"sends": sends or {}, "needs": needs or {},
            "expects_enum": enums or {}}


def be(accepts=None, required=None, returns=None, enums=None):
    return {"accepts": accepts or {}, "required": required or [],
            "returns": returns or {}, "enums": enums or {}}


BASE_FE = fe({"sku": "string"}, {"order_id": "string", "total": "int"},
             {"status": ["paid", "pending"]})
BASE_BE = be({"sku": "string"}, ["sku"],
             {"order_id": "string", "total": "int"},
             {"status": ["paid", "pending", "refunded"]})


class TestBadScenarios(unittest.TestCase):
    """12 breaking deploys: every one must be caught, located to a field."""

    def variants(self):
        cases = []
        b = copy.deepcopy(BASE_BE); del b["returns"]["total"]
        cases.append(("response field removed", BASE_FE, b, "total"))
        b = copy.deepcopy(BASE_BE); b["returns"]["amount"] = b["returns"].pop("total")
        cases.append(("response field renamed", BASE_FE, b, "total"))
        b = copy.deepcopy(BASE_BE); b["returns"]["total"] = "string"
        cases.append(("response type changed", BASE_FE, b, "total"))
        b = copy.deepcopy(BASE_BE); b["required"].append("currency")
        b["accepts"]["currency"] = "string"
        cases.append(("new required request field", BASE_FE, b, "currency"))
        b = copy.deepcopy(BASE_BE); b["accepts"]["sku"] = "int"
        cases.append(("request type changed", BASE_FE, b, "sku"))
        b = copy.deepcopy(BASE_BE); b["enums"]["status"] = ["paid"]
        cases.append(("enum value removed", BASE_FE, b, "pending"))
        f = fe({"sku": "string", "coupon": "string"}, {"order_id": "string"})
        b = be({"sku": "string", "coupon": "int"}, ["sku"],
               {"order_id": "string"})
        cases.append(("new frontend field type clash", f, b, "coupon"))
        f = fe({}, {"order_id": "string", "tracking": "string"})
        cases.append(("new frontend needs new field, old backend",
                      f, BASE_BE, "tracking"))
        b = copy.deepcopy(BASE_BE); b["returns"] = {}
        cases.append(("backend returns nothing", BASE_FE, b, "order_id"))
        b = copy.deepcopy(BASE_BE); b["required"] = ["sku", "qty", "currency"]
        cases.append(("two new required fields", BASE_FE, b, "qty"))
        f = fe({"sku": "string"}, {"total": "int"},
               {"status": ["paid", "pending", "refunded", "chargeback"]})
        cases.append(("frontend expects new enum, old backend",
                      f, BASE_BE, "chargeback"))
        b = copy.deepcopy(BASE_BE); b["returns"]["order_id"] = "int"
        cases.append(("id type string->int", BASE_FE, b, "order_id"))
        return cases

    def test_12_bad_all_caught_and_located(self):
        cases = self.variants()
        self.assertEqual(len(cases), 12)
        for name, f, b, field in cases:
            with self.subTest(name=name):
                problems = vg.check_pair(f, b)
                self.assertTrue(problems, name)
                self.assertTrue(any(field in p for p in problems),
                                f"{name}: {problems}")


class TestCleanScenarios(unittest.TestCase):
    """8 compatible deploys: zero false blocks."""

    def test_8_clean_zero_false_block(self):
        cases = []
        cases.append(("identical", BASE_FE, BASE_BE))
        b = copy.deepcopy(BASE_BE); b["returns"]["note"] = "string"
        cases.append(("backend adds response field", BASE_FE, b))
        b = copy.deepcopy(BASE_BE); b["accepts"]["coupon"] = "string"
        cases.append(("backend adds optional request field", BASE_FE, b))
        b = copy.deepcopy(BASE_BE); b["enums"]["status"].append("chargeback")
        cases.append(("backend adds enum value", BASE_FE, b))
        b = copy.deepcopy(BASE_BE)
        b["returns"]["amount"] = "int"  # alias kept during expand-contract
        cases.append(("expand-contract alias kept", BASE_FE, b))
        f = fe({"sku": "string", "coupon": "string"},
               {"order_id": "string", "total": "int"})
        b = copy.deepcopy(BASE_BE); b["accepts"]["coupon"] = "string"
        cases.append(("new frontend optional field accepted", f, b))
        f = fe({"sku": "string"}, {"order_id": "string"})
        cases.append(("frontend reads fewer fields", f, BASE_BE))
        cases.append(("empty contracts", fe(), be()))
        self.assertEqual(len(cases), 8)
        for name, f, b in cases:
            with self.subTest(name=name):
                self.assertEqual(vg.check_pair(f, b), [])


class TestMatrixAndDemo(unittest.TestCase):
    def test_demo_naive_half_fail_guarded_zero(self):
        r = vg.demo()
        self.assertEqual(r["naive"]["failed"], 500)
        self.assertEqual(r["naive"]["total"], 1000)
        self.assertEqual(r["guarded"]["failed"], 0)

    def test_demo_bad_cells_located(self):
        r = vg.demo()
        cells = r["naive"]["cells"]
        self.assertTrue(cells["fe_oldxbe_new"]["problems"])
        self.assertTrue(cells["fe_newxbe_old"]["problems"])
        self.assertEqual(cells["fe_oldxbe_old"]["problems"], [])
        self.assertEqual(cells["fe_newxbe_new"]["problems"], [])

    def test_matrix_covers_all_four_cells(self):
        m = vg.matrix({"a": BASE_FE, "b": BASE_FE},
                      {"x": BASE_BE, "y": BASE_BE})
        self.assertEqual(len(m), 4)

    def test_audit_exit_codes(self):
        bad = {"frontends": {"fe_old": vg.FE_OLD},
               "backends": {"be_new": vg.BE_NEW_NAIVE}}
        good = {"frontends": {"fe_old": vg.FE_OLD, "fe_new": vg.FE_NEW_TOLERANT},
                "backends": {"be_old": vg.BE_OLD, "be_new": vg.BE_NEW_GUARDED}}
        for spec, want in ((bad, 1), (good, 0)):
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False) as fh:
                json.dump(spec, fh)
                path = fh.name
            try:
                self.assertEqual(vg.main(["--audit", path]), want)
            finally:
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()


class TestEdges(unittest.TestCase):
    def test_traffic_weighting(self):
        fes = {"fe_old": vg.FE_OLD, "fe_new": vg.FE_NEW}
        bes = {"be_old": vg.BE_OLD, "be_new": vg.BE_NEW_NAIVE}
        failed, total, _ = vg.simulate(
            fes, bes, {("fe_old", "be_new"): 30, ("fe_new", "be_new"): 70})
        self.assertEqual((failed, total), (30, 100))

    def test_zero_traffic_bad_cell_fails_nobody(self):
        fes = {"fe_old": vg.FE_OLD}
        bes = {"be_new": vg.BE_NEW_NAIVE}
        failed, total, cells = vg.simulate(fes, bes, {("fe_old", "be_new"): 0})
        self.assertEqual((failed, total), (0, 0))
        self.assertTrue(cells[("fe_old", "be_new")]["problems"])

    def test_multiple_problems_all_listed(self):
        problems = vg.check_pair(vg.FE_OLD, vg.BE_NEW_NAIVE)
        self.assertEqual(len(problems), 2)

    def test_extra_unknown_request_field_ignored(self):
        f = fe({"sku": "string", "debug": "string"}, {"order_id": "string"})
        self.assertEqual(vg.check_pair(f, BASE_BE), [])

    def test_enum_not_declared_by_backend_ignored(self):
        b = be({"sku": "string"}, ["sku"], {"order_id": "string", "total": "int"})
        self.assertEqual(vg.check_pair(BASE_FE, b), [])

    def test_audit_dict_only_bad_cells(self):
        spec = {"frontends": {"fe_old": vg.FE_OLD, "fe_new": vg.FE_NEW},
                "backends": {"be_old": vg.BE_OLD, "be_new": vg.BE_NEW_NAIVE}}
        bad = vg.audit(spec)
        self.assertEqual(sorted(bad), ["fe_newxbe_old", "fe_oldxbe_new"])

    def test_demo_main_returns_zero(self):
        self.assertEqual(vg.main(["--demo"]), 0)

    def test_guarded_matrix_all_green(self):
        m = vg.matrix({"fe_old": vg.FE_OLD, "fe_new": vg.FE_NEW_TOLERANT},
                      {"be_old": vg.BE_OLD, "be_new": vg.BE_NEW_GUARDED})
        self.assertTrue(all(not p for p in m.values()))
