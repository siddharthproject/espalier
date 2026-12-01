"""The fence while an agent works: a Claude Code PreToolUse hook. Built from design/guard.mmd.

Claude Code calls it before each guarded tool call with the call as JSON on stdin. Exit code 2
with a reason on stderr blocks the call, and the reason goes back to the agent. The stage
comes from the command line (the adapter bakes it in) or, with ``--stage auto``, from the
project's plan and build state, so a hook installed once (`esp setup`) follows what is running.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from espalier import choose, node

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead", "WebFetch", "WebSearch", "TodoWrite"}
FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
READ_PATHS = {"Read": "file_path", "Grep": "path", "Glob": "path", "NotebookRead": "notebook_path"}
CONFIG_FILES = ("espalier.json", "semantic-os.json")
STATE_DIR = ".espalier"


@dataclass
class Event:
    tool: str
    stage: str  # plan | build | verify | idle
    file: str | None  # the file the call would write, as given
    command: str = ""
    read: str | None = None  # the file or folder a read or search names, as given
    code: str = "src"  # the project's code folder
    checks: tuple = ()  # the project's checks: rule definitions, harness, step definitions (and their folder)
    isolate: bool = False  # isolation on: the builder cannot change the checks
    research: bool = False  # research mode: with nothing running, the agent reads and takes notes but builds nothing
    designs_dir: str = "design"
    design_changes: str = "ask"  # during a build, a change to the design: "ask" the user first, or "auto" accept it
    design_granted: bool = False  # the user has allowed design changes for this build


@dataclass
class Target:
    path: str | None  # relative to the project, or None if the call names no file
    inside: bool = True  # within the project folder
    reading: bool = False  # the path is read or searched, not written


@dataclass
class Verdict:
    allow: bool
    reason: str
    stage: str
    tool: str
    path: str | None


@node("guard")
def guard(payload: dict, stage: str = "auto", root: str = ".", designs: str = "design") -> Verdict:
    designs = _relative_designs(designs, root)
    event = read_event(payload, stage, root)
    where = target(event, root)
    ok, why = allowed(event, where, designs)
    return allow(event, where) if ok else deny(event, where, why, designs)


def _relative_designs(designs: str, root: str) -> str:
    """The designs folder as a clean project-relative path ("./design" and an absolute path both become "design")."""
    path = Path(designs)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(Path(root).resolve())
        except ValueError:
            return designs.strip("/")
    return os.path.normpath(str(path)).strip("/")


@node("guard.read_event")
def read_event(payload: dict, stage: str, root: str) -> Event:
    """The tool call, and which stage is running (read from the project's state for 'auto')."""
    tool = str(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input") or {}
    file = tool_input.get(FILE_TOOLS[tool]) if tool in FILE_TOOLS else None
    read = tool_input.get(READ_PATHS[tool]) if tool in READ_PATHS else None
    if stage == "auto":
        stage = "idle"
        for kind, busy in (("plan", ("running", "waiting_for_agent")), ("verify", ("running", "waiting_for_agent")),
                           ("build", ("running", "waiting_for_agent", "failed"))):
            state_file = Path(root) / STATE_DIR / kind / "state.json"
            try:
                status = json.loads(state_file.read_text()).get("status") if state_file.exists() else None
            except (OSError, ValueError, AttributeError):
                status = "running"  # unreadable state while something may be running: stay fenced
            if status in busy:
                stage = kind
                break
    if stage == "idle":  # a design conversation sets this: with nothing else running, the agent is designing
        default = os.environ.get("ESP_DEFAULT_STAGE", "")
        stage = default if default in ("design",) else "idle"
    config: dict = {}
    for name in CONFIG_FILES:
        if (Path(root) / name).is_file():
            try:  # a half-written or odd file must not crash the guard (a crash lets the call through)
                loaded = json.loads((Path(root) / name).read_text())
                config = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                config = {}
            break
    checks = [str(config.get(k, d)).strip("/") for k, d in (("rules", "checks/rules.py"), ("harness", "checks/harness.py"),
                                                            ("steps", "checks/steps.py"))]
    folders = sorted({Path(c).parent.as_posix() for c in checks if Path(c).parent.as_posix() not in (".", "")})
    return Event(tool=tool, stage=stage, file=str(file) if file else None, command=str(tool_input.get("command", "")),
                 read=str(read) if read else None, code=str(config.get("code", "src")).strip("/"),
                 checks=tuple(checks + [f + "/" for f in folders]), isolate=bool(config.get("isolate_checks", False)),
                 research=bool(config.get("research_mode", False)), designs_dir=str(config.get("designs", "design")).strip("/"),
                 design_changes="auto" if config.get("design_changes") == "auto" else "ask",
                 design_granted=(Path(root) / STATE_DIR / "build" / "design-grant.json").is_file())


@node("guard.target")
def target(event: Event, root: str) -> Target:
    named = event.file or event.read
    if not named:
        return Target(path=None)
    base = Path(root).resolve()
    path = Path(named)
    full = (path if path.is_absolute() else base / path).resolve()
    reading = not event.file
    try:
        return Target(path=full.relative_to(base).as_posix(), inside=True, reading=reading)
    except ValueError:
        return Target(path=str(full), inside=False, reading=reading)


@node("guard.allowed")
def allowed(event: Event, where: Target, designs: str) -> tuple[bool, str]:
    ok, why = _judge(event, where, designs.strip("/"))
    choose("yes" if ok else "no")
    return ok, why


def _under(path: str, folder: str) -> bool:
    folder = folder.strip("/")
    return path == folder or path.startswith(folder + "/")


def _is_python_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
                                     or "/tests/" in "/" + path or path.startswith("tests/"))


def _is_check(path: str, event: Event) -> bool:
    return any(path == c or (c.endswith("/") and path.startswith(c)) for c in event.checks)


def _judge(event: Event, where: Target, designs: str) -> tuple[bool, str]:
    if event.stage == "design":  # a design conversation: research and design freely, build later
        if event.tool in READ_TOOLS or event.tool == "Bash" or where.path is None:
            return True, ""
        if not where.inside:
            return False, "it is outside the project"
        if where.path == STATE_DIR or where.path.startswith(STATE_DIR + "/"):
            return False, "that is Espalier's own state (receipts, versions, briefs)"
        return True, ""  # research, prototypes, notes and edits to the draft design are all the agent's to do
    if event.stage == "idle":
        if not event.research or event.tool in READ_TOOLS or event.tool == "Bash" or where.path is None or not where.inside:
            return True, ""
        if _under(where.path, event.code) or _under(where.path, event.designs_dir) or _is_check(where.path, event):
            return False, ("research mode: reading and notes are free, but designing and building go through Espalier, "
                           "so its designs, briefs and markers stay in step")
        return True, ""
    if event.tool in READ_TOOLS:
        searches_all = where.path is None and event.tool in ("Grep", "Glob")
        if event.stage == "verify" and (searches_all or where.path is not None and (
                not where.inside or where.path in ("", ".") or _under(where.path, event.code))):
            return False, "the verifier writes the checks from the design and the interface, without reading the code"
        return True, ""
    if event.tool == "Bash":
        if event.stage == "plan":
            return False, "planning does not run shell commands"
        if event.stage == "verify":
            return False, "verifying does not run shell commands (they could read the code)"
        return True, ""
    if where.path is None:
        return True, ""
    if not where.inside:
        return False, "it is outside the project"
    if where.path == STATE_DIR or where.path.startswith(STATE_DIR + "/"):
        return False, "that is Espalier's own state (receipts, versions, briefs)"
    cf = lambda t: t.casefold()  # noqa: E731 - macOS and Windows disks ignore case: Design/ is design/
    in_designs = cf(where.path).startswith(cf(designs) + "/")
    top_level = in_designs and "/" not in where.path[len(designs) + 1:]
    if where.path in CONFIG_FILES and event.stage in ("plan", "build", "verify"):
        return False, "that is the project's settings (including who may change the design); only the user changes them"
    if event.stage == "plan" and not in_designs:
        return False, "planning writes only designs (inner layers and decisions), no code"
    if event.stage == "plan" and top_level:
        return False, "that is the user's own design layer; while planning, write only inner layers and decisions"
    if event.stage == "build" and top_level:
        if event.design_changes == "auto" or event.design_granted:
            return True, ""  # the user allowed design changes while building; the studio shows each one as a change
        return False, "that is the user's own design layer, and design changes during a build need their OK"
    if event.stage == "verify" and not _is_check(where.path, event):
        return False, "while verifying, only the checks (rule definitions, harness, step definitions) can be written"
    if event.stage == "build" and event.isolate and _is_check(where.path, event):
        return False, "the checks are written by a separate verifier, not the builder, so the code cannot shape its own tests"
    return True, ""


@node("guard.allow")
def allow(event: Event, where: Target) -> Verdict:
    return Verdict(allow=True, reason="", stage=event.stage, tool=event.tool, path=where.path)


@node("guard.deny")
def deny(event: Event, where: Target, why: str, designs: str) -> Verdict:
    what = f"{event.tool} on {where.path}" if where.path else event.tool
    instead = {
        "plan": f"While planning, write inner layers under {designs}/<flow>/ and decisions only.",
        "build": f"While building, change the code"
                 + ("; the checks belong to the verifier" if event.isolate else ", rule definitions and tests")
                 + f"; if the design can't be built as written, call esp_request_design_change with the reason and "
                 f"the change you need, then wait: the user decides. Don't work around the design.",
        "design": f"Keep the design current in {designs}/*.mmd and notes in notes/; tell the user to press Build when it's ready.",
        "idle": "To design, run `esp plan` (or edit the design in the studio); to build, `esp build`. "
                "Write findings to a notes file meanwhile.",
        "verify": "While verifying, write the checks from the design and the interface (`esp interface`); do not read the code.",
    }.get(event.stage, "")
    return Verdict(allow=False, reason=f"Espalier blocked {what}: {why}. {instead}".strip(),
                   stage=event.stage, tool=event.tool, path=where.path)
