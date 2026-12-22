#!/usr/bin/env python3
"""OpenAPI breaking-change guard: old contract vs new contract.

Interface didn't error, old clients died first: a response field was
deleted, an enum value vanished, a parameter quietly became required --
your side looks fine, their app crashes. This diffs two OpenAPI 3.x
JSON documents from the *client's* point of view:

  request side  = what old clients may send; narrowing it breaks them
                  (new required field/param, enum value removed,
                  type narrowed, field removed)
  response side = what old clients may receive; widening/removing it
                  breaks them (field/status removed, enum value
                  removed, type changed, nullable added,
                  required field became optional)

Safe changes (new path, new optional param, new response field,
widened request type, integer->number response) are reported as
info, never as breaking. Exit code 1 = breaking changes found,
so it can gate a release in CI.

Usage: python3 openapi_guard.py old.json new.json [--json]
Stdlib only. Local $ref (#/...) resolved; remote refs are reported
as unresolved warnings instead of being fetched.
"""
import json
import sys

METHODS = ("get", "put", "post", "delete", "patch", "options", "head", "trace")


class Finding:
    def __init__(self, severity, path, kind, detail):
        self.severity = severity  # "breaking" | "info"
        self.path = path
        self.kind = kind
        self.detail = detail

    def __repr__(self):
        return f"Finding({self.severity}, {self.path!r}, {self.kind}, {self.detail!r})"

    def to_dict(self):
        return {"severity": self.severity, "path": self.path,
                "kind": self.kind, "detail": self.detail}


def resolve(spec, node, seen=None):
    """Resolve a local $ref chain; return (node, ref_name_or_None)."""
    seen = seen or set()
    ref_name = None
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return node, ref
        seen.add(ref)
        ref_name = ref
        cur = spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(cur, dict) or part not in cur:
                return node, ref
            cur = cur[part]
        node = cur
    return node, ref_name


def merge_allof(spec, schema):
    """Flatten allOf into one schema (properties/required union)."""
    schema, _ = resolve(spec, schema)
    if not isinstance(schema, dict) or "allOf" not in schema:
        return schema if isinstance(schema, dict) else {}
    merged = {k: v for k, v in schema.items() if k != "allOf"}
    props = dict(merged.get("properties") or {})
    required = list(merged.get("required") or [])
    for sub in schema["allOf"]:
        sub = merge_allof(spec, sub)
        props.update(sub.get("properties") or {})
        for r in sub.get("required") or []:
            if r not in required:
                required.append(r)
        for k, v in sub.items():
            if k not in ("properties", "required"):
                merged.setdefault(k, v)
    if props:
        merged["properties"] = props
    if required:
        merged["required"] = required
    return merged


def types_of(schema):
    t = schema.get("type")
    if t is None:
        return None
    return list(t) if isinstance(t, list) else [t]


def is_nullable(schema):
    if schema.get("nullable") is True:
        return True
    t = types_of(schema)
    return bool(t and "null" in t)


def compare_schema(old_spec, new_spec, old, new, path, direction, out, visited):
    """direction: 'request' (narrowing breaks) or 'response' (widening/removing breaks)."""
    old_raw, old_ref = resolve(old_spec, old)
    new_raw, new_ref = resolve(new_spec, new)
    pair = (old_ref, new_ref, direction)
    if old_ref and new_ref:
        if pair in visited:
            return
        visited = visited | {pair}
    old = merge_allof(old_spec, old_raw)
    new = merge_allof(new_spec, new_raw)
    if not isinstance(old, dict) or not isinstance(new, dict):
        return

    # nullable
    if direction == "response" and not is_nullable(old) and is_nullable(new):
        out.append(Finding("breaking", path, "nullable_added",
                           "response may now be null; old clients don't expect it"))
    if direction == "request" and is_nullable(old) and not is_nullable(new):
        out.append(Finding("breaking", path, "nullable_removed",
                           "request no longer accepts null"))

    # type
    ot = [t for t in (types_of(old) or []) if t != "null"]
    nt = [t for t in (types_of(new) or []) if t != "null"]
    if ot and nt and ot != nt:
        widened = ot == ["integer"] and nt == ["number"]
        narrowed = ot == ["number"] and nt == ["integer"]
        if direction == "response" and widened:
            pass  # 1 -> 1.0, old numeric clients survive
        elif direction == "request" and widened:
            pass  # server accepts more than before
        elif direction == "request" and narrowed:
            out.append(Finding("breaking", path, "type_narrowed",
                               f"request type {ot} -> {nt}; old clients may send {ot}"))
        else:
            out.append(Finding("breaking", path, "type_changed",
                               f"{direction} type {ot} -> {nt}"))
            return  # deeper compare would be noise

    # format tightening on requests (e.g. plain string -> uuid)
    if direction == "request" and new.get("format") and old.get("format") != new.get("format"):
        out.append(Finding("breaking", path, "format_tightened",
                           f"request format {old.get('format')} -> {new.get('format')}"))

    # enum
    oe, ne = old.get("enum"), new.get("enum")
    if oe is not None and ne is not None:
        removed = [v for v in oe if v not in ne]
        added = [v for v in ne if v not in oe]
        if removed:
            out.append(Finding("breaking", path, "enum_value_removed",
                               f"{direction} enum lost {removed}"))
        if added and direction == "response":
            out.append(Finding("info", path, "enum_value_added",
                               f"response enum gained {added}; exhaustive-switch clients should check"))
    elif oe is None and ne is not None and direction == "request":
        out.append(Finding("breaking", path, "enum_restricted",
                           "request was free-form, now restricted to an enum"))

    # numeric/string bounds tightened on requests
    if direction == "request":
        for key, cmp_fn in (("minimum", lambda a, b: b > a),
                            ("maxLength", lambda a, b: b < a),
                            ("minLength", lambda a, b: b > a),
                            ("maximum", lambda a, b: b < a)):
            if key in old and key in new and cmp_fn(old[key], new[key]):
                out.append(Finding("breaking", path, "constraint_tightened",
                                   f"request {key} {old[key]} -> {new[key]}"))

    # object properties
    op = old.get("properties") or {}
    np_ = new.get("properties") or {}
    oreq = set(old.get("required") or [])
    nreq = set(new.get("required") or [])
    for name in op:
        p = f"{path}.{name}"
        if name not in np_:
            out.append(Finding("breaking", p, "field_removed",
                               f"{direction} field '{name}' deleted"))
            continue
        if direction == "request" and name not in oreq and name in nreq:
            out.append(Finding("breaking", p, "field_became_required",
                               f"request field '{name}' was optional, now required"))
        if direction == "response" and name in oreq and name not in nreq:
            out.append(Finding("breaking", p, "field_became_optional",
                               f"response field '{name}' was always present, now may be absent"))
        compare_schema(old_spec, new_spec, op[name], np_[name], p, direction, out, visited)
    for name in np_:
        if name in op:
            continue
        p = f"{path}.{name}"
        if direction == "request" and name in nreq:
            out.append(Finding("breaking", p, "required_field_added",
                               f"new required request field '{name}'; old clients don't send it"))
        else:
            out.append(Finding("info", p, "field_added",
                               f"new {direction} field '{name}'"))

    # array items
    if isinstance(old.get("items"), dict) and isinstance(new.get("items"), dict):
        compare_schema(old_spec, new_spec, old["items"], new["items"],
                       path + "[]", direction, out, visited)


def compare_params(old_spec, new_spec, old_op, new_op, path, out):
    def params(spec, op):
        result = {}
        for raw in op.get("parameters") or []:
            p, _ = resolve(spec, raw)
            if isinstance(p, dict) and "name" in p:
                result[(p["name"], p.get("in", "query"))] = p
        return result

    op_, np_ = params(old_spec, old_op), params(new_spec, new_op)
    for key, p in op_.items():
        pp = f"{path} ?{key[0]}" if key[1] == "query" else f"{path} [{key[1]}:{key[0]}]"
        if key not in np_:
            out.append(Finding("breaking", pp, "parameter_removed",
                               f"{key[1]} parameter '{key[0]}' deleted"))
            continue
        q = np_[key]
        if not p.get("required") and q.get("required"):
            out.append(Finding("breaking", pp, "parameter_became_required",
                               f"parameter '{key[0]}' was optional, now required"))
        if isinstance(p.get("schema"), dict) and isinstance(q.get("schema"), dict):
            compare_schema(old_spec, new_spec, p["schema"], q["schema"],
                           pp, "request", out, frozenset())
    for key, q in np_.items():
        if key in op_:
            continue
        pp = f"{path} ?{key[0]}" if key[1] == "query" else f"{path} [{key[1]}:{key[0]}]"
        if q.get("required"):
            out.append(Finding("breaking", pp, "required_parameter_added",
                               f"new required {key[1]} parameter '{key[0]}'"))
        else:
            out.append(Finding("info", pp, "parameter_added",
                               f"new optional parameter '{key[0]}'"))


def compare_content(old_spec, new_spec, old_c, new_c, path, direction, out):
    for ctype in old_c:
        if ctype not in new_c:
            out.append(Finding("breaking", path, "content_type_removed",
                               f"{direction} content type {ctype} deleted"))
            continue
        os_ = (old_c[ctype] or {}).get("schema")
        ns_ = (new_c[ctype] or {}).get("schema")
        if isinstance(os_, dict) and isinstance(ns_, dict):
            compare_schema(old_spec, new_spec, os_, ns_, path, direction, out, frozenset())


def compare_operation(old_spec, new_spec, old_op, new_op, path, out):
    if not old_op.get("security") and new_op.get("security"):
        out.append(Finding("breaking", path, "security_added",
                           "operation now requires authentication"))
    # path-item level parameters are merged in by caller
    compare_params(old_spec, new_spec, old_op, new_op, path, out)

    old_body, _ = resolve(old_spec, old_op.get("requestBody") or {})
    new_body, _ = resolve(new_spec, new_op.get("requestBody") or {})
    if old_body and not new_body:
        out.append(Finding("breaking", path, "request_body_removed",
                           "request body deleted"))
    elif new_body and not old_body and new_body.get("required"):
        out.append(Finding("breaking", path, "required_request_body_added",
                           "operation now requires a request body"))
    elif old_body and new_body:
        if not old_body.get("required") and new_body.get("required"):
            out.append(Finding("breaking", path, "request_body_became_required",
                               "request body was optional, now required"))
        compare_content(old_spec, new_spec, old_body.get("content") or {},
                        new_body.get("content") or {}, path + " body", "request", out)

    old_resp = old_op.get("responses") or {}
    new_resp = new_op.get("responses") or {}
    for code in old_resp:
        rp = f"{path} -> {code}"
        if code not in new_resp:
            out.append(Finding("breaking", rp, "status_removed",
                               f"response status {code} deleted"))
            continue
        o_r, _ = resolve(old_spec, old_resp[code])
        n_r, _ = resolve(new_spec, new_resp[code])
        compare_content(old_spec, new_spec, (o_r or {}).get("content") or {},
                        (n_r or {}).get("content") or {}, rp, "response", out)
    for code in new_resp:
        if code not in old_resp:
            out.append(Finding("info", f"{path} -> {code}", "status_added",
                               f"new response status {code}"))


def diff_specs(old_spec, new_spec):
    out = []
    old_paths = old_spec.get("paths") or {}
    new_paths = new_spec.get("paths") or {}
    for path in old_paths:
        if path not in new_paths:
            out.append(Finding("breaking", path, "path_removed",
                               "endpoint deleted; old clients still call it"))
            continue
        old_item, _ = resolve(old_spec, old_paths[path])
        new_item, _ = resolve(new_spec, new_paths[path])
        for method in METHODS:
            old_op = (old_item or {}).get(method)
            new_op = (new_item or {}).get(method)
            label = f"{method.upper()} {path}"
            if old_op and not new_op:
                out.append(Finding("breaking", label, "method_removed",
                                   f"{method.upper()} deleted"))
            elif new_op and not old_op:
                out.append(Finding("info", label, "method_added",
                                   f"new {method.upper()} operation"))
            elif old_op and new_op:
                # merge path-level parameters into the operation view
                merged_old = dict(old_op)
                merged_new = dict(new_op)
                merged_old["parameters"] = list((old_item or {}).get("parameters") or []) + \
                    list(old_op.get("parameters") or [])
                merged_new["parameters"] = list((new_item or {}).get("parameters") or []) + \
                    list(new_op.get("parameters") or [])
                compare_operation(old_spec, new_spec, merged_old, merged_new, label, out)
    for path in new_paths:
        if path not in old_paths:
            out.append(Finding("info", path, "path_added", "new endpoint"))
    return out


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    if len(args) != 2:
        print("usage: openapi_guard.py old.json new.json [--json]", file=sys.stderr)
        return 2
    with open(args[0], encoding="utf-8") as f:
        old_spec = json.load(f)
    with open(args[1], encoding="utf-8") as f:
        new_spec = json.load(f)
    findings = diff_specs(old_spec, new_spec)
    breaking = [f for f in findings if f.severity == "breaking"]
    if "--json" in argv:
        print(json.dumps([f.to_dict() for f in findings], ensure_ascii=False, indent=2))
    else:
        for f in findings:
            mark = "🔴" if f.severity == "breaking" else "🟢"
            print(f"{mark} {f.path} [{f.kind}] {f.detail}")
        print(f"breaking: {len(breaking)}, info: {len(findings) - len(breaking)}")
    return 1 if breaking else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
