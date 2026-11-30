"""Watched state and the frame rule: the design says what each box may write; the compiler sees the rest."""
import subprocess
from pathlib import Path

import pytest

from espalier.design import parse_design, render_mermaid
from espalier.rules import path_pattern, state_changes
from espalier.workspace import Project

DESIGN = """%% flow: shop
%% writes price: nothing
%% writes keep: store.orders
flowchart LR
    price[Price it] --> keep[Keep the order]
"""
CODE = '''from espalier import node

@node("shop")
def run(store, n):
    return keep(store, price(store, n))

@node("shop.price")
def price(store, n):
    return n * 10

@node("shop.keep")
def keep(store, total):
    store["orders"].append(total)
    return total
'''
HARNESS = '''from espalier import watch

def run(cases, seed):
    from src.shop import run as flow
    world = {"store": {"orders": [], "audit": []}}
    watch(lambda: world)
    for n in range(cases):
        flow(world["store"], n)
    return world
'''


@pytest.fixture
def project(tmp_path: Path) -> Project:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="shop")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "__init__.py").write_text("")
    (tmp_path / "src" / "shop.py").write_text(CODE)
    (tmp_path / "checks").mkdir(exist_ok=True)
    (tmp_path / "checks" / "harness.py").write_text(HARNESS)
    (tmp_path / "checks" / "rules.py").write_text("")
    p.save_draft("shop", DESIGN)
    return p


def test_writes_lines_round_trip_and_become_rules():
    d = parse_design(DESIGN)
    assert [r.text for r in d.rules] == ["changes nothing in the watched state",
                                         "the watched state changes only inside the design's boxes, never between them",
                                         "changes nothing in the watched state except store.orders"]
    assert render_mermaid(parse_design(render_mermaid(d))) == render_mermaid(d)
    assert "%% writes keep: store.orders" in render_mermaid(d)


def test_changes_are_paths_a_design_can_name():
    before = {"store": {"orders": [], "audit": []}}
    after = {"store": {"orders": [5], "audit": []}}
    assert state_changes(before, after) == ["store['orders']"]
    assert path_pattern("store['orders']") == "store.*"


VALUE_RULE = 'from espalier import rule\n\n@rule("shop.keep", "stores the total it was given")\ndef stores(ctx):\n    return None if ctx.after["store"]["orders"][-1] == ctx.inputs["total"] else "stored something else"\n'


def test_boxes_that_write_only_what_they_declare_compile(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*").replace(
        "flowchart LR", "%% rule keep: stores the total it was given\nflowchart LR"))
    (project.root / "checks" / "rules.py").write_text(VALUE_RULE)
    result = project.check("shop")
    assert result["passed"], result["problems"]
    assert "only by what they may change" in result["summary"]  # price: its only rule is "changes nothing"


def test_a_box_that_writes_state_needs_more_than_its_writes_line(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*"))
    result = project.check("shop")
    assert not result["passed"]
    assert any("Keep the order" in p and "only its %% writes line checks it" in p for p in result["problems"])


def test_a_decision_writes_nothing_unless_it_says_so():
    d = parse_design(DESIGN.replace("price[Price it] --> keep[Keep the order]",
                                    "big{Big?} -->|yes| price[Price it]\n    price --> keep[Keep the order]"))
    assert any(r.step == "big" and r.writes == ["nothing"] and r.implicit for r in d.rules)
    assert "%% writes big" not in render_mermaid(d)


def test_a_stray_write_does_not_compile(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*"))
    (project.root / "checks" / "rules.py").write_text(VALUE_RULE.replace("@rule", "#"))
    (project.root / "src" / "shop.py").write_text(CODE.replace("    return n * 10", '    store["audit"].append(n)\n    return n * 10'))
    result = project.check("shop")
    assert not result["passed"]
    assert any("Price it" in p and "audit" in p and "does not say it writes" in p for p in result["problems"])


def test_without_watch_the_frame_rule_says_how_to_fix_it(project: Project):
    (project.root / "checks" / "harness.py").write_text(HARNESS.replace("    watch(lambda: world)\n", ""))
    result = project.check("shop")
    assert not result["passed"] and any("watch(" in p for p in result["problems"])


def test_a_change_between_boxes_does_not_compile(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*"))
    (project.root / "src" / "shop.py").write_text(CODE.replace(
        "    return keep(store, price(store, n))", '    total = price(store, n)\n    store["audit"].append(n)\n    return keep(store, total)'))
    result = project.check("shop")
    assert not result["passed"]
    assert any("outside every box" in p and "audit" in p for p in result["problems"]), result["problems"]


def test_receipt_names_its_inputs_by_content(project: Project):
    import json
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*"))
    project.check("shop")
    first = json.loads((project.root / ".espalier" / "receipts" / "shop" / "receipt.json").read_text())["inputs"]
    project.check("shop")
    again = json.loads((project.root / ".espalier" / "receipts" / "shop" / "receipt.json").read_text())["inputs"]
    assert first["id"] == again["id"] and any(k.startswith("code:") for k in first["files"])
    (project.root / "src" / "shop.py").write_text(CODE + "\n")
    project.check("shop")
    changed = json.loads((project.root / ".espalier" / "receipts" / "shop" / "receipt.json").read_text())["inputs"]
    assert changed["id"] != first["id"]


def test_a_writes_line_wider_than_the_box_is_flagged(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.orders, store.audit").replace(
        "flowchart LR", "%% rule keep: stores the total it was given\nflowchart LR"))
    (project.root / "checks" / "rules.py").write_text(VALUE_RULE)
    result = project.check("shop")
    assert result["passed"]
    assert any("store.audit" in w and "no run changed it" in w for w in result["warnings"]), result["warnings"]


def test_identity_checks_on_recorded_values_are_flagged(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*").replace(
        "flowchart LR", "%% rule keep: stores the total it was given\nflowchart LR"))
    (project.root / "checks" / "rules.py").write_text(VALUE_RULE.replace(
        'return None if ctx.after["store"]["orders"][-1] == ctx.inputs["total"]',
        'return None if ctx.output is not None and ctx.after["store"]["orders"][-1] == ctx.inputs["total"] or ctx.output is ctx.inputs["total"]'))
    result = project.check("shop")
    assert any("compares by identity" in w for w in result["warnings"]), result["warnings"]
    assert sum("compares by identity" in w for w in result["warnings"]) == 1   # `is not None` is fine


def test_a_box_changing_state_nobody_watches_does_not_compile(project: Project):
    project.save_draft("shop", DESIGN.replace("store.orders", "store.*").replace(
        "flowchart LR", "%% rule keep: stores the total it was given\nflowchart LR"))
    (project.root / "checks" / "rules.py").write_text(VALUE_RULE)
    (project.root / "src" / "shop.py").write_text(CODE.replace(
        '@node("shop.price")\ndef price(store, n):', 'AUDIT = []\n\n@node("shop.price")\ndef price(store, n, log=AUDIT):\n    log.append(n)'))
    result = project.check("shop")
    assert not result["passed"]
    assert any("[E0019]" in p and "log" in p and "Price it" in p for p in result["problems"]), result["problems"]
