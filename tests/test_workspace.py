"""Workspace: draft vs built, compose edits, hand-off builds, versions and rollback."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from espalier.design import diff_designs, parse_design, render_mermaid
from espalier.workspace import Project, WorkspaceError

CODE = '''from espalier import node

@node("orders")
def place(n):
    total = price(n)
    return save(total)

@node("orders.price")
def price(n):
    return n * 10

@node("orders.save")
def save(total):
    return {"total": total}
'''
RULES = '''from espalier import rule

@rule("orders.price", "price is ten per item")
def ten(ctx):
    return None if ctx.span.output == ctx.span.inputs["n"] * 10 else "wrong price"
'''
HARNESS = '''import random
from src.orders import place

def run(cases, seed):
    rng = random.Random(seed)
    for _ in range(cases):
        place(rng.randint(1, 5))
'''


@pytest.fixture
def project(tmp_path: Path) -> Project:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)
    return Project.init(tmp_path, flow="orders")


def _design_orders(p: Project) -> None:
    p.edit("orders", "add_step", label="Price items", id="price")
    p.edit("orders", "add_step", label="Save order", id="save", after="price")
    p.edit("orders", "add_rule", step="price", text="price is ten per item")


def _write_code(p: Project) -> None:
    (p.root / "src").mkdir(exist_ok=True)
    (p.root / "src" / "orders.py").write_text(CODE)
    (p.root / "checks").mkdir(exist_ok=True)
    (p.root / "checks" / "rules.py").write_text(RULES)
    (p.root / "checks" / "harness.py").write_text(HARNESS)


def test_round_trip_keeps_rules_directives_and_labels():
    text = (
        "%% flow: f\n%% nondeterministic: b\n%% rule b: is fast\n%% rule: ends\n"
        "flowchart LR\n  a[Start] -->|go| b{Decide} --> c([End])\n"
    )
    design = parse_design(text)
    again = parse_design(render_mermaid(design))
    assert again.labels == design.labels and again.edges == design.edges
    assert again.edge_labels == {("a", "b"): "go"}
    assert [(r.step, r.text) for r in again.rules] == [("b", "is fast"), (None, "ends")]
    assert again.directive_list("nondeterministic") == ["b"] and again.shapes["b"] == "{"
    assert diff_designs(design, again).empty


def test_compose_edits_and_undo(project: Project):
    assert project.draft("orders").labels == {}  # a new flow starts empty
    project.edit("orders", "add_step", label="Start")
    project.edit("orders", "add_step", label="Charge card", after="start")
    project.edit("orders", "add_step", label="Ship", after="start")  # inserted between start and charge
    design = project.draft("orders")
    assert ("start", "ship") in design.edges and ("ship", "charge_card") in design.edges
    assert ("start", "charge_card") not in design.edges
    project.edit("orders", "remove_step", step="Ship")  # by label; neighbors reconnect
    assert ("start", "charge_card") in project.draft("orders").edges
    assert project.undo("orders") == "remove ship"
    assert "ship" in project.draft("orders").labels
    with pytest.raises(WorkspaceError):
        project.edit("orders", "connect", **{"from": "start", "to": "nowhere"})


def test_decision_gets_branches_not_insertions(project: Project):
    project.edit("orders", "add_step", label="Start")
    project.edit("orders", "add_step", label="Approved?", after="start", decision=True)
    project.edit("orders", "add_step", label="Ship", after="approved")
    project.edit("orders", "add_step", label="Refund", after="approved")
    edges = project.draft("orders").edges
    assert {("approved", "ship"), ("approved", "refund")} <= edges


def test_handoff_build_records_version_and_rollback_restores(project: Project):
    _design_orders(project)
    assert project.pending()
    state = project.start_build("handoff")
    assert state.status == "waiting_for_agent"
    assert "price is ten per item" in (project.state / "build" / "brief.md").read_text()

    assert project.finish_build().status == "failed"  # only Espalier's skeleton so far: nothing filled in or run
    assert '@node("orders.price")' in (project.root / "src" / "orders.py").read_text()  # the skeleton came first
    assert "nothing was verified" in (project.state / "build" / "problems.md").read_text()

    _write_code(project)
    state = project.finish_build()
    assert state.status == "ready" and "src/orders.py" in state.files
    assert project.versions() == []  # nothing is recorded until someone approves
    v1 = project.approve(note="first cut", approver="Reviewer <r@example.com>")
    assert v1.number == 1 and v1.approved_by.startswith("Reviewer") and not project.pending()
    message = subprocess.run(["git", "-C", str(project.root), "log", "-1", "--format=%B"], capture_output=True, text=True).stdout
    assert "Approved-by: Reviewer <r@example.com>" in message and "Espalier-Version: 1" in message
    assert (project.state / "versions" / "0001" / "orders" / "receipt.html").exists()

    # v2: a design change plus its code
    project.edit("orders", "add_rule", step="save", text="saves the total")
    project.start_build("handoff")
    assert project.finish_build().status == "failed"  # rule not implemented
    (project.root / "checks" / "rules.py").write_text(RULES + '''
@rule("orders.save", "saves the total")
def saved(ctx):
    return None if ctx.span.output == {"total": ctx.span.inputs["total"]} else "not saved"
''')
    assert project.finish_build().status == "ready"
    assert project.approve().number == 2

    v3 = project.rollback(1)
    assert v3.rollback_of == 1 and v3.number == 3
    assert "saves the total" not in project.draft_text("orders")
    assert "orders.save" not in (project.root / "checks" / "rules.py").read_text()
    log = subprocess.run(["git", "-C", str(project.root), "log", "--format=%s"], capture_output=True, text=True).stdout
    assert log.splitlines()[:3] == ["Roll back to version 1", "Build version 2", "Build version 1"]


def test_unrelated_changes_need_opt_in_at_approval(project: Project):
    _design_orders(project)
    _write_code(project)
    project.start_build("handoff")
    project.finish_build()
    project.approve()
    (project.root / "notes.txt").write_text("my own work")
    project.edit("orders", "add_rule", text="always returns a total")
    with pytest.raises(WorkspaceError, match="unbuilt"):
        project.rollback(1)
    state = project.start_build("handoff")  # starting is allowed; the file is recorded, not mixed in silently
    assert state.preexisting == ["notes.txt"]
    (project.root / "checks" / "rules.py").write_text(RULES + '''
@rule("orders", "always returns a total")
def total(ctx):
    return None if "total" in ctx.output else "no total"
''')
    state = project.finish_build()
    assert state.status == "ready"
    review = state.review
    assert review["other_files"] == ["notes.txt"] and review["preexisting"] == ["notes.txt"]
    assert "always returns a total" in review["checks_diff"]["checks/rules.py"]
    assert not review["code_and_checks_changed"]  # only the checks changed, not src/
    with pytest.raises(WorkspaceError, match="notes.txt"):
        project.approve()
    version = project.approve(include_other=True, via="studio")
    assert "notes.txt" in version.files and version.approved_via == "studio"
    assert version.summary == ["orders: Add rule: always returns a total"]


def test_secret_in_file_contents_is_refused(project: Project):
    _design_orders(project)
    _write_code(project)
    project.start_build("handoff")
    (project.root / "src" / "settings.yaml").write_text("db: postgres://admin:" + "hunter2@db.internal/app\n")
    state = project.finish_build()
    assert state.status == "failed" and "src/settings.yaml (it contains a URL with a password)" in state.message


def test_failed_attempts_are_kept_with_the_version(project: Project):
    _design_orders(project)
    project.start_build("handoff")
    assert project.finish_build().status == "failed"  # no code yet
    _write_code(project)
    assert project.finish_build().status == "ready"
    version = project.approve()
    assert version.attempts == 1
    frozen = project.state / "versions" / "0001"
    assert "Attempt 1 failed" in (frozen / "build-attempts.md").read_text()
    message = subprocess.run(["git", "-C", str(project.root), "log", "-1", "--format=%B"], capture_output=True, text=True).stdout
    assert "Failed-attempts: 1" in message and "Approved-via: terminal" in message


def test_check_without_a_build_and_secrets_are_refused(project: Project):
    _design_orders(project)
    with pytest.raises(WorkspaceError, match="no build is in progress"):
        project.finish_build()
    _write_code(project)
    project.start_build("handoff")
    (project.root / ".env.local").write_text("KEY=fake")
    state = project.finish_build()
    assert state.status == "failed" and ".env.local" in state.message
    with pytest.raises(WorkspaceError, match="nothing compiled to record yet|look like they contain secrets"):
        project.approve()
    project.check(project.flows()[0])  # even when it compiles without an agent build, a secret is never recorded
    if (project.last_check(project.flows()[0]) or {}).get("passed"):
        with pytest.raises(WorkspaceError, match="look like they contain secrets"):
            project.approve()


def test_files_changed_after_check_are_compiled_again_before_approving(project: Project):
    _design_orders(project)
    _write_code(project)
    project.start_build("handoff")
    assert project.finish_build().status == "ready"
    (project.root / "src" / "extra.py").write_text("x = 1\n")  # e.g. the agent answered a question and wrote a file
    version = project.approve()  # compiles again, sees it still compiles, records it with the new file
    assert "src/extra.py" in version.files


def test_a_change_that_breaks_the_compile_still_blocks_approval(project: Project):
    _design_orders(project)
    _write_code(project)
    project.start_build("handoff")
    assert project.finish_build().status == "ready"
    (project.root / "src" / "orders.py").write_text("raise RuntimeError('broken')\n")  # the code no longer works
    with pytest.raises(WorkspaceError, match="changed after it compiled"):
        project.approve()


def test_rollback_refuses_when_old_version_now_fails_and_leaves_tree_alone(project: Project):
    _design_orders(project)
    _write_code(project)
    project.start_build("handoff")
    project.finish_build()
    project.approve()
    project.edit("orders", "add_rule", step="save", text="saves the total")
    project.start_build("handoff")
    (project.root / "checks" / "rules.py").write_text(RULES + '''
@rule("orders.save", "saves the total")
def saved(ctx):
    return None if ctx.output == {"total": ctx.inputs["total"]} else "not saved"
''')
    project.finish_build()
    project.approve()
    # break the checker's environment so every check of the old version fails
    project._reload_config = lambda: None  # keep this in-memory override: rolling back restores espalier.json too
    project.config["python"] = "/usr/bin/false"
    before = (project.root / "checks" / "rules.py").read_text()
    with pytest.raises(WorkspaceError, match="Nothing was changed"):
        project.rollback(1)
    assert (project.root / "checks" / "rules.py").read_text() == before
    assert len(project.versions()) == 2


def test_rollback_reports_commits_made_outside(project: Project):
    _design_orders(project)
    _write_code(project)
    project.start_build("handoff")
    project.finish_build()
    project.approve()
    (project.root / "README.md").write_text("hello\n")
    subprocess.run(["git", "-C", str(project.root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(project.root), "commit", "-q", "-m", "Add readme"], check=True)
    project.edit("orders", "add_rule", text="always returns a total")
    project.start_build("handoff")
    (project.root / "checks" / "rules.py").write_text(RULES + '''
@rule("orders", "always returns a total")
def total(ctx):
    return None if "total" in ctx.output else "no total"
''')
    project.finish_build()
    project.approve()
    assert [line.split(" ", 1)[1] for line in project.foreign_commits(1)] == ["Add readme"]
    version = project.rollback(1)
    assert "Add readme" in version.summary[1] and not (project.root / "README.md").exists()


def test_rename_id_rewrites_code_and_rules(project: Project):
    _design_orders(project)
    _write_code(project)
    project.edit("orders", "rename_id", step="price", new_id="price_items")
    assert "rename" in project.last_edit_note and "src/orders.py" in project.last_edit_note
    assert '@node("orders.price_items")' in (project.root / "src" / "orders.py").read_text()
    assert '@rule("orders.price_items"' in (project.root / "checks" / "rules.py").read_text()
    design = project.draft("orders")
    assert ("price_items", "save") in design.edges and design.rules[0].step == "price_items"


def test_ambiguous_after_asks_and_branch_or_before_resolve_it(project: Project):
    project.edit("orders", "add_step", label="Start")
    project.edit("orders", "add_step", label="A", after="start")
    project.edit("orders", "add_step", label="B", after="start", branch=True)
    assert project.last_edit_note.endswith("(added as a new branch from 'Start' (you asked for a branch); label the arrow with `esp label`)")
    with pytest.raises(WorkspaceError, match="unclear where 'C' goes"):
        project.edit("orders", "add_step", label="C", after="start")
    project.edit("orders", "add_step", label="C", after="start", before="a")
    edges = project.draft("orders").edges
    assert {("start", "c"), ("c", "a"), ("start", "b")} <= edges and ("start", "a") not in edges
    project.edit("orders", "add_step", label="D", after="a")
    assert "inserted" not in project.last_edit_note  # A had no successor: just appended


def test_check_helpers_and_the_generated_brief_are_not_flagged_as_other_files(project: Project):
    _design_orders(project)
    _write_code(project)
    (project.root / "checks" / "fakes.py").write_text("FAKE = 1\n")
    brief = project.brief_path(); brief.parent.mkdir(parents=True, exist_ok=True); brief.write_text("# brief\n")
    (project.root / "notes" / "ideas.md").write_text("mine\n")
    review = project._review(project._changed_files(), [])
    assert review["other_files"] == ["notes/ideas.md"]


def test_box_positions_are_studio_only_and_never_committed(project: Project):
    _design_orders(project)
    project.set_layout("orders", {"save": [12.5, -3], "bad": "x"})
    assert project.studio_data()["layout"]["orders"] == {"save": [12.5, -3.0]}
    assert project.snapshot()["studio"]["layout"]["orders"]["save"] == [12.5, -3.0]
    assert not any(f.startswith(".espalier") for f in project._changed_files())  # hidden state, not part of a version
    assert "studio" not in (project.design_path("orders").read_text())


def test_a_step_with_code_is_marked_even_without_a_saved_version_or_compile(project: Project):
    _design_orders(project)
    _write_code(project)
    entry = project._design_entry("orders", None)
    assert all(s["has_code"] for s in entry["steps"]) and entry["built"] is False


def test_sync_says_what_is_due_from_the_watermarks(project: Project):
    _design_orders(project)
    s = project.sync()
    assert s["design_drift"] and not s["has_code"]                      # nothing built yet: build
    _write_code(project)
    s = project.sync()
    assert not s["design_drift"] and s["compile_drift"]                 # code with a marker for every step: built, not compiled yet
    assert project.check("orders")["passed"]
    s = project.sync()
    assert not s["design_drift"] and s["compile_fresh"] and s["compile_passed"]  # built and compiled: nothing is due
    (project.root / "src" / "orders.py").write_text(CODE + "\n# touched\n")
    s = project.sync()
    assert not s["design_drift"] and not s["compile_fresh"] and s["compile_drift"]  # the code moved: compile
    assert project.check("orders")["passed"] and project.sync()["compile_fresh"]
    project.edit("orders", "add_rule", step="save", text="saves the total")
    assert project.sync()["design_drift"] and project.sync()["design_changes"] == 1  # the design moved: build


def test_design_change_policy_stays_in_step_with_the_studio(project: Project):
    _design_orders(project)
    project.set_config(design_changes="auto")
    other = Project(project.root)  # a long-lived tool server started while the mode was auto...
    project.set_config(design_changes="ask")  # ...and the user flips it in the studio
    assert other.design_change_mode() == "ask"
    assert other.request_design_change("orders", "wall", "split step")["status"] == "pending"
    project.answer_design_request(True)
    assert project._grant_file().exists()
    project.answer_design_request(False)  # Keep after Allow takes the permission back
    assert not project._grant_file().exists()
    project._request_file().write_text("[1]")
    assert project.design_request() is None  # a corrupt request file is no request, not a crash
    project.request_design_change("orders", "a\n- forged entry", "b\nc")
    project.set_config(design_changes="auto")
    project.request_design_change("orders", "x\ny", "z")
    log = (project.state / "build" / "design-changes.md").read_text().splitlines()
    assert all(line.startswith("- ") for line in log if line)


def test_drift_sees_check_helpers_data_files_and_edits_during_a_compile(project: Project):
    _design_orders(project)
    _write_code(project)
    (project.root / "checks" / "fakes.py").write_text("X = 1\n")
    (project.root / "src" / "data.json").write_text("{}")
    assert project.check("orders")["passed"] and project.sync()["compile_fresh"]
    (project.root / "checks" / "fakes.py").write_text("X = 2\n")          # a helper beside the checks
    assert not project.sync()["compile_fresh"]
    assert project.check("orders")["passed"] and project.sync()["compile_fresh"]
    (project.root / "src" / "data.json").write_text('{"a": 1}')            # a data file the code reads
    assert not project.sync()["compile_fresh"]


def test_a_compile_killed_midway_is_recoverable_and_says_so(project: Project):
    _design_orders(project)
    _write_code(project)
    assert project.check("orders")["passed"]
    (project.state / "receipts" / "orders" / "receipt.json").unlink()      # what a kill -9 mid-compile leaves behind
    s = project.sync()
    assert not s["compile_fresh"] and s["compile_drift"]                   # Compile shows; no stuck "found problems"


def test_unsaved_ignores_notes_and_settings_and_a_compiler_that_could_not_run_is_explained(project: Project):
    _design_orders(project)
    _write_code(project)
    assert project.check("orders")["passed"]
    project.approve()
    assert not project._unsaved()
    (project.root / "notes").mkdir(exist_ok=True)
    (project.root / "notes" / "x.md").write_text("mine")
    project.set_config(auto_compile=True)
    assert not project._unsaved()                                          # notes and settings don't make Save appear
    (project.root / "src" / "orders.py").write_text("raise ImportError('no such module')\n")
    assert not project.check("orders").get("passed")
    assert project.sync()["compile_error"] or not project.sync()["compile_fresh"]


def test_compile_without_a_flow_compiles_every_flow_and_other_commands_ask(tmp_path, capsys):
    from espalier import commands
    root = tmp_path / "two"
    p = Project.init(root, flow="first")
    p.new_flow("second")
    code = commands.main(["--project", str(root), "compile"])
    out = capsys.readouterr().out
    assert "== first" in out and "== second" in out  # both flows were looked at
    assert commands.main(["--project", str(root), "rule", "must be quick"]) != 0
    assert "say which with --flow" in capsys.readouterr().err
