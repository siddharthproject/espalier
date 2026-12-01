"""The lifecycle: where a project stands and the one next step, read from the project itself."""
import json
import subprocess

import pytest

from espalier.workspace import Project


@pytest.fixture(autouse=True)
def _agent_unknown(monkeypatch):
    """These tests are about the project, not about whether Claude Code is signed in on this machine."""
    monkeypatch.setattr(Project, "agent_status", lambda self: {"ok": None})


def _new(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return Project.init(tmp_path, flow="bill")


def test_an_empty_project_asks_for_a_description_or_steps_when_no_model(tmp_path):
    p = _new(tmp_path)
    assert p.lifecycle()["next"]["action"] == "talk"
    (p.state / "model.json").write_text(json.dumps({"ok": False}))
    step = p.lifecycle()["next"]
    assert step["action"] == "draw" and "add-step" in step["cli"]


def test_from_steps_to_stubs_to_code_to_a_version_and_back(tmp_path):
    p = _new(tmp_path)
    (p.state / "model.json").write_text(json.dumps({"ok": False}))
    p.save_draft("bill", "%% flow: bill\nflowchart LR\n    add_tip[Add tip] --> split[Split shares]\n")
    assert p.lifecycle()["next"]["action"] == "scaffold"            # no model: write the code yourself
    p.scaffold()
    assert p.lifecycle()["next"]["label"] == "Fill in the code"
    (tmp_path / "src" / "bill.py").write_text(
        'from espalier import node\n\n@node("bill")\ndef bill(t, n):\n    return split(add_tip(t), n)\n\n'
        '@node("bill.add_tip")\ndef add_tip(t):\n    return t * 1.1\n\n@node("bill.split")\ndef split(t, n):\n    return t / n\n')
    (tmp_path / "checks" / "harness.py").write_text(
        "def run(cases, seed):\n    from src.bill import bill\n    for n in range(1, cases):\n        bill(n * 10, n % 5 + 1)\n")
    assert p.lifecycle()["next"]["action"] == "compile"
    assert p.check("bill")["passed"]
    assert p.lifecycle()["next"]["action"] == "approve"
    p.approve(via="unattended")
    assert p.lifecycle()["next"]["stage"] == "done"
    (tmp_path / "src" / "bill.py").write_text((tmp_path / "src" / "bill.py").read_text().replace("1.1", "1.15"))
    assert p.lifecycle()["next"]["action"] == "compile"               # the code changed: compile again
    p.check("bill")
    assert p.lifecycle()["next"]["action"] == "approve"               # ...and record it


def test_steps_can_be_named_by_their_label(tmp_path):
    p = _new(tmp_path)
    p.save_draft("bill", "%% flow: bill\nflowchart LR\n    add_tip[Add tip]\n")
    p.edit("bill", "add_rule", step="Add tip", text="never negative")
    assert "%% rule add_tip: never negative" in p.draft_text("bill")


def test_an_agent_that_isnt_connected_is_the_first_step(tmp_path, monkeypatch):
    p = _new(tmp_path)
    monkeypatch.setattr(Project, "agent_status", lambda self: {"ok": False, "why": "Claude Code isn't signed in",
                                                                "login": "claude auth login"})
    step = p.lifecycle()["next"]
    assert step["action"] == "connect" and step["cli"] == "claude auth login"


def test_an_api_key_is_kept_outside_the_project_and_private(tmp_path, monkeypatch):
    import os
    import stat
    from espalier import credentials
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    credentials.save("anthropic", "sk-ant-" + "x" * 40)
    assert stat.S_IMODE(os.stat(credentials.path()).st_mode) == 0o600
    assert os.environ["ANTHROPIC_API_KEY"].startswith("sk-ant-")
    assert credentials.connected()["anthropic"].endswith("xxxx") and "…" in credentials.connected()["anthropic"]
    with pytest.raises(ValueError):
        credentials.save("anthropic", "not a key")


def test_the_hook_commands_accept_every_stage_an_agent_runs_in(tmp_path):
    """The hooks are real commands: a stage they don't accept would crash, and a crashed hook blocks the agent."""
    import subprocess
    import sys
    p = _new(tmp_path)
    for stage in ("plan", "build", "verify", "design"):
        done = subprocess.run([sys.executable, "-m", "espalier", "guard", "--stage", stage, "--root", str(tmp_path)],
                              input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "design/bill.mmd"}}),
                              capture_output=True, text=True)
        assert done.returncode == 0, (stage, done.stderr)


def test_a_design_turn_cannot_end_on_a_broken_design(tmp_path):
    p = _new(tmp_path)
    assert p.design_format_problems() == []
    (tmp_path / "design" / "bill.mmd").write_text("this is not a design\n")
    assert any("isn't a valid design" in x for x in p.design_format_problems())
    (tmp_path / "design" / "bill.mmd").write_text("%% flow: bill\nflowchart LR\n    a[A]\n")
    (tmp_path / "design" / "bill.feature").write_text("just words\n")
    assert any("bill.feature" in x for x in p.design_format_problems())


def test_building_starts_from_the_skeleton_espalier_writes(tmp_path):
    p = _new(tmp_path)
    p.save_draft("bill", "%% flow: bill\nflowchart LR\n    add_tip[Add tip] --> split[Split shares]\n")
    talk = p.conversation("build", agent="claude")
    code = (tmp_path / "src" / "bill.py").read_text()
    assert '@node("bill.add_tip")' in code and '@node("bill.split")' in code   # written before any agent runs
    assert "--settings" in talk["command"] and "Fill in the bodies" in talk["prompt"]
    settings = json.loads((tmp_path / ".espalier" / "chat" / "build-settings.json").read_text())
    assert "--stage auto" in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]   # the stage is read from the project
    assert p.build_state().status == "waiting_for_agent"                                 # ...and a build conversation starts the build


def test_when_the_agent_stops_during_a_build_the_project_is_compiled_as_the_build(tmp_path, monkeypatch):
    """The Stop hook: a pass records the build as ready; a failure goes back to the agent, not silently ignored."""
    import io
    import sys
    from espalier import connect
    p = _new(tmp_path)
    p.save_draft("bill", "%% flow: bill\nflowchart LR\n    add_tip[Add tip]\n")
    p.start_build("handoff")
    import uuid  # the retry counter lives in the temp folder, keyed by session id: use a fresh one
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": uuid.uuid4().hex})))
    assert connect.run_stop_check("build", tmp_path) == 2          # no code yet: the agent is sent back to work
    assert p.build_state().status == "failed"


def test_a_design_conversation_defaults_the_stage_to_design_unless_a_build_is_running(tmp_path, monkeypatch):
    p = _new(tmp_path)
    monkeypatch.setenv("ESP_DEFAULT_STAGE", "design")
    from espalier.agents.guard import guard
    free = guard({"tool_name": "Write", "tool_input": {"file_path": "src/app.py", "content": "x"}}, stage="auto", root=str(tmp_path))
    assert free.allow and free.stage == "design"          # designing is free: prototypes, code, whatever helps
    state = guard({"tool_name": "Write", "tool_input": {"file_path": ".espalier/build/state.json", "content": "x"}}, stage="auto", root=str(tmp_path))
    assert not state.allow                                   # Espalier's own state is the one thing it can't touch
    p.save_draft("bill", "%% flow: bill\nflowchart LR\n    a[A]\n")
    p.start_build("handoff")
    allowed = guard({"tool_name": "Write", "tool_input": {"file_path": "src/app.py", "content": "x"}}, stage="auto", root=str(tmp_path))
    assert allowed.allow and allowed.stage == "build"


def test_a_flow_renamed_inside_its_file_is_flagged_for_the_agent_to_fix(tmp_path):
    p = _new(tmp_path)
    p.save_draft("bill", "%% flow: bill\nflowchart LR\n    a[A]\n")
    assert p.design_format_problems() == []
    (tmp_path / "design" / "bill.mmd").write_text("%% flow: memorize\nflowchart LR\n    a[A]\n")
    problems = p.design_format_problems()
    assert any("says `%% flow: memorize` but the file is for the flow `bill`" in x for x in problems)


def test_scenario_origin_tags_survive_parsing():
    from espalier.scenarios import parse_feature
    text = "Feature: f\n\n  @stated\n  Scenario: a\n    Given x\n    Then it succeeds\n\n  @assumed\n  Scenario: b\n    Given y\n    Then it succeeds\n"
    got = {s.name: s.tags for s in parse_feature(text, "f.feature")}
    assert got == {"a": ["stated"], "b": ["assumed"]}
