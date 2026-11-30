"""Layers: a box's inner layer is annotated, checked and rolled up like the outer design; planning fills it."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from semantic_os import annotate, node, override
from semantic_os.workspace import Project, WorkspaceError

TOP = """%% flow: orders
%% rule price: price is ten per item
flowchart LR
    price[Price items] --> save[Save order]
"""
LAYER = """%% flow: orders.save
%% origin: filled
%% decision: storage = in-memory dict (filled)
%% rule write: stores the total it was given
flowchart LR
    validate[Validate total] --> write[Write record]
"""
CODE = '''from semantic_os import node

DB = {{}}

@node("orders")
def place(n):
    return save(price(n))

@node("orders.price")
def price(n):
    return n * 10

@node("orders.save")
def save(total):
    validate(total)
{glue}    return write(total)

@node("orders.save.validate")
def validate(total):
    if total < 0:
        raise ValueError("negative")
    return True

{write_marker}
def write(total):
{write_body}    return {{"total": total}}
'''
RULES = '''from semantic_os import rule

@rule("orders.price", "price is ten per item")
def ten(ctx):
    return None if ctx.output == ctx.inputs["n"] * 10 else "wrong price"

@rule("orders.save.write", "stores the total it was given")
def stores(ctx):
    if ctx.failed:
        return None
    return None if ctx.output == {"total": ctx.inputs["total"]} else "stored something else"
'''
HARNESS = '''import random
from semantic_os import override
from src.orders import place

def run(cases, seed):
    rng = random.Random(seed)
    for _ in range(cases):
        place(rng.randint(1, 5))
    with override("orders.save.write", raises=IOError("disk full")):  # reach the failure path on purpose
        try:
            place(1)
        except IOError:
            pass
'''


@pytest.fixture
def project(tmp_path: Path) -> Project:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)
    p = Project.init(tmp_path, flow="orders")
    p.save_draft("orders", TOP)
    return p


def _write(p: Project, layer: bool = True, glue: str = "", write_marker: str = '@node("orders.save.write")',
           write_body: str = "") -> None:
    if layer:
        p.design_path("orders.save").parent.mkdir(parents=True, exist_ok=True)
        p.design_path("orders.save").write_text(LAYER)
    (p.root / "src").mkdir(exist_ok=True)
    (p.root / "src" / "orders.py").write_text(CODE.format(glue=glue, write_marker=write_marker, write_body=write_body))
    (p.root / "checks").mkdir(exist_ok=True)
    (p.root / "checks" / "rules.py").write_text(RULES)
    (p.root / "checks" / "harness.py").write_text(HARNESS)


def test_inner_layer_is_checked_like_the_flow(project: Project):
    _write(project)
    assert project.layers("orders") == ["orders.save"]
    result = project.check("orders")
    assert result["passed"], result["problems"]
    inner = result["layers"]["orders.save"]
    assert inner["passed"] and inner["origins"] == {"validate": "filled", "write": "filled"}
    write = next(n for n in inner["nodes"] if n["id"] == "orders.save.write")
    assert write["verdict"] == "tested"
    assert write["rules"][0]["checked"] == 100  # the overridden run is skipped by the box's own rule
    save = next(n for n in result["nodes"] if n["id"] == "orders.save")
    assert save["inner"] == "orders.save" and any("inner layer (2 steps: 2 filled)" in x for x in save["notes"])
    assert (project.state / "receipts" / "orders" / "layer-orders.save.html").exists()


def test_inner_failure_rolls_up_to_your_box(project: Project):
    _write(project, write_marker="")  # the agent forgot to annotate an inner step
    result = project.check("orders")
    assert not result["passed"]
    save = next(n for n in result["nodes"] if n["id"] == "orders.save")
    assert save["verdict"] == "failed" and "inside, " in save["problems"][0]
    assert any('[inner layer orders.save] Write record (orders.save.write): no code is annotated @node("orders.save.write")' in p
               for p in result["problems"])


def test_io_inside_a_box_but_outside_its_inner_steps_fails(project: Project):
    _write(project, glue='    print("saving", total)\n')
    result = project.check("orders")
    inner = result["layers"]["orders.save"]
    assert not inner["passed"]
    assert any("I/O outside any step: `print`" in p for p in inner["problems"])


def test_undeclared_decision_is_a_problem(project: Project):
    _write(project, write_body='    import sqlite3\n    sqlite3.connect(":memory:")\n')
    result = project.check("orders")
    assert any("uses `sqlite3` (storage" in p and "undeclared decision" in p for p in result["problems"])
    project.design_path("orders.save").write_text(LAYER.replace("storage = in-memory dict", "storage = sqlite3 in memory"))
    assert not any("undeclared" in p for p in project.check("orders")["problems"])
    _write(project, write_body='    requests = []\n    requests.append(total)\n')  # a list named like a library
    project.design_path("orders.save").write_text(LAYER)
    assert not any("undeclared" in p for p in project.check("orders")["problems"])
    assert not any("undeclared" in p for p in project.check("orders")["problems"])


def test_annotations_under_a_layer_are_not_undeclared_at_the_top(project: Project):
    _write(project, layer=False)  # code has inner steps, but no inner layer declares them
    result = project.check("orders")
    assert any("Validate total" not in p and "orders.save.validate" in p and "not in the design" in p
               for p in result["problems"])


def test_override_replaces_a_box_and_marks_the_run():
    @node("t")
    def outer(x):
        return inner(x) + 1

    @node("t.inner")
    def inner(x):
        return x

    recorder = annotate.start_recording()
    with override("t.inner", returns=41, when=lambda x: x == 0) as o:
        assert outer(0) == 42 and outer(5) == 6
    annotate.stop_recording()
    assert o.calls == 1
    assert [s.overridden for s in recorder.spans if s.node_id == "t.inner"] == [True, False]


PLANNED_LAYER = """%% flow: orders.save
%% origin: filled
%% stated: write
%% decision: storage = in-memory dict (stated)
%% decision write: on a failed write = raise to the caller (open) options: raise to the caller | retry once
flowchart LR
    validate[Validate total] --> write[Write record]
"""


def test_plan_handoff_enforces_who_decided_what(project: Project):
    state = project.start_plan("mixed", agent="handoff")
    assert state["status"] == "waiting_for_agent"
    assert "Do not write code" in (project.state / "plan" / "brief.md").read_text()
    # the "agent" writes a layer, claims things are stated, and edits the user's own layer
    project.design_path("orders.save").parent.mkdir(parents=True, exist_ok=True)
    project.design_path("orders.save").write_text(PLANNED_LAYER)
    project.design_path("orders").write_text(TOP.replace("Save order", "Persist order") +
                                             "%% decision save: idempotency = by order id (filled)\n")
    state = project.finish_plan()
    assert state["status"] == "ready"
    assert any("changed your own layer" in n for n in state["notes"])
    assert any("only you state things" in n for n in state["notes"])
    top = project.draft("orders")
    assert top.labels["save"] == "Save order" and top.decisions[0].topic == "idempotency"  # steps restored, decision kept
    layer = project.draft("orders.save")
    assert layer.decisions[0].origin == "filled" and layer.step_origin("write") == "filled"
    questions = project.questions()
    assert [q["topic"] for q in questions] == ["on a failed write"]
    with pytest.raises(WorkspaceError, match="open question"):
        project.start_build("handoff")
    answered = project.answer("1", choice="2")
    assert answered["choice"] == "retry once" and answered["origin"] == "stated"
    assert project.questions() == []
    kept = project.keep("storage")
    assert kept["origin"] == "stated"
    assert any("Decide for 'Write record': on a failed write = retry once (stated by you)" in c
               for c in project.pending()["orders.save"])
    assert project.start_build("handoff").status == "waiting_for_agent"
    brief = (project.state / "build" / "brief.md").read_text()
    assert "### Inner layer `orders.save`" in brief and "on a failed write on Write record: retry once (stated)" in brief


def test_auto_plan_turns_questions_into_assumptions_and_ask_plan_asks_everything(project: Project):
    project.start_plan("auto", agent="handoff")
    project.design_path("orders.save").parent.mkdir(parents=True, exist_ok=True)
    project.design_path("orders.save").write_text(PLANNED_LAYER)
    project.finish_plan()
    layer = project.draft("orders.save")
    assert [(d.topic, d.origin, d.choice) for d in layer.decisions] == [
        ("storage", "filled", "in-memory dict"), ("on a failed write", "assumed", "raise to the caller")]
    assert project.questions() == []

    project.design_path("orders.save").unlink()
    project.start_plan("ask", agent="handoff")
    project.design_path("orders.save").write_text(PLANNED_LAYER.replace("(open)", "(filled)"))
    project.finish_plan()
    assert {q["topic"] for q in project.questions()} == {"storage", "on a failed write"}


def test_user_states_a_lower_level_decision(project: Project):
    result = project.decide("orders", "storage", "Postgres, table orders(id, total)", step="save")
    assert result["origin"] == "stated"
    assert project.draft("orders").decisions_for("save")[0].choice.startswith("Postgres")
    assert "Decide for 'Save order': storage = Postgres, table orders(id, total) (stated by you)" in project.changes("orders")
