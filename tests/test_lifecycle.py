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
    assert p.lifecycle()["next"]["action"] == "describe"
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
