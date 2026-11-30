"""The agent layer end to end: hooks and the tool server as real processes, fences, connect, a fake Codex."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from espalier.agents import run_agent
from espalier.workspace import Project, WorkspaceError

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "PYTHONPATH": str(ROOT)}
TOP = """%% flow: orders
flowchart LR
    price[Price items] --> save[Save order]
"""
FAKE_AGENT = """import pathlib, sys
brief = sys.stdin.read()
pathlib.Path("agent-args.txt").write_text("\\n".join(sys.argv[1:]))
pathlib.Path("src").mkdir(exist_ok=True)
pathlib.Path("src/orders.py").write_text('''from espalier import node

@node("orders")
def place(n):
    return save(price(n))

@node("orders.price")
def price(n):
    return n * 10

@node("orders.save")
def save(total):
    return {"total": total}
''')
pathlib.Path("checks").mkdir(exist_ok=True)
pathlib.Path("checks/harness.py").write_text('''from src.orders import place

def run(cases, seed):
    for n in range(cases):
        place(n)
''')
print("built from a brief of", len(brief), "chars")
"""


@pytest.fixture
def project(tmp_path: Path) -> Project:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)
    p = Project.init(tmp_path, flow="orders")
    p.save_draft("orders", TOP)
    return p


def _sos(*args: str, payload: object = None, cwd: Path | None = None, stdin: str | None = None):
    text = stdin if stdin is not None else json.dumps(payload) if payload is not None else ""
    return subprocess.run([sys.executable, "-m", "espalier", *args], input=text, capture_output=True, text=True,
                          env=ENV, cwd=cwd or ROOT, timeout=120)


def _write(path: str) -> dict:
    return {"tool_name": "Write", "tool_input": {"file_path": path, "content": "x"}, "session_id": "t"}


def test_guard_hook_blocks_code_while_planning(project: Project):
    root = str(project.root)
    denied = _sos("guard", "--stage", "plan", "--root", root, payload=_write("src/app.py"))
    assert denied.returncode == 2 and "planning writes only designs" in denied.stderr
    assert _sos("guard", "--stage", "plan", "--root", root, payload=_write("design/orders/save.mmd")).returncode == 0
    building = _sos("guard", "--stage", "build", "--root", root, payload=_write(f"{root}/design/orders.mmd"))
    assert building.returncode == 2 and "user's own design layer" in building.stderr
    assert _sos("guard", "--stage", "auto", "--root", root, payload=_write("src/app.py")).returncode == 0  # nothing running
    project.start_plan("mixed", agent="handoff")
    assert _sos("guard", "--stage", "auto", "--root", root, payload=_write("src/app.py")).returncode == 2


def test_mcp_server_speaks_json_rpc_and_never_records_stated(project: Project):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "esp_record_decision", "arguments": {
            "flow": "orders", "step": "save", "topic": "storage", "choice": "sqlite file", "origin": "stated"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "esp_explain", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "esp_launch_missiles"}},
    ]
    done = _sos("mcp", "--root", str(project.root), stdin="\n".join(json.dumps(x) for x in lines) + "\n")
    replies = [json.loads(x) for x in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]  # the notification got no reply
    assert {t["name"] for t in replies[1]["result"]["tools"]} >= {"esp_compile", "esp_record_decision"}
    assert "only the user states things, so it is filled" in replies[2]["result"]["content"][0]["text"]
    decision = project.draft("orders").decisions_for("save")[0]
    assert (decision.choice, decision.origin) == ("sqlite file", "filled")
    assert "storage = sqlite file" in replies[3]["result"]["content"][0]["text"]
    assert replies[4]["result"]["isError"] is True


def test_agent_cannot_overwrite_what_you_stated(project: Project):
    project.decide("orders", "storage", "Postgres", step="save")
    with pytest.raises(WorkspaceError, match="stated by the user"):
        project.record_decision("orders", "storage", "sqlite", step="save")
    with pytest.raises(WorkspaceError, match="only you state things"):
        project.record_decision("orders", "retries", "3", origin="stated")


def test_claude_fences_are_real_hooks(project: Project, tmp_path: Path):
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE_AGENT)
    run = run_agent(str(project.root), "claude", "plan", "# brief", python=sys.executable,
                    agent_args={"claude": [sys.executable, str(fake)]})
    args = (project.root / "agent-args.txt").read_text().splitlines()
    assert "# brief" not in args and run.started
    settings = json.loads(args[args.index("--settings") + 1])
    guard_cmd = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    blocked = subprocess.run(guard_cmd, shell=True, input=json.dumps(_write("src/app.py")), capture_output=True,
                             text=True, env=ENV)
    assert blocked.returncode == 2, blocked.stderr  # the very command Claude Code would run blocks code in a plan
    assert args[args.index("--tools") + 1] == "Read,Write,Edit,Glob,Grep" and "mcp__espalier" in args
    assert "Espalier: how to work in this project" in (project.root / "CLAUDE.md").read_text()


def test_build_with_codex_runs_fenced_then_checks(project: Project, tmp_path: Path):
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE_AGENT)
    config = json.loads((project.root / "espalier.json").read_text())
    config.update(agent="codex", agent_args={"codex": [sys.executable, str(fake)]}, python=sys.executable)
    (project.root / "espalier.json").write_text(json.dumps(config))
    project = Project(project.root)
    state = project.start_build(wait=True)
    assert state.status == "ready", state.message
    args = (project.root / "agent-args.txt").read_text().splitlines()
    assert args[args.index("--sandbox") + 1] == "workspace-write" and args[-1] == "-"
    assert Path(args[args.index("-C") + 1]).resolve() == project.root
    assert "Codex is building" in (project.state / "build" / "log.txt").read_text()
    assert "AGENTS.md" not in project.build_state().review["other_files"]


def test_handoff_writes_the_contract_and_keeps_your_text(project: Project):
    (project.root / "AGENTS.md").write_text("# House rules\n\nNo force pushes.\n")
    project.start_build("handoff")
    text = (project.root / "AGENTS.md").read_text()
    assert text.startswith("# House rules\n\nNo force pushes.\n") and text.count("espalier:begin") == 1
    project.start_plan("mixed", agent="handoff") if project.build_state().status != "waiting_for_agent" else None
    assert (project.root / "AGENTS.md").read_text().count("espalier:begin") == 1


def test_connect_installs_hooks_and_tools_without_dropping_yours(project: Project):
    settings = project.root / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}]}}))
    done = subprocess.run([sys.executable, "-m", "espalier.commands", "--project", str(project.root), "setup"],
                          capture_output=True, text=True, env=ENV)
    assert done.returncode == 0, done.stderr
    hooks = json.loads(settings.read_text())["hooks"]
    commands = [h["command"] for e in hooks["PreToolUse"] for h in e["hooks"]]
    assert commands[0] == "mine" and "guard --stage auto" in commands[1] and hooks["Stop"]
    assert json.loads((project.root / ".mcp.json").read_text())["mcpServers"]["espalier"]["args"][:2] == ["-m", "espalier"]
    again = subprocess.run([sys.executable, "-m", "espalier.commands", "--project", str(project.root), "setup"],
                           capture_output=True, text=True, env=ENV)
    assert again.returncode == 0 and len(json.loads(settings.read_text())["hooks"]["PreToolUse"]) == 2


def test_projects_from_before_the_rename_keep_working(tmp_path: Path):
    """semantic-os.json, .semantic-os/ and `from semantic_os import node` still work after the rename."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="orders")
    (tmp_path / "espalier.json").rename(tmp_path / "semantic-os.json")
    p.state.rename(tmp_path / ".semantic-os")
    old = Project(tmp_path)
    assert old.state == tmp_path / ".espalier" and old.state.is_dir() and not (tmp_path / ".semantic-os").exists()
    import semantic_os
    from espalier import annotate
    assert semantic_os.node is annotate.node and sys.modules["semantic_os.annotate"] is annotate
    (tmp_path / "AGENTS.md").write_text("mine\n\n<!-- semantic-os:begin -->\nold\n<!-- semantic-os:end -->\n")
    from espalier.agents.agent_run import write_contract
    write_contract(str(tmp_path), "design")
    text = (tmp_path / "AGENTS.md").read_text()
    assert text.startswith("mine") and "semantic-os:begin" not in text and text.count("espalier:begin") == 1
