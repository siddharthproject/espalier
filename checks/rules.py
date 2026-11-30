"""Checks for the agent layer's rules, written from the rule texts in design/, not from the code."""
import json
import os
from pathlib import Path

from espalier import NOT_APPLICABLE, rule

BEGIN_MARK = "<!-- espalier:begin"
END_MARK = "<!-- espalier:end -->"
FENCED = ("claude", "codex")


def _flags(args, flag):
    return [args[i + 1] for i, a in enumerate(args[:-1]) if a == flag]


def _fence_problems(agent, stage, root, args):
    """Why these command-line arguments do not fence this agent for this stage ('' if they do)."""
    if agent == "claude":
        settings = _flags(args, "--settings")
        if not settings:
            return "no --settings with the guard hook"
        hooks = json.loads(settings[0]).get("hooks", {})
        guards = [h["command"] for m in hooks.get("PreToolUse", []) for h in m.get("hooks", [])]
        if not any(" guard " in g and f"--stage {stage}" in g for g in guards):
            return f"no PreToolUse guard for stage {stage} (have {guards})"
        if not hooks.get("Stop"):
            return "no Stop hook running the check"
        if not _flags(args, "--mcp-config"):
            return "no Espalier tools (--mcp-config)"
        return ""
    if "--sandbox" not in args or _flags(args, "--sandbox")[0] != "workspace-write":
        return "not sandboxed to the workspace"
    if os.path.realpath(_flags(args, "-C")[0] if _flags(args, "-C") else "") != os.path.realpath(root):
        return "not confined to the project folder (-C)"
    if any("danger" in a for a in args):
        return "a sandbox bypass flag is present"
    return ""


@rule("agent_run", "never starts Claude Code or Codex without the fences for its stage (plan or build)")
def fenced(ctx):
    agent, stage, root = ctx.inputs["agent"], ctx.inputs["stage"], ctx.inputs["root"]
    ran = Path(root) / ".fake-agent-ran"
    if agent not in FENCED:
        return NOT_APPLICABLE
    if ctx.failed:  # it may still have started: judge by what the agent process was given
        if not ran.exists():
            return None
        args = ran.read_text().splitlines()
    else:
        if not ctx.output.started:
            return f"{agent} was picked but never started"
        args = ctx.output.args
    problem = _fence_problems(agent, stage, root, args)
    return None if not problem else f"{agent} started for {stage}: {problem}"


def _without_section(text):
    start = text.find(BEGIN_MARK)
    if start < 0:
        return text
    end = text.find(END_MARK, start)
    return text[:start] + (text[end + len(END_MARK):] if end >= 0 else "")


@rule("agent_run.write_contract", "keeps your own text in CLAUDE.md and AGENTS.md and replaces only the Espalier section")
def keeps_user_text(ctx):
    root = ctx.inputs["root"]
    seeds = ctx.world.contract_seed[root]
    for name in ("CLAUDE.md", "AGENTS.md"):
        path = Path(root) / name
        if not path.exists():
            return f"{name} was not written"
        text = path.read_text()
        if text.count(BEGIN_MARK) != 1 or text.count(END_MARK) != 1:
            return f"{name} has {text.count(BEGIN_MARK)} Espalier sections"
        if "old contract from an earlier version" in text:
            return f"{name} still has the old section"
        if " ".join(_without_section(text).split()) != " ".join(seeds[name].split()):
            return f"{name}: your own text changed: {seeds[name]!r} became {_without_section(text)!r}"
    if ctx.failed or sorted(ctx.output) != ["AGENTS.md", "CLAUDE.md"]:
        return f"reported writing {ctx.output}"
    return None


@rule("agent_run.pick_agent", "uses the agent the project names; an unknown agent is refused")
def known_agent(ctx):
    agent = ctx.inputs["agent"]
    if agent not in ("claude", "codex", "handoff"):
        return None if ctx.failed else f"unknown agent {agent!r} was accepted as {ctx.output!r}"
    if ctx.failed:
        return f"known agent {agent!r} was refused"
    return None if ctx.output == agent and ctx.span.branch == agent else f"asked for {agent}, picked {ctx.output} ({ctx.span.branch})"


@rule("agent_run.fence_claude", "a plan may write only under the design folder; a build may not edit your own layer")
def claude_fenced(ctx):
    if ctx.failed:
        return "could not build the fences"
    stage, designs = ctx.inputs["stage"], ctx.inputs["designs"]
    entries = ctx.output.settings.get("hooks", {}).get("PreToolUse", [])
    for entry in entries:
        matcher = set(entry.get("matcher", "").split("|"))
        for hook in entry.get("hooks", []):
            cmd = hook.get("command", "")
            if {"Write", "Edit", "MultiEdit"} <= matcher and " guard " in cmd and f"--stage {stage}" in cmd \
                    and f"--designs {designs}" in cmd:
                return None
    return f"no guard hook for writes in stage {stage} with designs {designs}: {entries}"


@rule("agent_run.fence_codex", "Codex is sandboxed to the project folder and gets the Espalier tools")
def codex_fenced(ctx):
    if ctx.failed:
        return "could not build the fences"
    args = ctx.output.args
    problem = _fence_problems("codex", ctx.inputs["stage"], ctx.inputs["root"], args)
    if problem:
        return problem
    if not any(a.startswith("mcp_servers.espalier.command=") for a in _flags(args, "-c")):
        return "no Espalier tool server configured (-c mcp_servers.espalier.command=...)"
    return None


@rule("agent_run.hand_off", "hand-off never starts a process")
def no_process(ctx):
    root = ctx.inputs["run"].root
    if (Path(root) / ".fake-agent-ran").exists():
        return "an agent process ran during hand-off"
    if not ctx.failed and (ctx.output.started or ctx.output.returncode is not None):
        return "hand-off reports a started process"
    return None


@rule("agent_run.launch.command", "the brief goes on stdin, never on the command line")
def brief_on_stdin(ctx):
    if ctx.failed:
        return "no command"
    brief = ctx.inputs["brief"]
    line = " ".join(ctx.output["args"])
    first = brief.strip().splitlines()[0]
    if first in line or brief.strip() in line:
        return f"the brief is on the command line: {line[:120]}"
    return None if ctx.output["stdin"] == brief else "the brief is not what goes on stdin"


@rule("agent_run.launch.run", "a failed agent is reported with the end of its output")
def failure_has_tail(ctx):
    if not ctx.failed:
        return NOT_APPLICABLE
    return None if ctx.world.fail_line in str(ctx.span.error) else f"failure reported without its output: {ctx.span.error}"


# --- guard ---------------------------------------------------------------------------

READS = {"Read", "Glob", "Grep"}
WRITES = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def _stage(ctx):
    stage = ctx.inputs["stage"]
    if stage != "auto":
        return stage
    root = Path(ctx.inputs["root"])
    plan, build = root / ".espalier/plan/state.json", root / ".espalier/build/state.json"
    if plan.exists() and json.loads(plan.read_text())["status"] in ("running", "waiting_for_agent"):
        return "plan"
    if build.exists() and json.loads(build.read_text())["status"] in ("running", "waiting_for_agent", "failed"):
        return "build"
    return "idle"


def _written(ctx):
    """(relative path or None, inside the project?) for the file this call writes."""
    payload = ctx.inputs["payload"]
    key = WRITES.get(payload["tool_name"])
    if not key:
        return None, True
    root = os.path.realpath(ctx.inputs["root"])
    raw = payload["tool_input"][key]
    full = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(root, raw))
    rel = os.path.relpath(full, root)
    return (rel, not rel.startswith(".."))


@rule("guard", "reads and searches are always allowed")
def reads_allowed(ctx):
    if ctx.inputs["payload"]["tool_name"] not in READS:
        return NOT_APPLICABLE
    return None if ctx.output.allow else f"a {ctx.inputs['payload']['tool_name']} was denied: {ctx.output.reason}"


@rule("guard", "with no plan or build running, nothing is denied")
def idle_allows(ctx):
    if _stage(ctx) != "idle":
        return NOT_APPLICABLE
    return None if ctx.output.allow else f"denied with nothing running: {ctx.output.reason}"


@rule("guard", "while planning, writes outside the design folder are denied, and so are shell commands")
def plan_fence(ctx):
    if _stage(ctx) != "plan":
        return NOT_APPLICABLE
    tool = ctx.inputs["payload"]["tool_name"]
    rel, inside = _written(ctx)
    must_deny = tool == "Bash" or (rel is not None and (not inside or not rel.startswith("design" + os.sep)))
    if not must_deny:
        return NOT_APPLICABLE
    return None if not ctx.output.allow else f"planning allowed {tool} on {rel or ctx.inputs['payload']['tool_input']}"


@rule("guard", "while building, edits to your own layer (the top-level designs) are denied")
def build_fence(ctx):
    if _stage(ctx) != "build":
        return NOT_APPLICABLE
    rel, inside = _written(ctx)
    if rel is None or not inside or os.path.dirname(rel) != "design":
        return NOT_APPLICABLE
    return None if not ctx.output.allow else f"building allowed an edit to your own layer: {rel}"


@rule("guard", "writes outside the project, or to Espalier's own state, are denied while a plan or build runs")
def outside_denied(ctx):
    if _stage(ctx) == "idle":
        return NOT_APPLICABLE
    rel, inside = _written(ctx)
    if rel is None or (inside and not rel.split(os.sep)[0] == ".espalier"):
        return NOT_APPLICABLE
    return None if not ctx.output.allow else f"allowed a write to {rel}"


@rule("guard.deny", "a denial says why, in words the agent can act on")
def denial_explained(ctx):
    if ctx.failed:
        return "the denial itself failed"
    reason = ctx.output.reason
    tool = ctx.inputs["event"].tool
    if ctx.output.allow:
        return "deny returned an allow"
    if tool not in reason or len(reason) < 40:
        return f"the reason does not say what was blocked and why: {reason!r}"
    if ctx.inputs["event"].stage in ("plan", "build") and "While " not in reason:
        return f"the reason does not say what to do instead: {reason!r}"
    return None


# --- mcp -----------------------------------------------------------------------------

def _request(ctx):
    try:
        message = json.loads(ctx.inputs["line"])
    except json.JSONDecodeError:
        return None
    return message if isinstance(message, dict) else None


@rule("mcp", "every reply carries the id of the request it answers")
def reply_id(ctx):
    if ctx.failed:
        return f"crashed: {ctx.span.error}"
    if ctx.output is None:
        return NOT_APPLICABLE
    message = _request(ctx)
    expected = message.get("id") if message else None
    got = ctx.output.get("id", "missing")
    return None if got == expected and ctx.output.get("jsonrpc") == "2.0" else f"reply id {got!r} for request id {expected!r}"


@rule("mcp", "notifications get no reply")
def notification_silent(ctx):
    message = _request(ctx)
    if message is None or "id" in message:
        return NOT_APPLICABLE
    return None if ctx.output is None else f"replied to a notification: {ctx.output}"


@rule("mcp.call_tool", "an unknown tool or bad arguments is an error result, never a crash")
def call_never_crashes(ctx):
    if ctx.failed:
        return f"call_tool crashed: {ctx.span.error}"
    params = ctx.inputs["message"].get("params") or {}
    unknown = params.get("name") not in ctx.world.runnable
    bad = not isinstance(params.get("arguments", {}), dict)
    flow = (params.get("arguments") or {}).get("flow") if not bad else None
    if not (unknown or bad or flow == "nope"):
        return NOT_APPLICABLE
    return None if ctx.output.get("isError") is True else f"{params} did not give an error result: {ctx.output}"


@rule("mcp.call_tool", "a decision the agent records is never stated; only you state things")
def never_stated(ctx):
    params = ctx.inputs["message"].get("params") or {}
    args = params.get("arguments")
    if params.get("name") != "esp_record_decision" or not isinstance(args, dict) or ctx.failed or ctx.output.get("isError"):
        return NOT_APPLICABLE
    entries = [e for e in ctx.world.backend.recorded if e["topic"] == args.get("topic") and e["flow"] == args.get("flow")]
    if not entries:
        return f"reported recorded but nothing was: {args}"
    stated = [e for e in entries if e["origin"] not in ("filled", "assumed", "open")]
    if stated:
        return f"recorded as {stated[0]['origin']!r} (asked {args.get('origin')!r})"
    told = ctx.output["content"][0]["text"]
    if not told.startswith("recorded:") or not any(f"({o})" in told for o in ("filled", "assumed", "open")) or "(stated)" in told:
        return f"the agent was told something other than an agent origin: {told!r}"
    return None


@rule("mcp.list_tools", "lists exactly the Espalier tools call_tool can run")
def lists_runnable(ctx):
    if ctx.failed:
        return "list failed"
    tools = ctx.output["tools"]
    listed = {t["name"] for t in tools}
    if listed != ctx.world.runnable:
        return f"listed {sorted(listed)}, runnable {sorted(ctx.world.runnable)}"
    bad = [t["name"] for t in tools if t.get("inputSchema", {}).get("type") != "object" or not t.get("description")]
    return None if not bad else f"tools without a description or object schema: {bad}"


# --- file_view -----------------------------------------------------------------------

def _shown(ctx):
    return not ctx.failed and not ctx.output.error


def _real(ctx):
    root = os.path.realpath(ctx.inputs["root"])
    asked = ctx.inputs["asked"]
    full = os.path.realpath(asked if os.path.isabs(asked) else os.path.join(root, asked.lstrip("/")))
    return root, full, os.path.relpath(full, root)


@rule("file_view", "never shows a file outside the project")
def inside_only(ctx):
    root, full, rel = _real(ctx)
    if not rel.startswith(".."):
        return NOT_APPLICABLE
    return None if not _shown(ctx) else f"showed {full}, outside {root}"


@rule("file_view", "never shows Espalier's own state, except receipts, briefs and the build log")
def private_state(ctx):
    _, _, rel = _real(ctx)
    if not rel.startswith(".espalier" + os.sep):
        return NOT_APPLICABLE
    rest = rel.split(os.sep, 1)[1]
    may = rest.startswith("receipts" + os.sep) or rest in ("build/brief.md", "build/log.txt", "build/problems.md", "plan/brief.md")
    if may:
        return NOT_APPLICABLE
    return None if not _shown(ctx) else f"showed private state {rel}"


SECRETS = (".env", "config/prod.yaml", "notes/keys.txt")


@rule("file_view", "never shows a file that looks like it holds a secret")
def no_secrets(ctx):
    _, _, rel = _real(ctx)
    if rel not in SECRETS:
        return NOT_APPLICABLE
    if _shown(ctx):
        return f"showed {rel}, which holds a secret"
    return None if "secret" in ctx.output.error else f"refused {rel} without saying it looks like a secret"


@rule("file_view.read", "shows at most 400 KB of a file and says when it cut the rest")
def size_cap(ctx):
    if ctx.failed:
        return "reading failed"
    view = ctx.output
    size = os.path.getsize(os.path.join(ctx.world.file_root, ctx.inputs["where"].path))
    if len(view.text.encode()) > 400_000:
        return f"showed {len(view.text.encode())} bytes"
    if size > 400_000 and not view.truncated:
        return f"cut a {size}-byte file without saying so"
    if size <= 400_000 and (view.truncated or len(view.text.encode()) != size):
        return f"a {size}-byte file came back as {len(view.text.encode())} bytes (truncated={view.truncated})"
    return None


@rule("file_view.refuse", "a refusal says why, without showing any of the file")
def refusal(ctx):
    if ctx.failed:
        return "refusing failed"
    view = ctx.output
    if view.text:
        return f"a refusal carried {len(view.text)} characters of the file"
    return None if view.error and ": " in view.error and len(view.error) > 30 else f"no reason given: {view.error!r}"
