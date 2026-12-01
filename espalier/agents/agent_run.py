"""Run a coding agent on a brief, fenced for its stage. Built from design/agent_run.mmd.

Espalier sits between you and the agent: whichever agent runs (Claude Code, Codex, or
your own by hand-off), it gets the same contract, the fences its harness supports, and the
same compiler after it finishes. The prompt is never the enforcement; the fences and the
compiler are.
"""
from __future__ import annotations

import json
import shlex
import subprocess
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from espalier import choose, node

AGENTS = ("claude", "codex", "handoff")
STAGES = ("plan", "build", "verify")
CONTRACT_FILES = ("CLAUDE.md", "AGENTS.md")
BEGIN = "<!-- espalier:begin (written by Espalier; edit outside this block) -->"
END = "<!-- espalier:end -->"
GUARDED_TOOLS = "Write|Edit|MultiEdit|NotebookEdit|Bash"
CLAUDE_TOOLS = {"plan": "Read,Write,Edit,Glob,Grep", "build": "Read,Edit,Write,Glob,Grep", "verify": "Read,Edit,Write,Glob,Grep"}
READ_GUARDED = "|Read|Grep|Glob"  # while verifying, reads are fenced too: the verifier must not read the code
DEFAULT_BASE = {
    "claude": ["claude", "-p", "--permission-mode", "acceptEdits", "--output-format", "text"],
    "codex": ["codex", "exec", "--full-auto", "--skip-git-repo-check"],
}

CONTRACT = """{begin}
## Espalier: how to work in this project

This project is built from designs in `{designs}/` (Mermaid flows with rules). The designs are the
source of truth; the Espalier compiler verifies the code against them and nothing is recorded without the
user's approval.

- **Your brief**: `.espalier/build/brief.md` when building, `.espalier/plan/brief.md` when
  planning. Follow it; it says which `@node(...)` goes on which function and which rules need definitions.
- **Never edit the user's own designs** (`{designs}/*.mmd`) on your own. While planning, write only inner layers
  (`{designs}/<flow>/<box>.mmd`) and decisions; no code. If a design looks wrong, say so instead. While building, if the
  design can't be built as written, call `esp_request_design_change` (flow, why, the change you need): you may edit the
  design only once it says design changes are auto-accepted, or after the user allows it.
- **Record lower-level choices as decisions**, never as *stated*: only the user states things. Use the
  `esp_record_decision` tool, or write `%% decision <step>: <topic> = <choice> (filled|assumed|open)`.
- **Compile before you finish**: call the `esp_compile` tool (or run `esp compile`) and fix every problem.
- Tools from the `espalier` MCP server: `esp_brief`, `esp_compile`, `esp_explain`, `esp_questions`,
  `esp_record_decision`, `esp_request_design_change`.
{end}
"""


class AgentError(Exception):
    pass


@dataclass
class Fences:
    agent: str
    stage: str
    args: list[str] = field(default_factory=list)  # flags that put the fences in place
    settings: dict = field(default_factory=dict)  # Claude Code settings (hooks)
    mcp: dict = field(default_factory=dict)  # the esp tool server
    notes: list[str] = field(default_factory=list)  # what is enforced only after the run


@dataclass
class AgentRun:
    agent: str
    stage: str
    root: str
    contract: list[str] = field(default_factory=list)  # files the contract was written to
    fences: Fences | None = None
    args: list[str] = field(default_factory=list)
    started: bool = False
    returncode: int | None = None
    tail: str = ""
    message: str = ""


@node("agent_run")
def run_agent(root: str, agent: str, stage: str, brief: str, designs: str = "design",
              python: str = "python3", agent_args: dict | None = None, model: str = "",
              log_path: str = "") -> AgentRun:
    """Write the contract, fence the agent for this stage, and run it on the brief (or hand off)."""
    if stage not in STAGES:
        raise AgentError(f"stage must be one of {', '.join(STAGES)}, not {stage!r}")
    run = AgentRun(agent=agent, stage=stage, root=root)
    run.contract = write_contract(root, designs)
    which = pick_agent(agent)
    if which == "handoff":
        return hand_off(run, stage)
    fences = fence_claude(root, stage, designs, python) if which == "claude" else fence_codex(root, stage, python)
    return launch(run, fences, brief, (agent_args or {}).get(which), model, log_path)


@node("agent_run.write_contract")
def write_contract(root: str, designs: str) -> list[str]:
    """Put the Espalier section in CLAUDE.md and AGENTS.md, keeping everything else as it was."""
    section = CONTRACT.format(begin=BEGIN, end=END, designs=designs)
    written = []
    for name in CONTRACT_FILES:
        path = Path(root) / name
        old = path.read_text() if path.exists() else ""
        new = with_section(old, section)
        if new != old:
            path.write_text(new)
        written.append(name)
    return written


def with_section(text: str, section: str) -> str:
    """``text`` with its Espalier block replaced by ``section`` (or appended if it has none). A block
    written before the rename (``semantic-os:begin``) is replaced too."""
    for begin, end_mark in ((BEGIN, END), ("<!-- semantic-os:begin", "<!-- semantic-os:end -->")):
        start = text.find(begin)
        end = text.find(end_mark, start) if start >= 0 else -1
        if start >= 0 and end >= 0:
            break
    if start >= 0 and end >= 0:
        stop = end + len(end_mark)
        if text[stop:stop + 1] == "\n":
            stop += 1
        return text[:start] + section + text[stop:]
    if not text:
        return section
    return text.rstrip("\n") + "\n\n" + section


@node("agent_run.pick_agent")
def pick_agent(agent: str) -> str:
    if agent not in AGENTS:
        raise AgentError(f"unknown agent {agent!r}; use one of {', '.join(AGENTS)} (set \"agent\" in espalier.json)")
    choose(agent)
    return agent


@node("agent_run.fence_claude")
def fence_claude(root: str, stage: str, designs: str, python: str) -> Fences:
    """Claude Code: a PreToolUse guard for this stage, a Stop hook that compiles before it may finish, the Espalier tools."""
    esp = f"{shlex.quote(python)} -m espalier"
    where = f"--root {shlex.quote(root)}"
    guard = f"{esp} guard --stage {stage} {where} --designs {shlex.quote(designs)}"
    stop = f"{esp} stop-compile --stage {stage} {where}"
    settings = {"hooks": {
        "PreToolUse": [{"matcher": GUARDED_TOOLS + (READ_GUARDED if stage == "verify" else ""),
                        "hooks": [{"type": "command", "command": guard}]}],
        "Stop": [{"hooks": [{"type": "command", "command": stop}]}],
    }}
    mcp = {"mcpServers": {"espalier": {"command": python, "args": ["-m", "espalier", "mcp", "--root", root]}}}
    return Fences(agent="claude", stage=stage, settings=settings, mcp=mcp, args=[
        "--settings", json.dumps(settings), "--mcp-config", json.dumps(mcp), "--strict-mcp-config",
        "--tools", CLAUDE_TOOLS[stage], "--allowedTools", "mcp__espalier",
    ])


@node("agent_run.fence_codex")
def fence_codex(root: str, stage: str, python: str) -> Fences:
    """Codex: sandboxed to the project folder, with the Espalier tools. It has no tool hooks, so the
    stage's limits are enforced after the run (plan: your layer restored, code changes flagged)."""
    mcp = {"mcpServers": {"espalier": {"command": python, "args": ["-m", "espalier", "mcp", "--root", root]}}}
    args = ["--sandbox", "workspace-write", "-C", root,
            "-c", f"mcp_servers.espalier.command={json.dumps(python)}",
            "-c", f"mcp_servers.espalier.args={json.dumps(['-m', 'espalier', 'mcp', '--root', root])}"]
    notes = ["Codex has no tool hooks: the stage's limits are enforced by compiling after it finishes"]
    return Fences(agent="codex", stage=stage, args=args, mcp=mcp, notes=notes)


@node("agent_run.hand_off")
def hand_off(run: AgentRun, stage: str) -> AgentRun:
    brief = ".espalier/build/brief.md" if stage == "build" else ".espalier/plan/brief.md"
    run.message = (f"Ask your coding agent to follow {brief} (the contract is in CLAUDE.md and AGENTS.md; "
                   "`esp setup` gives it the guard and the Espalier tools), then compile.")
    return run


@node("agent_run.launch")
def launch(run: AgentRun, fences: Fences, brief: str, base: list[str] | None, model: str, log_path: str) -> AgentRun:
    cmd = command(fences, base, model, brief)
    run.fences = fences
    run.args = cmd["args"]
    run.started = True
    run.returncode, run.tail = start(cmd["args"], cmd["stdin"], run.root, log_path)
    return run


@node("agent_run.launch.command")
def command(fences: Fences, base: list[str] | None, model: str, brief: str) -> dict:
    """The command line: the agent's base command, its model, then the fences. The brief is not in
    it; it goes on stdin."""
    args = list(base or DEFAULT_BASE[fences.agent])
    if model:
        args += ["--model", model]
    args += fences.args
    if fences.agent == "codex":
        args.append("-")  # read the prompt from stdin
    return {"args": args, "stdin": brief}


@node("agent_run.launch.run")
def start(args: list[str], brief: str, root: str, log_path: str) -> tuple[int, str]:
    """Run the agent, stream its output to the log, and fail with the end of its output."""
    tail: deque[str] = deque(maxlen=20)
    log = Path(log_path) if log_path else None
    try:
        proc = subprocess.Popen(args, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
    except FileNotFoundError as exc:
        raise AgentError(f"{args[0]} is not installed or not on PATH ({exc})") from exc
    assert proc.stdin and proc.stdout
    proc.stdin.write(brief)
    proc.stdin.close()
    with (log.open("a") if log else _Null()) as fh:
        for line in proc.stdout:
            fh.write(line)
            tail.append(line)
    code = proc.wait()
    text = "".join(tail).strip()
    if code != 0:
        raise AgentError(f"{Path(args[0]).name} exited with code {code}: {text[-600:]}")
    return code, text


class _Null:
    def __enter__(self) -> _Null:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def write(self, _text: str) -> None:
        return None
