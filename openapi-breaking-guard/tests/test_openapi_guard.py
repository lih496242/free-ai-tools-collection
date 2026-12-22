import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from openapi_guard import diff_specs  # noqa: E402

BASE = {
    "openapi": "3.0.3", "info": {"title": "T", "version": "1"},
    "paths": {
        "/orders": {"get": {
            "parameters": [{"name": "page", "in": "query", "required": False,
                            "schema": {"type": "integer"}}],
            "responses": {"200": {"description": "ok", "content": {
                "application/json": {"schema": {
                    "type": "object", "required": ["total", "status"],
                    "properties": {
                        "total": {"type": "integer"},
                        "status": {"type": "string",
                                   "enum": ["paid", "pending", "shipped"]},
                        "note": {"type": "string"}}}}}}}}},
        "/orders/{id}": {
            "get": {"parameters": [{"name": "id", "in": "path", "required": True,
                                    "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "ok", "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}},
                        "404": {"description": "nf"}}},
            "post": {"requestBody": {"required": True, "content": {
                        "application/json": {"schema": {
                            "type": "object", "required": ["amount"],
                            "properties": {
                                "amount": {"type": "number"},
                                "currency": {"type": "string", "enum": ["USD", "EUR"]},
                                "coupon": {"type": "string"}}}}}},
                     "responses": {"201": {"description": "created"}}}},
    },
    "components": {"schemas": {"Order": {
        "type": "object", "required": ["id", "amount"],
        "properties": {"id": {"type": "string"}, "amount": {"type": "number"},
                       "vip": {"type": "boolean"}}}}},
}


def breaking(old, new):
    return [f for f in diff_specs(old, new) if f.severity == "breaking"]


def mutated(fn):
    new = copy.deepcopy(BASE)
    fn(new)
    return new


def resp_schema(spec):
    return spec["paths"]["/orders"]["get"]["responses"]["200"]["content"][
        "application/json"]["schema"]


def body_schema(spec):
    return spec["paths"]["/orders/{id}"]["post"]["requestBody"]["content"][
        "application/json"]["schema"]


# --- 12 planted breaking changes (acceptance: each must be caught, located) ---
PLANTED = [
    ("path_removed", lambda s: s["paths"].pop("/orders")),
    ("method_removed", lambda s: s["paths"]["/orders/{id}"].pop("post")),
    ("status_removed",
     lambda s: s["paths"]["/orders/{id}"]["get"]["responses"].pop("404")),
    ("field_removed", lambda s: resp_schema(s)["properties"].pop("note")),
    ("type_changed",
     lambda s: resp_schema(s)["properties"].update(total={"type": "string"})),
    ("enum_value_removed",
     lambda s: resp_schema(s)["properties"]["status"].update(enum=["paid", "pending"])),
    ("required_parameter_added",
     lambda s: s["paths"]["/orders"]["get"]["parameters"].append(
         {"name": "tenant", "in": "query", "required": True,
          "schema": {"type": "string"}})),
    ("parameter_became_required",
     lambda s: s["paths"]["/orders"]["get"]["parameters"][0].update(required=True)),
    ("required_field_added",
     lambda s: (body_schema(s)["properties"].update(trace={"type": "string"}),
                body_schema(s)["required"].append("trace"))),
    ("field_became_required",
     lambda s: body_schema(s)["required"].append("coupon")),
    ("type_narrowed",
     lambda s: body_schema(s)["properties"].update(amount={"type": "integer"})),
    ("field_became_optional",
     lambda s: s["components"]["schemas"]["Order"].update(required=["id"])),
]

# --- 8 clean changes (acceptance: zero breaking) ---
CLEAN = [
    ("new path", lambda s: s["paths"].update({"/health": {"get": {
        "responses": {"200": {"description": "ok"}}}}})),
    ("new optional param",
     lambda s: s["paths"]["/orders"]["get"]["parameters"].append(
         {"name": "q", "in": "query", "required": False,
          "schema": {"type": "string"}})),
    ("new response field",
     lambda s: resp_schema(s)["properties"].update(extra={"type": "string"})),
    ("new optional request field",
     lambda s: body_schema(s)["properties"].update(memo={"type": "string"})),
    ("response int->number widened",
     lambda s: resp_schema(s)["properties"].update(total={"type": "number"})),
    ("request integer param widened to number",
     lambda s: s["paths"]["/orders"]["get"]["parameters"][0].update(
         schema={"type": "number"})),
    ("new status code",
     lambda s: s["paths"]["/orders"]["get"]["responses"].update(
         {"429": {"description": "slow down"}})),
    ("identical spec", lambda s: None),
]


class TestAcceptance(unittest.TestCase):
    def test_12_planted_breaking_all_caught(self):
        caught = 0
        for kind, fn in PLANTED:
            hits = breaking(BASE, mutated(fn))
            kinds = [f.kind for f in hits]
            self.assertIn(kind, kinds, f"{kind} not caught, got {kinds}")
            caught += 1
        self.assertEqual(caught, 12)

    def test_8_clean_changes_zero_breaking(self):
        for name, fn in CLEAN:
            hits = breaking(BASE, mutated(fn))
            self.assertEqual(hits, [], f"clean change '{name}' flagged: {hits}")


class TestGuard(unittest.TestCase):
    def test_findings_locate_the_field(self):
        hits = breaking(BASE, mutated(
            lambda s: resp_schema(s)["properties"].pop("note")))
        self.assertEqual(hits[0].path, "GET /orders -> 200.note")

    def test_ref_resolved_before_compare(self):
        hits = breaking(BASE, mutated(
            lambda s: s["components"]["schemas"]["Order"]["properties"].pop("vip")))
        self.assertEqual([f.kind for f in hits], ["field_removed"])
        self.assertTrue(hits[0].path.endswith(".vip"))

    def test_response_nullable_added_breaks(self):
        hits = breaking(BASE, mutated(
            lambda s: resp_schema(s)["properties"]["note"].update(nullable=True)))
        self.assertIn("nullable_added", [f.kind for f in hits])

    def test_request_enum_value_removed_breaks(self):
        hits = breaking(BASE, mutated(
            lambda s: body_schema(s)["properties"]["currency"].update(enum=["USD"])))
        self.assertIn("enum_value_removed", [f.kind for f in hits])

    def test_security_added_breaks(self):
        hits = breaking(BASE, mutated(
            lambda s: s["paths"]["/orders"]["get"].update(
                security=[{"apiKey": []}])))
        self.assertIn("security_added", [f.kind for f in hits])

    def test_nested_array_items_compared(self):
        old = copy.deepcopy(BASE)
        resp_schema(old)["properties"]["items"] = {
            "type": "array", "items": {"type": "object",
                                       "properties": {"qty": {"type": "integer"}}}}
        new = copy.deepcopy(old)
        resp_schema(new)["properties"]["items"]["items"]["properties"][
            "qty"] = {"type": "string"}
        hits = breaking(old, new)
        self.assertEqual(hits[0].path, "GET /orders -> 200.items[].qty")

    def test_recursive_ref_does_not_hang(self):
        spec = {"openapi": "3.0.3", "info": {"title": "T", "version": "1"},
                "paths": {"/tree": {"get": {"responses": {"200": {
                    "description": "ok", "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Node"}}}}}}}},
                "components": {"schemas": {"Node": {
                    "type": "object", "properties": {
                        "name": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Node"}}}}}}
        self.assertEqual(breaking(spec, copy.deepcopy(spec)), [])

    def test_allof_merged(self):
        old = copy.deepcopy(BASE)
        resp_schema(old).update({"allOf": [
            {"type": "object", "properties": {"a": {"type": "string"}}}]})
        new = copy.deepcopy(old)
        resp_schema(new)["allOf"][0]["properties"].pop("a")
        self.assertIn("field_removed", [f.kind for f in breaking(old, new)])

    def test_response_enum_added_is_info_not_breaking(self):
        new = mutated(lambda s: resp_schema(s)["properties"]["status"].update(
            enum=["paid", "pending", "shipped", "refunded"]))
        findings = diff_specs(BASE, new)
        self.assertEqual([f for f in findings if f.severity == "breaking"], [])
        self.assertIn("enum_value_added", [f.kind for f in findings])

    def test_example_files_have_9_breaking(self):
        import json
        d = Path(__file__).parent.parent / "examples"
        old = json.loads((d / "old.json").read_text())
        new = json.loads((d / "new.json").read_text())
        self.assertEqual(len(breaking(old, new)), 9)


if __name__ == "__main__":
    unittest.main()
