"""The fence while an agent works: a Claude Code PreToolUse hook. Built from design/guard.mmd.

Claude Code calls it before each guarded tool call with the call as JSON on stdin. Exit code 2
with a reason on stderr blocks the call, and the reason goes back to the agent. The stage
comes from the command line (the adapter bakes it in) or, with ``--stage auto``, from the
project's plan and build state, so a hook installed once (`esp setup`) follows what is running.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from espalier import choose, node

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead", "WebFetch", "WebSearch", "TodoWrite"}
FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
STATE_DIR = ".espalier"


@dataclass
class Event:
    tool: str
    stage: str  # plan | build | idle
    file: str | None  # the file the call would write, as given
    command: str = ""


@dataclass
class Target:
    path: str | None  # relative to the project, or None if the call writes no named file
    inside: bool = True  # within the project folder


@dataclass
class Verdict:
    allow: bool
    reason: str
    stage: str
    tool: str
    path: str | None


@node("guard")
def guard(payload: dict, stage: str = "auto", root: str = ".", designs: str = "design") -> Verdict:
    event = read_event(payload, stage, root)
    where = target(event, root)
    ok, why = allowed(event, where, designs)
    return allow(event, where) if ok else deny(event, where, why, designs)


@node("guard.read_event")
def read_event(payload: dict, stage: str, root: str) -> Event:
    """The tool call, and which stage is running (read from the project's state for 'auto')."""
    tool = str(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input") or {}
    file = tool_input.get(FILE_TOOLS[tool]) if tool in FILE_TOOLS else None
    if stage == "auto":
        stage = "idle"
        for kind, busy in (("plan", ("running", "waiting_for_agent")), ("build", ("running", "waiting_for_agent", "failed"))):
            state_file = Path(root) / STATE_DIR / kind / "state.json"
            if state_file.exists() and json.loads(state_file.read_text()).get("status") in busy:
                stage = kind
                break
    return Event(tool=tool, stage=stage, file=str(file) if file else None, command=str(tool_input.get("command", "")))


@node("guard.target")
def target(event: Event, root: str) -> Target:
    if not event.file:
        return Target(path=None)
    base = Path(root).resolve()
    path = Path(event.file)
    full = (path if path.is_absolute() else base / path).resolve()
    try:
        return Target(path=full.relative_to(base).as_posix(), inside=True)
    except ValueError:
        return Target(path=str(full), inside=False)


@node("guard.allowed")
def allowed(event: Event, where: Target, designs: str) -> tuple[bool, str]:
    ok, why = _judge(event, where, designs.strip("/"))
    choose("yes" if ok else "no")
    return ok, why


def _judge(event: Event, where: Target, designs: str) -> tuple[bool, str]:
    if event.stage == "idle" or event.tool in READ_TOOLS:
        return True, ""
    if event.tool == "Bash":
        if event.stage == "plan":
            return False, "planning does not run shell commands"
        return True, ""
    if where.path is None:
        return True, ""
    if not where.inside:
        return False, "it is outside the project"
    if where.path == STATE_DIR or where.path.startswith(STATE_DIR + "/"):
        return False, "that is Espalier's own state (receipts, versions, briefs)"
    in_designs = where.path.startswith(designs + "/")
    if event.stage == "plan" and not in_designs:
        return False, "planning writes only designs (inner layers and decisions), no code"
    if event.stage == "build" and in_designs and "/" not in where.path[len(designs) + 1:]:
        return False, "that is the user's own design layer; only they change it"
    return True, ""


@node("guard.allow")
def allow(event: Event, where: Target) -> Verdict:
    return Verdict(allow=True, reason="", stage=event.stage, tool=event.tool, path=where.path)


@node("guard.deny")
def deny(event: Event, where: Target, why: str, designs: str) -> Verdict:
    what = f"{event.tool} on {where.path}" if where.path else event.tool
    instead = {
        "plan": f"While planning, write inner layers under {designs}/<flow>/ and decisions only.",
        "build": f"While building, change code, rule definitions and tests; leave {designs}/*.mmd to the user and say in your "
                 "final message if the design looks wrong.",
    }.get(event.stage, "")
    return Verdict(allow=False, reason=f"Espalier blocked {what}: {why}. {instead}".strip(),
                   stage=event.stage, tool=event.tool, path=where.path)
