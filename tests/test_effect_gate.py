"""A box that changes state must have a rule (or be marked unchecked on purpose).

Found by the overnight experiment: three planted bugs passed the compile because the boxes they lived in
changed state with no rule, and showed only as "ran with no rule".
"""
import subprocess
from pathlib import Path

import pytest

from espalier.workspace import Project

DESIGN = """%% flow: shop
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
    store.append(total)       # changes state the caller passed in
    return total
'''
HARNESS = '''def run(cases, seed):
    from src.shop import run as flow
    store = []
    for n in range(cases):
        flow(store, n)
    return store
'''
RULE = '''from espalier import rule

@rule("shop.keep", "stores the total it was given")
def stores(ctx):
    return None if ctx.output == ctx.inputs["total"] else "stored something else"
'''


@pytest.fixture
def project(tmp_path: Path) -> Project:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="shop")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("")
    (tmp_path / "src" / "shop.py").write_text(CODE)
    (tmp_path / "checks").mkdir()
    (tmp_path / "checks" / "harness.py").write_text(HARNESS)
    return p


def test_a_box_that_changes_state_without_a_rule_does_not_compile(project: Project):
    project.save_draft("shop", DESIGN)
    result = project.check("shop")
    assert not result["passed"]
    assert any("Keep the order" in p and "changes store.append" in p for p in result["problems"])
    assert not any("Price it" in p for p in result["problems"])  # price changes nothing: no rule needed


def test_marking_it_unchecked_or_adding_a_rule_lets_it_compile(project: Project):
    project.save_draft("shop", DESIGN.replace("flowchart LR", "%% unchecked: keep\nflowchart LR"))
    assert project.check("shop")["passed"]
    project.save_draft("shop", DESIGN.replace("flowchart LR", "%% rule keep: stores the total it was given\nflowchart LR"))
    (project.root / "checks" / "rules.py").write_text(RULE)
    assert project.check("shop")["passed"]


def test_a_write_through_a_local_alias_still_needs_a_rule(project: Project):
    (project.root / "src" / "shop.py").write_text(CODE.replace(
        "    store.append(total)       # changes state the caller passed in",
        "    kept = store\n    orders = kept\n    orders.append(total)"))
    project.save_draft("shop", DESIGN)
    result = project.check("shop")
    assert not result["passed"]
    assert any("Keep the order" in p and "orders.append" in p for p in result["problems"]), result["problems"]
