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
    verify = root / ".espalier/verify/state.json"
    if plan.exists() and json.loads(plan.read_text())["status"] in ("running", "waiting_for_agent"):
        return "plan"
    if verify.exists() and json.loads(verify.read_text())["status"] in ("running", "waiting_for_agent"):
        return "verify"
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


def _config(ctx):
    root = Path(ctx.inputs["root"])
    for name in ("espalier.json", "semantic-os.json"):
        if (root / name).is_file():
            return json.loads((root / name).read_text())
    return {}


def _read_path(ctx):
    """(relative path or None, inside?) for the file or folder a read or search names."""
    tool_input = ctx.inputs["payload"]["tool_input"]
    raw = tool_input.get("file_path") if ctx.inputs["payload"]["tool_name"] == "Read" else tool_input.get("path")
    if not raw:
        return None, True
    root = os.path.realpath(ctx.inputs["root"])
    rel = os.path.relpath(os.path.realpath(raw if os.path.isabs(raw) else os.path.join(root, raw)), root)
    return rel, not rel.startswith("..")


def _reads_code(ctx):
    tool = ctx.inputs["payload"]["tool_name"]
    rel, inside = _read_path(ctx)
    code = str(_config(ctx).get("code", "src")).strip("/")
    if rel is None:
        return tool in ("Grep", "Glob")
    return not inside or rel == "." or rel == code or rel.startswith(code + os.sep)


def _check_files(ctx):
    cfg = _config(ctx)
    return [str(cfg.get(k, d)).strip("/") for k, d in (("rules", "checks/rules.py"), ("harness", "checks/harness.py"),
                                                      ("steps", "checks/steps.py"))]


def _is_check(rel, ctx):
    files = _check_files(ctx)
    folders = {os.path.dirname(f) for f in files} - {""}
    return rel in files or any(rel.startswith(f + os.sep) for f in folders)


@rule("guard", "reads and searches are always allowed, except reading the code while verifying")
def reads_allowed(ctx):
    if ctx.inputs["payload"]["tool_name"] not in READS:
        return NOT_APPLICABLE
    if _stage(ctx) == "verify" and _reads_code(ctx):
        return None if not ctx.output.allow else f"the verifier was allowed to read the code: {_read_path(ctx)[0] or 'a search of everything'}"
    return None if ctx.output.allow else f"a {ctx.inputs['payload']['tool_name']} was denied: {ctx.output.reason}"


@rule("guard", "in research mode with nothing running, writes to the code, the designs or the checks are denied, and everything else is allowed")
def research_fence(ctx):
    if _stage(ctx) != "idle" or not _config(ctx).get("research_mode"):
        return NOT_APPLICABLE
    tool = ctx.inputs["payload"]["tool_name"]
    rel, inside = _written(ctx)
    if tool in READS or tool == "Bash" or rel is None or not inside:
        return None if ctx.output.allow else f"research mode denied {tool} on {rel}: {ctx.output.reason}"
    cfg = _config(ctx)
    code, designs = str(cfg.get("code", "src")).strip("/"), str(cfg.get("designs", "design")).strip("/")
    fenced = rel == code or rel.startswith(code + os.sep) or rel.startswith(designs + os.sep) or _is_check(rel, ctx)
    if fenced:
        return None if not ctx.output.allow else f"research mode allowed a write to {rel}"
    return None if ctx.output.allow else f"research mode denied a note: {rel}: {ctx.output.reason}"


@rule("guard", "while building or designing, Python test files are not written: tests are scenarios in the design")
def no_python_tests(ctx):
    if _stage(ctx) not in ("build", "design"):
        return NOT_APPLICABLE
    rel, inside = _written(ctx)
    if rel is None or not inside:
        return NOT_APPLICABLE
    name = os.path.basename(rel)
    is_test = name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
                                        or rel.startswith("tests" + os.sep) or (os.sep + "tests" + os.sep) in (os.sep + rel))
    if not is_test:
        return NOT_APPLICABLE
    return None if not ctx.output.allow else f"a Python test was written: {rel}"


@rule("guard", "while building with isolation on, the checks cannot be changed")
def build_isolation(ctx):
    if _stage(ctx) != "build" or not _config(ctx).get("isolate_checks"):
        return NOT_APPLICABLE
    rel, inside = _written(ctx)
    if rel is None or not inside or not _is_check(rel, ctx):
        return NOT_APPLICABLE
    return None if not ctx.output.allow else f"the builder was allowed to change a check: {rel}"


@rule("guard", "while designing in conversation, everything is allowed except writing the project's code, checks or Python tests, writing outside the project, and writing Espalier's own state")
def design_fence(ctx):
    if _stage(ctx) != "design":
        return NOT_APPLICABLE
    tool = ctx.inputs["payload"]["tool_name"]
    rel, inside = _written(ctx)
    if tool in READS or tool == "Bash" or rel is None:
        return None if ctx.output.allow else f"designing denied {tool}: {ctx.output.reason}"
    code = str(_config(ctx).get("code", "src")).strip("/")
    name = os.path.basename(rel)
    py_test = name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
                                        or rel.startswith("tests" + os.sep) or (os.sep + "tests" + os.sep) in (os.sep + rel))
    fenced = not inside or rel.split(os.sep)[0] == ".espalier" or rel == code or rel.startswith(code + os.sep) \
        or _is_check(rel, ctx) or py_test
    if fenced:
        return None if not ctx.output.allow else f"designing allowed a write to {rel}"
    return None if ctx.output.allow else f"designing denied {rel}: {ctx.output.reason}"


@rule("guard", "while verifying, only the checks can be written, the code cannot be read, and shell commands are denied")
def verify_fence(ctx):
    if _stage(ctx) != "verify":
        return NOT_APPLICABLE
    tool = ctx.inputs["payload"]["tool_name"]
    rel, inside = _written(ctx)
    if tool == "Bash":
        return None if not ctx.output.allow else "the verifier was allowed a shell command"
    if tool in READS:
        return NOT_APPLICABLE if not _reads_code(ctx) else (None if not ctx.output.allow else "the verifier read the code")
    if rel is None:
        return NOT_APPLICABLE
    if inside and _is_check(rel, ctx):
        return None if ctx.output.allow else f"the verifier could not write a check: {rel}: {ctx.output.reason}"
    return None if not ctx.output.allow else f"the verifier was allowed to write {rel}"


@rule("guard", "with no plan, build or verification running and research mode off, nothing is denied")
def idle_allows(ctx):
    if _stage(ctx) != "idle" or _config(ctx).get("research_mode"):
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


@rule("guard", "writes outside the project, or to Espalier's own state, are denied while a plan, build or verification runs")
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


# --- promote ---------------------------------------------------------------------------------

def _would_refuse(result):
    return [why for why, bad in (
        ("real", any(t in ("real", "integration", "staging", "e2e") for t in result.get("tags", []))),
        ("flows", len(result.get("flows") or []) != 1),
        ("status", result.get("status") != "passed"),
        ("deterministic", not result.get("deterministic")),
        ("slow", float(result.get("slowest_ms", 0)) > 2000),
    ) if bad]


def _moved(ctx):
    return not ctx.failed and ctx.output.moved


@rule("promote", "never moves a test that needs real services into the compiler")
def no_real(ctx):
    if "real" not in _would_refuse(ctx.inputs["result"]):
        return NOT_APPLICABLE
    return "moved a test that needs real services" if _moved(ctx) else None


@rule("promote", "never moves a test that runs through more than one flow")
def one_flow(ctx):
    if "flows" not in _would_refuse(ctx.inputs["result"]):
        return NOT_APPLICABLE
    return f"moved a test that ran through {ctx.inputs['result'].get('flows')}" if _moved(ctx) else None


@rule("promote", "never moves a test that has not passed, or that gave different results on two runs")
def passed_twice(ctx):
    bad = {"status", "deterministic"} & set(_would_refuse(ctx.inputs["result"]))
    if not bad:
        return NOT_APPLICABLE
    return f"moved a test that is not passing reliably ({', '.join(sorted(bad))})" if _moved(ctx) else None


@rule("promote", "never moves a test slower than the compiler's budget of 2 seconds")
def budget(ctx):
    if "slow" not in _would_refuse(ctx.inputs["result"]):
        return NOT_APPLICABLE
    return f"moved a test that took {ctx.inputs['result']['slowest_ms']} ms" if _moved(ctx) else None


@rule("promote.move", "the scenario lands in its flow's feature file with the same steps, and leaves its old place")
def lands_unchanged(ctx):
    from espalier.scenarios import parse_feature
    if ctx.failed:
        return f"moving failed: {ctx.span.error}"
    root, flow = Path(ctx.inputs["root"]), ctx.inputs["flow"]
    file, name = ctx.inputs["scenario_id"].split("::", 1)
    before = next(v for k, v in ctx.world.promoted.items() if k.startswith(ctx.inputs["scenario_id"] + "@") and v[0] == str(root))
    dest = root / "design" / f"{flow}.feature"
    if not dest.exists():
        return f"{dest} was not written"
    landed = [s for s in parse_feature(dest.read_text()) if s.name == name]
    if len(landed) != 1:
        return f"“{name}” appears {len(landed)} times in {dest.name}"
    if [(s.keyword, s.text) for s in landed[0].steps] != before[1] or landed[0].tags != before[2]:
        return f"“{name}” changed on the way: {[(s.keyword, s.text) for s in landed[0].steps]} vs {before[1]}"
    source = root / file
    if source.exists() and any(s.name == name for s in parse_feature(source.read_text())):
        return f"“{name}” is still in {file}"
    if (root / "design" / f"{flow}.feature").read_text().count("Scenario: already here") > 1:
        return "an existing compiler scenario was duplicated"
    return None


@rule("promote.refuse", "a refusal names every reason at once")
def every_reason(ctx):
    if ctx.failed:
        return "refusing failed"
    reasons = ctx.inputs["found"].reasons
    message = ctx.output.message
    if ctx.output.moved:
        return "a refusal reported a move"
    missing = [r for r in reasons if r not in message]
    return None if reasons and not missing else f"the refusal left out: {missing or 'any reason'}"


# --- browse ----------------------------------------------------------------------------------

def _home(ctx):
    return os.path.realpath(ctx.inputs["home"])


def _listed(ctx):
    return [] if ctx.failed else [ctx.output.path, *[f.path for f in ctx.output.folders]]


@rule("browse", "only lists folders inside your home folder")
def browse_inside_home(ctx):
    if ctx.failed:
        return f"browsing failed: {ctx.span.error}"
    home = _home(ctx)
    outside = [p for p in _listed(ctx) if not (os.path.realpath(p) == home or os.path.realpath(p).startswith(home + os.sep))]
    return None if not outside else f"listed folders outside home: {outside[:3]}"


@rule("browse", "never lists files, only folders")
def browse_no_files(ctx):
    if ctx.failed:
        return NOT_APPLICABLE
    files = [f.path for f in ctx.output.folders if not os.path.isdir(f.path)]
    return None if not files else f"listed files: {files[:3]}"


@rule("browse", "never lists hidden folders")
def browse_no_hidden(ctx):
    if ctx.failed:
        return NOT_APPLICABLE
    hidden = [f.name for f in ctx.output.folders if f.name.startswith(".")]
    return None if not hidden else f"listed hidden folders: {hidden}"


@rule("browse", "marks a folder as a project only when it has espalier.json, or the older semantic-os.json")
def browse_marks_projects(ctx):
    if ctx.failed:
        return NOT_APPLICABLE
    def is_project(p):
        return os.path.isfile(os.path.join(p, "espalier.json")) or os.path.isfile(os.path.join(p, "semantic-os.json"))
    wrong = [f.name for f in ctx.output.folders if f.project != is_project(f.path)]
    if ctx.output.project != is_project(ctx.output.path):
        wrong.append("(the folder itself)")
    return None if not wrong else f"marked wrongly: {wrong}"


@rule("browse", "says whether the listed folder holds code that could be imported (a Python file or project file in it, or Python files in its src folder), without listing the files or looking inside other folders")
def browse_says_code(ctx):
    if ctx.failed:
        return NOT_APPLICABLE
    p = ctx.output.path
    names = os.listdir(p) if os.path.isdir(p) else []
    src = os.path.join(p, "src")
    has = any(n.endswith(".py") and os.path.isfile(os.path.join(p, n)) for n in names) or any(
        n in names for n in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")) or (
        os.path.isdir(src) and any(x.endswith(".py") for x in os.listdir(src)))
    if ctx.output.code != has:
        return f"said code={ctx.output.code} for {p}, but it {'has' if has else 'has no'} Python files"
    return None if all(not f.name.endswith(".py") for f in ctx.output.folders) else "a Python file was listed"


@rule("browse.refuse", "a refusal starts you back at your home folder and says why")
def browse_refusal(ctx):
    if ctx.failed:
        return "refusing failed"
    if os.path.realpath(ctx.output.path) != _home(ctx):
        return f"a refusal listed {ctx.output.path}, not home"
    return None if "not a folder inside your home folder" in ctx.output.message else f"no reason: {ctx.output.message!r}"
