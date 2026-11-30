"""Test world for the agent layer: throwaway project folders, a fake agent, a fake project backend.

The fake agent is a real process (so launching, streaming and failing are exercised for real).
It records the arguments it was started with, reads the brief on stdin, and fails when the brief
says PLEASE FAIL.
"""
import json
import random
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from semantic_os.agents import handle, guard, run_agent
from semantic_os.agents.agent_run import BEGIN, END, AgentError

FAKE_AGENT = """import pathlib, sys
brief = sys.stdin.read()
pathlib.Path(".fake-agent-ran").write_text("\\n".join(sys.argv[1:]))
print("fake agent read", len(brief), "chars")
if "PLEASE FAIL" in brief:
    print("giving up: the check still fails")
    sys.exit(3)
print("done")
"""
FAIL_LINE = "giving up: the check still fails"
USER_TEXT = ["# My project\n\nUse tabs.\n", "Notes for agents:\n- be brief\n", "## Team rules\n\nNo force pushes.\n"]
OLD_SECTION = f"{BEGIN}\nold contract from an earlier version\n{END}\n"


@dataclass
class FakeBackend:
    recorded: list = field(default_factory=list)

    def brief(self):
        return "# Build brief\nAnnotate each step."

    def check(self, flow):
        if flow == "broken":
            return {"passed": False, "problems": ["Charge card: no code is annotated"]}
        return {"passed": True, "headline": "PASS · 3 of 3 steps checked by rules"}

    def explain(self, flow):
        return f"{flow or 'all flows'}: your design"

    def questions(self):
        return []

    def record_decision(self, flow, topic, choice, step, origin, options):
        if flow == "nope":
            raise ValueError("no design named 'nope'")
        entry = {"flow": flow, "topic": topic, "choice": choice, "step": step, "origin": origin, "options": options}
        self.recorded.append(entry)
        return {"text": f"{topic} = {choice}", "origin": origin}


@dataclass
class World:
    base: Path
    contract_seed: dict = field(default_factory=dict)  # root -> {file: the user's own text}
    fail_line: str = FAIL_LINE
    backend: FakeBackend = field(default_factory=FakeBackend)
    runnable: set = field(default_factory=set)  # tool names call_tool actually runs


def run(cases, seed):
    rng = random.Random(seed)
    base = Path(tempfile.gettempdir()) / f"sos-agents-harness-{seed}"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    world = World(base=base)
    _agent_runs(world, rng, max(16, cases // 4))
    _guard_calls(world, rng, cases * 2)
    _mcp_messages(world, rng, cases)
    return world


def _agent_runs(world, rng, count):
    fake = world.base / "fake_agent.py"
    fake.write_text(FAKE_AGENT)
    agent_args = {"claude": [sys.executable, str(fake)], "codex": [sys.executable, str(fake)]}
    for n in range(count):
        root = world.base / f"run{n}"
        root.mkdir()
        seeds = {}
        for name in ("CLAUDE.md", "AGENTS.md"):
            shape = rng.choice(["none", "plain", "old_section_end", "old_section_middle"])
            user = rng.choice(USER_TEXT)
            if shape == "plain":
                (root / name).write_text(user)
            elif shape == "old_section_end":
                (root / name).write_text(user + "\n" + OLD_SECTION)
            elif shape == "old_section_middle":
                (root / name).write_text(user + "\n" + OLD_SECTION + "\nMore of my own notes.\n")
                user += "\nMore of my own notes.\n"
            seeds[name] = user if shape != "none" else ""
        world.contract_seed[str(root)] = seeds
        agent = ["claude", "codex", "handoff", "gpt-9"][n % 4] if n < 8 else rng.choice(["claude", "codex", "handoff", "claude", "codex", "nobody"])
        stage = rng.choice(["plan", "build"])
        brief = f"# Brief {n}\nBuild the checkout flow.\n" + ("PLEASE FAIL\n" if n % 5 == 1 else "")
        for _ in range(2 if n % 3 == 0 else 1):  # sometimes run twice: the contract must not pile up
            try:
                run_agent(str(root), agent, stage, brief, designs="design", python=sys.executable,
                          agent_args=agent_args, model=rng.choice(["", "sonnet"]), log_path=str(root / "log.txt"))
            except AgentError:
                pass


GUARD_TOOLS = ["Read", "Glob", "Grep", "Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "TodoWrite", "Task"]
GUARD_PATHS = ["design/orders.mmd", "design/orders/save.mmd", "design/orders/save/write.mmd", "src/app.py",
               "checks/rules.py", ".semantic-os/build/state.json", "../elsewhere/x.py", "/etc/hosts",
               "designs/sneaky.mmd", "./design/../src/app.py", "CLAUDE.md", "{abs}/design/orders.mmd",
               "{abs}/src/app.py"]


def _guard_calls(world, rng, count):
    roots = {}
    for kind, status in (("plan", "waiting_for_agent"), ("build", "running"), ("idle", "passed")):
        root = world.base / f"project-{kind}"
        state = root / ".semantic-os" / ("plan" if kind == "plan" else "build")
        state.mkdir(parents=True)
        (state / "state.json").write_text(json.dumps({"status": status}))
        roots[kind] = root
    for n in range(count):
        tool = GUARD_TOOLS[n % len(GUARD_TOOLS)] if n < len(GUARD_TOOLS) * 3 else rng.choice(GUARD_TOOLS)
        stage = rng.choice(["plan", "build", "idle", "auto"])
        root = roots[rng.choice(list(roots))] if stage == "auto" else roots["idle"]
        path = rng.choice(GUARD_PATHS).replace("{abs}", str(root))
        tool_input = {}
        if tool in ("Write", "Edit", "MultiEdit"):
            tool_input = {"file_path": path, "content": "x"}
        elif tool == "NotebookEdit":
            tool_input = {"notebook_path": path}
        elif tool == "Bash":
            tool_input = {"command": rng.choice(["pytest -q", f"echo hi > {path}"])}
        elif tool in ("Read", "Glob", "Grep"):
            tool_input = {"file_path": path, "pattern": "*"}
        guard({"tool_name": tool, "tool_input": tool_input, "session_id": "s"}, stage=stage, root=str(root))


def _mcp_messages(world, rng, count):
    backend = world.backend
    for name in [*__import__("semantic_os.agents.mcp", fromlist=["TOOLS"]).TOOLS, "sos_delete_everything", "sos_build"]:
        reply = handle(json.dumps({"jsonrpc": "2.0", "id": f"probe-{name}", "method": "tools/call",
                                   "params": {"name": name, "arguments": {"flow": "orders", "topic": f"probe {name}", "choice": "x"}}}), backend)
        if not reply["result"]["content"][0]["text"].startswith("unknown tool"):
            world.runnable.add(name)
    fixed = [
        '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}',
        '{"jsonrpc":"2.0","id":"a","method":"initialize","params":{}}',
        '{"jsonrpc":"2.0","method":"notifications/initialized"}',
        '{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
        '{"jsonrpc":"2.0","id":2,"method":"ping"}',
        'not json at all',
        '[1, 2]',
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"sos_nope"}}',
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"sos_check","arguments":["x"]}}',
        '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"sos_record_decision","arguments":{"flow":"nope","topic":"t","choice":"c"}}}',
    ]
    for line in fixed:
        handle(line, backend)
    for n in range(count):
        mid = rng.choice([n, f"req-{n}"])
        pick = rng.random()
        if pick < 0.1:
            message = {"jsonrpc": "2.0", "method": rng.choice(["notifications/initialized", "notifications/cancelled"])}
        elif pick < 0.2:
            message = {"jsonrpc": "2.0", "id": mid, "method": "tools/list"}
        elif pick < 0.25:
            message = {"jsonrpc": "2.0", "id": mid, "method": rng.choice(["resources/list", "prompts/list"])}
        else:
            name = rng.choice(["sos_brief", "sos_check", "sos_explain", "sos_questions", "sos_record_decision",
                               "sos_record_decision", "sos_record_decision", "sos_rm"])
            args = {"flow": rng.choice(["orders", "orders.save", "broken"]),
                    "topic": f"topic {n}", "choice": rng.choice(["Postgres", "?", "retry once"]),
                    "origin": rng.choice(["filled", "assumed", "open", "stated", "STATED", "", None])}
            if rng.random() < 0.15:
                args.pop(rng.choice(["topic", "choice"]))
            if rng.random() < 0.3:
                args["step"] = "save"
            message = {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": name, "arguments": args}}
        handle(json.dumps(message), backend)
