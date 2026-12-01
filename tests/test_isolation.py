"""Builder/tester isolation: the verifier writes the checks without seeing the code; the builder can't touch them."""
import json
import subprocess
from pathlib import Path

import pytest

from espalier.agents.guard import guard
from espalier.interface import interface_of
from espalier.workspace import Project

CODE = '''"""Shop."""
from espalier import node
LIMIT = 50000

class Order:
    total: int = 0
    def add(self, n):
        self.total += n

@node("shop.price")
def price(n: int) -> int:
    """Ten per item."""
    if n > LIMIT:
        raise ValueError
    return n * 10
'''


def _project(tmp_path: Path, stage: str, isolate: bool = True) -> Path:
    (tmp_path / "espalier.json").write_text(json.dumps({"code": "src", "rules": "checks/rules.py",
                                                        "harness": "checks/harness.py", "isolate_checks": isolate}))
    state = tmp_path / ".espalier" / stage
    state.mkdir(parents=True)
    (state / "state.json").write_text(json.dumps({"status": "running"}))
    return tmp_path


def _call(root, tool, **tool_input):
    return guard({"tool_name": tool, "tool_input": tool_input}, stage="auto", root=str(root))


def test_the_verifier_cannot_read_the_code_or_run_commands(tmp_path):
    root = _project(tmp_path, "verify")
    assert not _call(root, "Read", file_path="src/shop.py").allow
    assert not _call(root, "Grep", pattern="LIMIT").allow                       # a search of everything
    assert not _call(root, "Grep", pattern="LIMIT", path="src").allow
    assert not _call(root, "Bash", command="cat src/shop.py").allow
    assert _call(root, "Read", file_path="design/shop.mmd").allow
    assert _call(root, "Read", file_path=".espalier/verify/interface.py").allow
    v = _call(root, "Read", file_path="src/shop.py")
    assert "without reading the code" in v.reason


def test_the_verifier_writes_only_the_checks(tmp_path):
    root = _project(tmp_path, "verify")
    assert _call(root, "Write", file_path="checks/rules.py", content="x").allow
    assert _call(root, "Write", file_path="checks/helpers.py", content="x").allow
    assert not _call(root, "Write", file_path="src/shop.py", content="x").allow
    assert not _call(root, "Edit", file_path="design/shop/price.mmd").allow


def test_with_isolation_on_the_builder_cannot_change_the_checks(tmp_path):
    root = _project(tmp_path, "build", isolate=True)
    denied = _call(root, "Edit", file_path="checks/rules.py")
    assert not denied.allow and "separate verifier" in denied.reason
    assert _call(root, "Edit", file_path="src/shop.py").allow
    assert _call(root, "Read", file_path="src/shop.py").allow


def test_without_isolation_the_builder_still_writes_checks(tmp_path):
    root = _project(tmp_path, "build", isolate=False)
    assert _call(root, "Edit", file_path="checks/rules.py").allow


def test_the_interface_hides_bodies_and_constants():
    text = interface_of(CODE)
    assert "@node('shop.price')" in text and "def price(n: int) -> int:" in text and "Ten per item." in text
    assert "total: int" in text and "def add(self, n):" in text
    assert "LIMIT" not in text and "n * 10" not in text and "+=" not in text


def test_verify_gaps_name_every_rule_without_a_definition(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", "%% flow: shop\n%% rule price: price is ten per item\nflowchart LR\n    price[Price it]\n")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "shop.py").write_text(CODE)
    gaps = project.verify_gaps()
    assert any("price is ten per item" in g for g in gaps)
    (tmp_path / "checks").mkdir(exist_ok=True)
    (tmp_path / "checks" / "rules.py").write_text('from espalier import rule\n@rule("shop.price", "price is ten per item")\ndef r(ctx): return None\n')
    (tmp_path / "checks" / "harness.py").write_text("def run(cases, seed):\n    return None\n")
    assert project.verify_gaps() == []


def test_handoff_verify_writes_an_interface_and_a_brief_without_code(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", "%% flow: shop\n%% rule price: price is ten per item\nflowchart LR\n    price[Price it]\n")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "shop.py").write_text(CODE)
    state = project.start_verify(agent="handoff")
    assert state["status"] == "waiting_for_agent"
    brief = (tmp_path / ".espalier" / "verify" / "brief.md").read_text()
    assert "price is ten per item" in brief and "n * 10" not in brief
    assert "def price" in (tmp_path / ".espalier" / "verify" / "interface.py").read_text()
    assert project.finish_verify()["status"] == "failed"     # no checks written yet


def test_finishing_a_verification_ignores_the_checks_it_wrote(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", "%% flow: shop\n%% rule price: price is ten per item\nflowchart LR\n    price[Price it]\n")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "shop.py").write_text(CODE)
    project.start_verify(agent="handoff")
    (tmp_path / "checks").mkdir(exist_ok=True)
    (tmp_path / "checks" / "rules.py").write_text('from espalier import rule\n@rule("shop.price", "price is ten per item")\ndef r(ctx): return None\n')
    (tmp_path / "checks" / "harness.py").write_text("def run(cases, seed):\n    return None\n")
    assert project.finish_verify()["status"] == "ready"
    project.start_verify(agent="handoff")
    (tmp_path / "src" / "shop.py").write_text(CODE + "\n# touched\n")
    assert "changed the code" in project.finish_verify()["message"]


def test_scaffold_never_adds_stubs_to_code_without_markers(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="shop")
    project.save_draft("shop", "%% flow: shop\nflowchart LR\n    price[Price it]\n")
    (tmp_path / "src").mkdir(exist_ok=True)
    legacy = "def price(n):\n    return n * 10\n"
    (tmp_path / "src" / "shop.py").write_text(legacy)
    notes = project.scaffold()
    assert (tmp_path / "src" / "shop.py").read_text() == legacy
    assert (tmp_path / ".espalier" / "scaffold" / "shop.py").exists()
    assert any("no @node markers" in n for n in notes)


def test_gaps_accept_an_annotated_harness_and_interface_names_the_module(tmp_path):
    from espalier.interface import interface
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "shop.py").write_text(CODE)
    assert "import src.shop" in interface(tmp_path / "src")
    import re
    assert re.search(r"^def run\(\s*cases\b[^,)]*,\s*seed\b", "def run(cases: int, seed: int):", re.M)


def _research(tmp_path, on=True):
    (tmp_path / "espalier.json").write_text(json.dumps({"code": "src", "designs": "design", "research_mode": on}))
    return tmp_path


def test_research_mode_lets_the_agent_read_and_take_notes_but_not_build(tmp_path):
    root = _research(tmp_path)
    assert _call(root, "Read", file_path="src/shop.py").allow
    assert _call(root, "WebSearch", query="refund rules").allow
    assert _call(root, "Write", file_path="notes/findings.md", content="x").allow
    denied = _call(root, "Edit", file_path="src/shop.py")
    assert not denied.allow and "esp build" in denied.reason
    assert not _call(root, "Write", file_path="design/shop.mmd", content="x").allow
    assert not _call(root, "Write", file_path="checks/rules.py", content="x").allow


def test_research_mode_off_leaves_idle_open(tmp_path):
    root = _research(tmp_path, on=False)
    assert _call(root, "Edit", file_path="src/shop.py").allow


def test_design_changes_during_a_build_ask_or_auto(tmp_path):
    import json
    from espalier.agents.guard import guard
    (tmp_path / "design").mkdir()
    (tmp_path / ".espalier" / "build").mkdir(parents=True)
    (tmp_path / ".espalier" / "build" / "state.json").write_text(json.dumps({"status": "running"}))
    payload = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "design" / "main.mmd")}}
    ask = guard(payload, "auto", str(tmp_path))
    assert not ask.allow and "esp_request_design_change" in ask.reason
    (tmp_path / ".espalier" / "build" / "design-grant.json").write_text("{}")  # the user allowed it
    assert guard(payload, "auto", str(tmp_path)).allow
    (tmp_path / ".espalier" / "build" / "design-grant.json").unlink()
    (tmp_path / "espalier.json").write_text(json.dumps({"design_changes": "auto"}))
    assert guard(payload, "auto", str(tmp_path)).allow


def _built(tmp_path, **config):
    import json
    (tmp_path / "design").mkdir(exist_ok=True)
    (tmp_path / ".espalier" / "build").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".espalier" / "build" / "state.json").write_text(json.dumps({"status": "running"}))
    if config:
        (tmp_path / "espalier.json").write_text(json.dumps(config))


def _edit(tmp_path, rel):
    return {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / rel)}}


def test_the_agent_cannot_change_the_settings_that_decide_who_may_change_the_design(tmp_path):
    from espalier.agents.guard import guard
    _built(tmp_path)
    assert not guard(_edit(tmp_path, "espalier.json"), "auto", str(tmp_path)).allow


def test_design_folder_matches_regardless_of_case_and_how_it_is_spelled(tmp_path):
    from espalier.agents.guard import guard
    _built(tmp_path)
    for rel in ("Design/x.mmd", "DESIGN/x.mmd", "design/../design/x.mmd"):
        assert not guard(_edit(tmp_path, rel), "auto", str(tmp_path)).allow, rel
    for spelled in ("./design", str(tmp_path / "design")):
        assert not guard(_edit(tmp_path, "design/x.mmd"), "auto", str(tmp_path), spelled).allow, spelled


def test_planning_writes_only_inner_layers(tmp_path):
    import json
    from espalier.agents.guard import guard
    (tmp_path / "design" / "main").mkdir(parents=True)
    (tmp_path / ".espalier" / "plan").mkdir(parents=True)
    (tmp_path / ".espalier" / "plan" / "state.json").write_text(json.dumps({"status": "running"}))
    assert not guard(_edit(tmp_path, "design/main.mmd"), "auto", str(tmp_path)).allow
    assert guard(_edit(tmp_path, "design/main/step.mmd"), "auto", str(tmp_path)).allow


def test_a_broken_state_or_settings_file_does_not_crash_the_guard(tmp_path):
    from espalier.agents.guard import guard
    _built(tmp_path)
    (tmp_path / "espalier.json").write_text("{")
    (tmp_path / ".espalier" / "build" / "state.json").write_text("")
    verdict = guard(_edit(tmp_path, "design/x.mmd"), "auto", str(tmp_path))  # no exception; still fenced
    assert not verdict.allow
