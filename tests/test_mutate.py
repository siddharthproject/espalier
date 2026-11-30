"""Mutation testing: the compiler plants small bugs per box and reports the ones its rules miss."""
import subprocess
from pathlib import Path

from espalier.mutate import find_mutants, mutated_source
from espalier.workspace import Project

DESIGN = """%% flow: shop
%% rule price: price is ten per item
%% rule keep: returns the total it was given
flowchart LR
    price[Price it] --> keep[Keep the order]
"""
CODE = '''from espalier import node

@node("shop")
def run(store, n):
    return keep(store, price(n))

@node("shop.price")
def price(n):
    return n * 10

@node("shop.keep")
def keep(store, total):
    store.append(total)
    return total
'''
RULES = '''from espalier import rule

@rule("shop.price", "price is ten per item")
def ten(ctx):
    return None if ctx.output == ctx.inputs["n"] * 10 else "wrong price"

@rule("shop.keep", "returns the total it was given")
def returns_total(ctx):   # weak on purpose: never looks at the store
    return None if ctx.output == ctx.inputs["total"] else "returned something else"
'''
HARNESS = '''def run(cases, seed):
    from src.shop import run as flow
    store = []
    for n in range(cases):
        flow(store, n)
    return store
'''


def test_sites_are_found_per_box_and_applied_exactly():
    tree_sites = find_mutants(_write(Path(__import__("tempfile").mkdtemp())) / "src")
    kinds = {(m.box, m.kind) for m in tree_sites}
    assert ("shop.price", "constant") in kinds and ("shop.keep", "delete") in kinds
    keep_delete = next(m for m in tree_sites if m.box == "shop.keep" and m.kind == "delete")
    assert "store.append" not in mutated_source(CODE, keep_delete.index)


def test_a_weak_rule_lets_a_planted_bug_through(tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", DESIGN)
    _write(tmp_path)
    report = project.mutate("shop")
    assert report["baseline_ok"]
    outcomes = {(m["box"], m["kind"]): m["outcome"] for m in report["mutants"]}
    assert outcomes[("shop.price", "constant")] == "killed"       # 10 -> 11 breaks "price is ten per item"
    assert outcomes[("shop.keep", "delete")] == "survived"        # deleting store.append: the weak rule never notices
    assert (tmp_path / ".espalier" / "receipts" / "shop" / "mutation.md").exists()


def _write(root: Path) -> Path:
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "__init__.py").write_text("")
    (root / "src" / "shop.py").write_text(CODE)
    (root / "checks").mkdir(exist_ok=True)
    (root / "checks" / "rules.py").write_text(RULES)
    (root / "checks" / "harness.py").write_text(HARNESS)
    return root


def test_a_decisions_condition_inside_choose_is_mutated():
    src = 'from espalier import choose, node\n\n@node("f.big")\ndef big(n):\n    return choose("yes" if n > 5 else "no")\n'
    root = Path(__import__("tempfile").mkdtemp())
    (root / "m.py").write_text(src)
    kinds = {m.kind for m in find_mutants(root)}
    assert {"compare", "constant"} <= kinds


def test_helpers_outside_boxes_are_mutated_too():
    src = 'from espalier import node\n\ndef _save(store, x):\n    store.append(x)\n\n@node("f.keep")\ndef keep(store, x):\n    _save(store, x)\n'
    root = Path(__import__("tempfile").mkdtemp())
    (root / "m.py").write_text(src)
    assert any(m.box == "helper:_save" and m.kind == "delete" for m in find_mutants(root))


def test_the_mutation_gate_fails_a_compile_whose_rules_miss_a_planted_bug(tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", DESIGN)
    _write(tmp_path)
    assert project.check("shop")["passed"]                      # no gate: the weak rule compiles
    gated = project.check("shop", mutate=True)
    assert not gated["passed"] and "mutation gate" in gated["summary"]
    assert any("Keep the order" in p and "store.append" in p and "No rule notices" in p for p in gated["problems"])


def test_constants_are_shifted_both_ways():
    src = 'from espalier import node\n\n@node("f.big")\ndef big(n):\n    return n > 5\n'
    root = Path(__import__("tempfile").mkdtemp())
    (root / "m.py").write_text(src)
    changes = {m.change for m in find_mutants(root) if m.kind == "constant"}
    assert changes == {"`5` becomes `6`", "`5` becomes `4`"}


def test_conditions_on_strings_and_names_get_mutants_too():
    src = ('from espalier import node\n\n@node("f.ok")\ndef ok(c, vip):\n'
           '    if c == "banned" or not vip:\n        return False\n    return True\n')
    root = Path(__import__("tempfile").mkdtemp())
    (root / "m.py").write_text(src)
    found = {m.kind: m for m in find_mutants(root)}
    assert {"string", "drop", "negate"} <= set(found)
    assert '"banned~"' in mutated_source(src, found["string"].index) or "'banned~'" in mutated_source(src, found["string"].index)
    assert "not (c ==" in mutated_source(src, found["negate"].index) or "not c ==" in mutated_source(src, found["negate"].index)


def test_gate_hints_hide_the_code_from_an_isolated_verifier(tmp_path: Path):
    import json
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", DESIGN)
    _write(tmp_path)
    cfg = json.loads((tmp_path / "espalier.json").read_text())
    (tmp_path / "espalier.json").write_text(json.dumps({**cfg, "isolate_checks": True}))
    project = Project(tmp_path)
    gated = project.check("shop", mutate=True)
    survivor = next(p for p in gated["problems"] if "Keep the order" in p)
    assert "store.append" not in survivor and "shop.py" not in survivor and "No rule notices" in survivor


def test_accepted_survivors_stop_failing_the_gate_but_new_ones_still_do(tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", DESIGN)
    _write(tmp_path)
    assert not project.check("shop", mutate=True)["passed"]
    project.accept_mutants("shop", "imported flow: the store write is checked downstream")
    again = project.check("shop", mutate=True)
    assert again["passed"] and "accepted as known gaps" in again["summary"]
    assert any("known gap, accepted" in w and "imported flow" in w for w in again["warnings"])
    (tmp_path / "src" / "shop.py").write_text((tmp_path / "src" / "shop.py").read_text().replace("return n * 10", "return n * 10 + 0 * 7"))
    assert not project.check("shop", mutate=True)["passed"]     # a new survivor (7 -> 8) is not accepted
