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

from espalier.agents import handle, guard, run_agent
from espalier.agents.files import view_file
from espalier.agents.promote import promote
from espalier.agents.browse import browse
from espalier.agents.agent_run import BEGIN, END, AgentError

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
        return {"passed": True, "headline": "COMPILES · 3 of 3 steps verified by rules"}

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
    file_root: str = ""  # the project the file viewer reads from
    browse_home: str = ""  # the fake home folder the folder browser runs in
    promoted: dict = field(default_factory=dict)  # scenario id -> (project root, the scenario's steps before it moved)
    big_line: str = "x" * 99 + "\n"


def run(cases, seed):
    rng = random.Random(seed)
    base = Path(tempfile.gettempdir()) / f"espalier-harness-{seed}"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    world = World(base=base)
    _agent_runs(world, rng, max(16, cases // 4))
    _guard_calls(world, rng, cases * 2)
    _mcp_messages(world, rng, cases)
    _file_views(world, rng, cases)
    _promotions(world, rng, max(24, cases // 3))
    _browsing(world, rng, cases)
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
               "checks/rules.py", ".espalier/build/state.json", "../elsewhere/x.py", "/etc/hosts",
               "designs/sneaky.mmd", "./design/../src/app.py", "CLAUDE.md", "{abs}/design/orders.mmd",
               "{abs}/src/app.py", "checks/harness.py", "checks/helpers.py", "src/checks/rules.py"]


def _guard_calls(world, rng, count):
    roots = {}
    for kind, status in (("plan", "waiting_for_agent"), ("build", "running"), ("verify", "running"),
                         ("isolated", "running"), ("idle", "passed"), ("research", "passed")):
        root = world.base / f"project-{kind}"
        state = root / ".espalier" / {"plan": "plan", "verify": "verify"}.get(kind, "build")
        state.mkdir(parents=True)
        (state / "state.json").write_text(json.dumps({"status": status}))
        if kind == "research":
            (root / "espalier.json").write_text(json.dumps({"code": "src", "designs": "design", "research_mode": True}))
        if kind in ("verify", "isolated"):
            (root / "espalier.json").write_text(json.dumps({"code": "src", "rules": "checks/rules.py",
                                                            "harness": "checks/harness.py", "isolate_checks": True}))
        roots[kind] = root
    for n in range(count):
        tool = GUARD_TOOLS[n % len(GUARD_TOOLS)] if n < len(GUARD_TOOLS) * 3 else rng.choice(GUARD_TOOLS)
        stage = rng.choice(["plan", "build", "verify", "design", "idle", "auto", "auto"])
        root = roots[rng.choice(list(roots))] if stage == "auto" else roots["idle"]
        path = rng.choice(GUARD_PATHS).replace("{abs}", str(root))
        tool_input = {}
        if tool in ("Write", "Edit", "MultiEdit"):
            tool_input = {"file_path": path, "content": "x"}
        elif tool == "NotebookEdit":
            tool_input = {"notebook_path": path}
        elif tool == "Bash":
            tool_input = {"command": rng.choice(["pytest -q", f"echo hi > {path}"])}
        elif tool == "Read":
            tool_input = {"file_path": path}
        elif tool in ("Glob", "Grep"):
            tool_input = {"pattern": "*", **({"path": rng.choice(["src", "checks", "design", "."])} if n % 3 else {})}
        guard({"tool_name": tool, "tool_input": tool_input, "session_id": "s"}, stage=stage, root=str(root))
    # isolation: every stage that has a project with checks, against every kind of path, at least once
    for kind in ("verify", "isolated", "research"):
        for tool in ("Write", "Edit", "Read", "Grep", "Bash"):
            for path in ("checks/rules.py", "checks/helpers.py", "src/app.py", "design/orders/save.mmd", "notes/findings.md",
                         "design/orders.mmd", "README.md", "tests/test_app.py", "src/test_util.py", "design/orders.feature"):
                tool_input = ({"file_path": path, "content": "x"} if tool in ("Write", "Edit") else
                              {"file_path": path} if tool == "Read" else {"pattern": "*", "path": path.split("/")[0]}
                              if tool == "Grep" else {"command": f"cat {path}"})
                guard({"tool_name": tool, "tool_input": tool_input, "session_id": "s"}, stage="auto", root=str(roots[kind]))
                guard({"tool_name": tool, "tool_input": tool_input, "session_id": "s"}, stage="design", root=str(roots[kind]))


def _mcp_messages(world, rng, count):
    backend = world.backend
    for name in [*__import__("espalier.agents.mcp", fromlist=["TOOLS"]).TOOLS, "esp_delete_everything", "esp_build"]:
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
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"esp_nope"}}',
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"esp_compile","arguments":["x"]}}',
        '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"esp_record_decision","arguments":{"flow":"nope","topic":"t","choice":"c"}}}',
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
            name = rng.choice(["esp_brief", "esp_compile", "esp_explain", "esp_questions", "esp_record_decision",
                               "esp_record_decision", "esp_record_decision", "esp_rm"])
            args = {"flow": rng.choice(["orders", "orders.save", "broken"]),
                    "topic": f"topic {n}", "choice": rng.choice(["Postgres", "?", "retry once"]),
                    "origin": rng.choice(["filled", "assumed", "open", "stated", "STATED", "", None])}
            if rng.random() < 0.15:
                args.pop(rng.choice(["topic", "choice"]))
            if rng.random() < 0.3:
                args["step"] = "save"
            message = {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": name, "arguments": args}}
        handle(json.dumps(message), backend)


FILES = {
    "src/app.py": "def main():\n    return 1\n",
    "design/orders.mmd": "%% flow: orders\nflowchart LR\n    a[A] --> b[B]\n",
    "README.md": "# Readme\n",
    ".env": "API_KEY=abc\n",
    "config/prod.yaml": "db: postgres://admin" + ":hunter22" + "@db.internal/app\n",  # split so this file holds no secret
    "notes/keys.txt": "password = \"correct-horse-battery\"\n",
    ".espalier/receipts/orders/receipt.html": "<h1>Receipt</h1>",
    ".espalier/build/log.txt": "round 1: building\n",
    ".espalier/build/brief.md": "# Build brief\n",
    ".espalier/build/state.json": "{\"status\": \"idle\"}",
    ".espalier/plan/before.json": "{}",
    ".git/config": "[core]\n",
}
ASKED = [*FILES, "data/big.log", "../outside.txt", "/etc/hosts", "src/missing.py", "./src/../src/app.py",
         "src/../../escape.py", "/{root}/src/app.py", ".espalier/receipts/../build/state.json"]


def _file_views(world, rng, count):
    root = world.base / "viewer"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    (root / "data").mkdir()
    (root / "data" / "big.log").write_text(world.big_line * 5000)  # 500 KB
    (world.base / "outside.txt").write_text("not yours")
    world.file_root = str(root)
    for n in range(count):
        asked = ASKED[n % len(ASKED)] if n < len(ASKED) * 2 else rng.choice(ASKED)
        view_file(str(root), asked.replace("/{root}", str(root.resolve())))


FEATURE = """Feature: checkout tests
  Background:
    Given a store with two items

  @box:charge_card
  Scenario: declined card
    Given the gateway declines cart "c1"
    When the customer checks out cart "c1"
    Then "Declined?" takes "yes"

  @real
  Scenario: real gateway
    When the customer checks out cart "c2"
    Then it succeeds

  Scenario: slow one
    When 500 carts check out
    Then "Charge card" answers within 200 ms for 95% of runs
"""


def _promotions(world, rng, count):
    from espalier.scenarios import parse_feature
    for n in range(count):
        root = world.base / f"promote{n}"
        (root / "scenarios").mkdir(parents=True)
        (root / "design").mkdir()
        if n % 3 == 0:
            (root / "design" / "checkout.feature").write_text("Feature: checkout\n\n  Scenario: already here\n    Then it succeeds\n")
        (root / "scenarios" / "checkout.feature").write_text(FEATURE)
        scenarios = parse_feature(FEATURE, "scenarios/checkout.feature")
        pick = scenarios[n % len(scenarios)] if n < 9 else rng.choice(scenarios)
        result = {"id": pick.id, "name": pick.name, "tags": pick.tags,
                  "status": rng.choice(["passed", "passed", "passed", "failed", "undefined"]) if n >= 6 else "passed",
                  "flows": rng.choice([["checkout"], ["checkout"], ["checkout", "refunds"], []]) if n >= 6 else ["checkout"],
                  "deterministic": rng.random() > 0.2 if n >= 6 else True,
                  "slowest_ms": rng.choice([3.5, 40.0, 900.0, 2500.0]) if n >= 6 else 12.0}
        world.promoted[pick.id + f"@{n}"] = (str(root), [(s.keyword, s.text) for s in pick.steps], pick.tags)
        promote(str(root), result)


def _browsing(world, rng, count):
    home = world.base / "home"
    for rel in ["projects/shop", "projects/notes", "projects/old-one", "Documents/taxes", ".ssh", "projects/.cache",
                "projects/shop/design"]:
        (home / rel).mkdir(parents=True, exist_ok=True)
    (home / "projects/shop/espalier.json").write_text("{}")
    (home / "projects/old-one/semantic-os.json").write_text("{}")
    (home / "projects/notes/todo.txt").write_text("files are never listed")
    (home / "projects/legacy/app").mkdir(parents=True, exist_ok=True)
    (home / "projects/legacy/app/main.py").write_text("print('an app built elsewhere')\n")
    (home / ".ssh/id_rsa").write_text("never listed")
    outside = world.base / "outside-home"
    (outside / "secret-project").mkdir(parents=True)
    (outside / "secret-project/espalier.json").write_text("{}")
    (home / "projects/escape").symlink_to(outside)
    world.browse_home = str(home)
    asks = ["", "projects", "projects/shop", "projects/legacy", "projects/legacy/app", "Documents", "/etc", "..", "../outside-home", str(outside),
            "projects/escape", "projects/notes/todo.txt", "missing", ".ssh", str(home / "projects"), "~"]
    for n in range(count):
        asked = asks[n % len(asks)] if n < len(asks) * 2 else rng.choice(asks)
        browse(asked, str(home))
