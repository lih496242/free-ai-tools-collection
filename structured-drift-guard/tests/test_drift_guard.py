import sys, pathlib, copy
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from drift_guard import compare, check_batch

BASE = {"order_id": "A-1", "amount": 129.5, "status": "paid",
        "customer": {"name": "Li", "vip": True}, "items": [{"sku": "X1", "qty": 2}]}
def kinds(f): return [x["kind"] for x in f]
def mut(fn):
    n = copy.deepcopy(BASE); fn(n); return n

def test_identical_no_drift(): assert compare(BASE, copy.deepcopy(BASE)) == []
def test_value_change_same_type_ok():
    assert compare(BASE, mut(lambda n: n.update(amount=88.0, order_id="A-9"))) == []
def test_amount_becomes_string():
    f = compare(BASE, mut(lambda n: n.update(amount="129.5")))
    assert kinds(f) == ["type_change"] and f[0]["path"] == "amount"
def test_field_removed():
    assert kinds(compare(BASE, mut(lambda n: n.pop("status")))) == ["field_removed"]
def test_field_renamed_same_value():
    f = compare(BASE, mut(lambda n: n.update(total=n.pop("amount"))))
    assert kinds(f) == ["field_renamed"]
def test_null_introduced():
    assert kinds(compare(BASE, mut(lambda n: n.update(status=None)))) == ["null_introduced"]
def test_bool_becomes_int_is_type_change():
    f = compare(BASE, mut(lambda n: n["customer"].update(vip=1)))
    assert kinds(f) == ["type_change"] and f[0]["path"] == "customer.vip"
def test_int_float_widening_ok():
    assert compare({"qty": 2}, {"qty": 2.0}) == []
def test_nested_field_removed_path():
    f = compare(BASE, mut(lambda n: n["customer"].pop("name")))
    assert f[0]["path"] == "customer.name"
def test_list_emptied():
    assert kinds(compare(BASE, mut(lambda n: n.update(items=[])))) == ["list_emptied"]
def test_list_item_type_drift():
    f = compare(BASE, mut(lambda n: n["items"][0].update(qty="2")))
    assert f[0]["path"] == "items[].qty" and f[0]["kind"] == "type_change"
def test_field_added_is_warning_only():
    rep = check_batch([BASE], [mut(lambda n: n.update(note="hi"))])
    assert rep["drifted_samples"] == 0 and rep["kinds"] == {"field_added": 1}
def test_enum_escape_in_batch():
    gold = [dict(BASE, status=s) for s in ["paid", "pending", "paid", "pending"]]
    new = [dict(BASE, status=s) for s in ["paid", "pending", "PAID_OK", "pending"]]
    rep = check_batch(gold, new)
    assert rep["drifted_samples"] == 1 and rep["kinds"] == {"enum_escape": 1}
def test_free_text_not_enum():
    gold = [dict(BASE, order_id=f"A-{i}") for i in range(6)]
    new = [dict(BASE, order_id=f"B-{i}") for i in range(6)]
    assert check_batch(gold, new)["drifted_samples"] == 0
def test_count_mismatch_raises():
    try:
        check_batch([BASE], []); assert False
    except ValueError: pass
def test_acceptance_15_buried_10_clean():
    gold, new = [], []
    for i in range(25):
        g = {"order_id": f"A-{i}", "amount": 100.0 + i,
             "status": ["paid", "pending", "shipped"][i % 3],
             "customer": {"name": f"C{i}", "vip": i % 2 == 0},
             "items": [{"sku": "X1", "qty": 1}]}
        gold.append(g); new.append(copy.deepcopy(g))
    buried = [
        lambda n: n.update(amount=str(n["amount"])),
        lambda n: n.pop("status"),
        lambda n: n.update(total=n.pop("amount")),
        lambda n: n.update(status=None),
        lambda n: n["customer"].update(vip=1),
        lambda n: n["customer"].pop("name"),
        lambda n: n.update(items=[]),
        lambda n: n["items"][0].update(qty="1"),
        lambda n: n.update(status="PAID_OK"),
        lambda n: n.update(amount=None),
        lambda n: n.pop("order_id"),
        lambda n: n["items"][0].pop("sku"),
        lambda n: n.update(customer="Li"),
        lambda n: n.update(items={"sku": "X1"}),
        lambda n: n.update(status=200),
    ]
    for i, fn in enumerate(buried): fn(new[i])
    rep = check_batch(gold, new)
    assert rep["drifted_samples"] == 15, rep["kinds"]
    assert all(not p["findings"] for p in rep["per_sample"][15:])
