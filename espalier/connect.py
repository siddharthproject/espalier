"""Glue between running agents and a project: the hook and tool-server entry points, and `esp setup`.

The compiled, designed logic lives in ``espalier.agents`` (designed in design/*.mmd). This module only
reads stdin, writes stdout or stderr, and sets exit codes, the way each harness expects:

- ``python -m espalier guard``: Claude Code PreToolUse hook. Exit 2 blocks the call.
- ``python -m espalier stop-compile``: Claude Code Stop hook. Exit 2 sends the agent back to work.
- ``python -m espalier mcp``: the esp tool server (MCP over stdio, one JSON message per line).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

from espalier.agents import guard, handle
from espalier.design import DesignError
from espalier.workspace import Project, WorkspaceError

MAX_STOP_ATTEMPTS = 3


class ProjectBackend:
    """What the Espalier tools act on: a real project."""

    def __init__(self, project: Project) -> None:
        self.project = project

    def brief(self) -> str:
        plan = self.project.plan_state().get("status") in ("running", "waiting_for_agent")
        path = self.project.state / ("plan" if plan else "build") / "brief.md"
        if not path.exists():
            path = self.project.write_brief(problems=None)
        return path.read_text()

    def check(self, flow: str | None) -> dict[str, Any]:
        flows = [flow] if flow else self.project.flows()
        results = {f: self.project.check(f) for f in flows}
        problems = [f"[{f}] {p}" for f, r in results.items() for p in (r.get("problems") or [r.get("error", "")]) if p]
        return {"passed": all(r.get("passed") for r in results.values()), "problems": problems,
                "headline": "; ".join(f"{f}: {r.get('headline', '')}" for f, r in results.items())}

    def explain(self, flow: str | None) -> str:
        from espalier.commands import _print_explain
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_explain(self.project, flow)
        return out.getvalue().strip()

    def questions(self) -> list[dict[str, Any]]:
        return self.project.questions()

    def record_decision(self, flow: str, topic: str, choice: str, step: str | None, origin: str,
                        options: list[str]) -> dict[str, Any]:
        return self.project.record_decision(flow, topic, choice, step=step, origin=origin, options=options)


    def request_design_change(self, flow: str, reason: str, change: str) -> dict[str, Any]:
        return self.project.request_design_change(flow, reason, change)


def serve_mcp(root: Path, stdin=sys.stdin, stdout=sys.stdout) -> None:
    backend = ProjectBackend(Project(root))
    for line in stdin:
        if not line.strip():
            continue
        reply = handle(line, backend)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()


def run_guard(stage: str, root: Path, designs: str) -> int:
    payload = _payload()
    verdict = guard(payload, stage=stage, root=str(root), designs=designs)
    if verdict.allow:
        return 0
    print(verdict.reason, file=sys.stderr)
    return 2


def run_stop_check(stage: str, root: Path) -> int:
    """Don't let the agent stop while its work doesn't compile (the code for a build, the designs for a plan)."""
    payload = _payload()
    if payload.get("stop_hook_active") and _attempts(payload, bump=False) >= MAX_STOP_ATTEMPTS:
        return 0
    project = Project(root)
    if stage == "plan":
        try:
            for flow in project.designs():
                project.draft(flow)
            problems = []
        except (DesignError, WorkspaceError) as exc:
            problems = [str(exc)]
    elif stage == "design":  # a design turn ends only on designs in the standard formats
        problems = project.design_format_problems()
    elif stage == "verify":
        problems = project.verify_gaps()  # whether the checks are complete, never how the code behaves under them
    elif stage == "build" and project.build_state().status in ("running", "waiting_for_agent", "failed"):
        # the agent says it's done: compile it as the build, so a pass is recorded and a failure goes back to the agent
        state = project.finish_build()
        if state.status == "ready":
            problems = []
        else:
            report = project.state / "build" / "problems.md"
            problems = [report.read_text() if report.exists() else state.message]
    else:
        summary = ProjectBackend(project).check(None)
        problems = [] if summary["passed"] else summary["problems"]
    if not problems:
        _attempts(payload, reset=True)
        return 0
    if _attempts(payload, bump=True) > MAX_STOP_ATTEMPTS:
        print(f"Espalier: still failing after {MAX_STOP_ATTEMPTS} attempts; stopping anyway.", file=sys.stderr)
        return 0
    what = {"plan": "The designs do not parse", "verify": "The checks are not complete yet",
            "design": "The design files aren't in the standard formats yet (Mermaid for flows, Gherkin for scenarios)"}.get(
        stage, "The code does not match its design yet")
    print(f"{what}. Fix these, then finish again (or say in your final message why you can't):\n"
          + "\n".join(f"- {p}" for p in problems[:30]), file=sys.stderr)
    return 2


def connect(project: Project, agent: str) -> list[str]:
    """Give an agent you run yourself the guard and the Espalier tools (the stage is read from the project)."""
    python = sys.executable
    esp = f"{shlex.quote(python)} -m espalier"
    where = f"--root {shlex.quote(str(project.root))}"
    from espalier.agents.agent_run import write_contract
    written = [*write_contract(str(project.root), project.config["designs"])]
    if agent == "claude":
        settings_path = project.root / ".claude" / "settings.json"
        settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        hooks = settings.setdefault("hooks", {})
        for event, entry in (
            ("PreToolUse", {"matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash", "hooks": [
                {"type": "command", "command": f"{esp} guard --stage auto {where} --designs {shlex.quote(project.config['designs'])}"}]}),
            ("Stop", {"hooks": [{"type": "command", "command": f"{esp} stop-compile --stage auto {where}"}]}),
        ):
            kept = [e for e in hooks.get(event, []) if not any(n in json.dumps(e) for n in ("espalier", "semantic_os"))]
            hooks[event] = [*kept, entry]
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n")
        mcp_path = project.root / ".mcp.json"
        mcp = json.loads(mcp_path.read_text()) if mcp_path.exists() else {}
        mcp.setdefault("mcpServers", {}).pop("sos", None)  # the server's name before the rename
        mcp["mcpServers"]["espalier"] = {"command": python, "args": ["-m", "espalier", "mcp", *shlex.split(where)]}
        mcp_path.write_text(json.dumps(mcp, indent=2) + "\n")
        written += [".claude/settings.json", ".mcp.json"]
    return written


def codex_hint(project: Project) -> str:
    return (f"codex mcp add espalier -- {shlex.quote(sys.executable)} -m espalier mcp --root {shlex.quote(str(project.root))}")


def _payload() -> dict[str, Any]:
    if sys.stdin.isatty():
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _attempts(payload: dict[str, Any], bump: bool = False, reset: bool = False) -> int:
    path = Path(tempfile.gettempdir()) / f"espalier-stop-{payload.get('session_id', 'default')}.count"
    if reset:
        path.unlink(missing_ok=True)
        return 0
    count = int(path.read_text()) if path.exists() else 0
    if bump:
        count += 1
        path.write_text(str(count))
    return count


def _resolve_stage(stage: str, project: Project) -> str:
    if stage != "auto":
        return stage
    if project.plan_state().get("status") in ("running", "waiting_for_agent"):
        return "plan"
    if project.build_state().status in ("running", "waiting_for_agent", "failed"):
        return "build"
    return "design" if os.environ.get("ESP_DEFAULT_STAGE") == "design" else "idle"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m espalier")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("guard", "stop-compile", "stop-check", "mcp"):
        p = sub.add_parser(name)
        p.add_argument("--root", default=".")
        if name != "mcp":
            p.add_argument("--stage", default="auto", choices=["plan", "build", "verify", "design", "idle", "auto"])
        if name == "guard":
            p.add_argument("--designs", default="design")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if args.command == "guard":
        return run_guard(args.stage, root, args.designs)
    if args.command in ("stop-compile", "stop-check"):  # stop-check: hooks installed before the rename
        stage = _resolve_stage(args.stage, Project(root))
        return 0 if stage == "idle" else run_stop_check(stage, root)
    serve_mcp(root)
    return 0

