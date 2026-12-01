"""Scenarios: Gherkin run on recorded runs, three ways to keep a test, and the gate into the compiler."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from espalier.scenarios import parse_feature
from espalier.workspace import Project, WorkspaceError

DESIGN = """%% flow: orders
%% rule save: stores the total it was given
flowchart LR
    price[Price items] --> big{Big order?}
    big -->|yes| review[Send to review]
    big -->|no| save[Save order]
"""
CODE = '''from espalier import choose, node

DB = []

@node("orders")
def place(n):
    total = price(n)
    if big(total):
        return review(total)
    return save(total)

@node("orders.price")
def price(n):
    if n < 0:
        raise ValueError("negative quantity")
    return n * 10

@node("orders.big")
def big(total):
    choose("yes" if total > 100 else "no")
    return total > 100

@node("orders.review")
def review(total):
    return {"review": total}

@node("orders.save")
def save(total):
    DB.append(total)
    return {"total": total}
'''
RULES = '''from espalier import NOT_APPLICABLE, rule

@rule("orders.save", "stores the total it was given")
def stores(ctx):
    return None if ctx.failed or ctx.output == {"total": ctx.inputs["total"]} else "stored something else"
'''
STEPS = '''from espalier.scenarios import given, when, then
from src.orders import place

@given("an order of {n} items")
def order(ctx, n):
    ctx.n = n

@when("the customer places it")
def places(ctx):
    return place(ctx.n)

@then("the total is {total}")
def total(ctx, total):
    assert ctx.result["total"] == total, ctx.result
'''
HARNESS = '''from src.orders import place

def run(cases, seed):
    for n in range(cases):
        place(n % 20)
'''
TESTS = """Feature: orders

  Background:
    Given an order of 3 items

  @box:save
  Scenario: a small order is saved
    When the customer places it
    Then "Big order?" takes "no"
    And "Save order" ran
    And the total is 30

  Scenario: a big order goes to review
    Given an order of 50 items
    When the customer places it
    Then "Big order?" takes "yes"
    And "Save order" did not run
"""


@pytest.fixture
def project(tmp_path: Path) -> Project:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="orders")
    p.save_draft("orders", DESIGN)
    for rel, text in {"src/__init__.py": "", "src/orders.py": CODE, "checks/rules.py": RULES,
                      "checks/steps.py": STEPS, "checks/harness.py": HARNESS}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    return p


def test_parse_feature_with_background_tags_and_and():
    scenarios = parse_feature(TESTS, "t.feature")
    assert [s.name for s in scenarios] == ["a small order is saved", "a big order goes to review"]
    assert scenarios[0].tags == ["box:save"] and scenarios[0].boxes == ["save"]
    assert [(s.keyword, s.text) for s in scenarios[0].steps][:2] == [("Given", "an order of 3 items"), ("When", "the customer places it")]
    assert scenarios[0].steps[-1].keyword == "Then"  # "And" takes the keyword before it


def test_run_checks_design_steps_on_recorded_runs(project: Project):
    file = project.test_save(TESTS, level="kept", name="orders")
    results = {r["name"]: r for r in project.test_run()}
    assert all(r["status"] == "passed" for r in results.values()), results
    small = results["a small order is saved"]
    assert [p["label"] for p in small["path"] if not p["root"]] == ["Price items", "Big order?", "Save order"]
    assert any(r["rule"] == "stores the total it was given" and r["outcome"] == "held" for r in small["rules"])
    assert file.startswith("scenarios/")


def test_failures_say_why(project: Project):
    project.test_save("""Scenario: wrong arrow
  Given an order of 3 items
  When the customer places it
  Then "Big order?" takes "yes"

Scenario: nothing defines this
  Given a customer with a coupon
  When the customer places it

Scenario: the system raises and nobody expected it
  Given an order of -1 items
  When the customer places it

Scenario: the system raises and the test says so
  Given an order of -1 items
  When the customer places it
  Then it fails with "negative"
""", level="scratch", name="failures")
    results = {r["name"]: r for r in project.test_run()}
    assert results["wrong arrow"]["status"] == "failed" and "took 'no', not 'yes'" in results["wrong arrow"]["message"]
    assert results["nothing defines this"]["status"] == "undefined"
    assert results["the system raises and nobody expected it"]["status"] == "failed"
    assert results["the system raises and the test says so"]["status"] == "passed"
    brief = project.test_brief().read_text()
    assert "Given a customer with a coupon" in brief


def test_exploration_finds_behavior_nobody_decided(project: Project):
    project.test_save("""@what-if
Scenario: a big order
  Given an order of 50 items
  When the customer places it
  Then show what happens

@what-if
Scenario: a small order
  Given an order of 2 items
  When the customer places it
  Then show what happens
""", level="scratch", name="explore")
    results = {r["name"]: r for r in project.test_run()}
    big = results["a big order"]["undecided"]
    assert big and "Send to review" in big["summary"]  # no rule covers review
    assert results["a small order"]["undecided"] is None  # the save rule applied
    test = next(t for t in project.tests() if t["name"] == "a big order")
    kept = project.test_resolve(test["id"], "keep")
    text = (project.root / kept["file"]).read_text()
    assert '"Big order?" takes "yes"' in text and "show what happens" not in text and "@stated" in text
    assert next(r for r in project.test_run() if r["name"] == "a big order")["status"] == "passed"


def test_three_ways_to_keep_and_the_gate_into_the_compiler(project: Project):
    project.test_save(TESTS, level="scratch", name="orders")
    small = next(t for t in project.tests() if t["name"] == "a small order is saved")
    assert small["level"] == "scratch" and small["file"].startswith(".espalier/scratch/")
    kept = project.test_keep(small["id"])
    assert kept["file"].startswith("scenarios/")
    moved = project.test_promote(kept["id"])
    assert moved["moved"] and moved["destination"] == "design/orders.feature"
    assert next(t for t in project.tests() if t["name"] == "a small order is saved")["level"] == "compiler"
    with pytest.raises(WorkspaceError, match="part of the design"):
        project.test_delete(next(t for t in project.tests() if t["level"] == "compiler")["id"])
    assert project.check("orders")["passed"]  # the compiler test runs with the check
    project.root.joinpath("design/orders.feature").write_text(
        project.root.joinpath("design/orders.feature").read_text().replace("the total is 30", "the total is 31"))
    failed = project.check("orders")
    assert not failed["passed"] and any("scenario “a small order is saved” failed" in p for p in failed["problems"])

    project.test_save("@real\nScenario: against the real database\n  Given an order of 3 items\n  When the customer places it\n",
                      level="kept", name="real")
    real = next(t for t in project.tests() if t["name"] == "against the real database")
    refused = project.test_promote(real["id"])
    assert not refused["moved"] and "real services" in refused["message"]


def test_a_test_knows_when_its_box_changed(project: Project):
    project.test_save(TESTS, level="kept", name="orders")
    project.test_run()
    assert not any(t["stale"] for t in project.tests())
    project.edit("orders", "add_rule", step="save", text="never stores a negative total")
    stale = {t["name"]: t["stale"] for t in project.tests()}
    assert stale["a small order is saved"] == ["orders.save"] and stale["a big order goes to review"] == []


def test_a_scenario_can_say_a_failure_is_expected_in_plain_words(tmp_path):
    from espalier.scenarios import parse_feature, run_scenario, take_steps
    text = ("Feature: f\n\n  Scenario: bad input is rejected\n    Given nothing\n    When it runs\n    Then it is rejected\n"
            "\n  Scenario: it raises\n    Given nothing\n    When it runs\n    Then it raises ValueError\n"
            "\n  Scenario: reported\n    Given nothing\n    When it runs\n    Then it is reported as an invalid thing\n")
    from espalier.scenarios import given, when
    @given("nothing")
    def nothing(ctx):
        return None
    @when("it runs")
    def runs(ctx):
        raise ValueError("invalid thing")
    steps = take_steps()
    for sc in parse_feature(text):
        result = run_scenario(sc, steps, {})
        assert result["status"] == "passed", (sc.name, result)


def test_quoted_step_values_may_hold_escaped_quotes_and_newlines():
    from espalier.scenarios import StepDef
    step = StepDef("Given", "the text {t}", lambda ctx, t: None)
    assert step.match('the text "say \\"hi\\"\\nnow"') == {"t": 'say "hi"\nnow'}
    assert step.match('the text plain') == {"t": "plain"}


def test_scaffold_writes_a_starter_steps_file_and_quote_safe_rules(tmp_path):
    root = tmp_path / "p"
    p = Project.init(root, flow="ask")
    (root / "design" / "ask.mmd").write_text('%% flow: ask\n%% rule a: Say "hello" with a \\ in it.\nflowchart LR\n    a[Say hello] --> b[Done]\n')
    (root / "design" / "ask.feature").write_text(
        'Feature: ask\n\n  Scenario: x\n    Given a bill of 20\n    When it is processed\n    Then "Done" ran\n    And the total is 23\n')
    written = Project(root).scaffold()
    assert any(w.startswith("step definition stub: Given a bill of 20") for w in written)
    assert not any("Done" in w and w.startswith("step definition stub") for w in written)  # built-in phrase
    import ast
    ast.parse((root / "checks" / "rules.py").read_text())   # quotes and backslashes in rule text don't break the file
    ast.parse((root / "checks" / "steps.py").read_text())
    again = Project(root).scaffold()
    assert not any(w.startswith("step definition stub") for w in again)  # idempotent
