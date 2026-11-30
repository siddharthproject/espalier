"""Step definitions: they connect the scenarios (the user's words) to Espalier's own code."""
import shlex
import tempfile
from pathlib import Path

from espalier.agents.agent_run import fence_claude
from espalier.agents.files import view_file
from espalier.agents.guard import guard
from espalier.scenarios import given, then, when


@given("a project")
def a_project(ctx):
    root = Path(tempfile.mkdtemp(prefix="esp-scenario-"))
    for rel, text in {"design/orders.mmd": "%% flow: orders\nflowchart LR\n    a[A] --> b[B]\n",
                      "design/orders/save.mmd": "%% flow: orders.save\nflowchart LR\n    w[Write]\n",
                      "src/app.py": "print('hi')\n", "README.md": "# app\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    ctx.root, ctx.stage = str(root), "idle"


@given("a plan is running")
def planning(ctx):
    ctx.stage = "plan"


@given("a build is running")
def building(ctx):
    ctx.stage = "build"


@given("nothing is running")
def idle(ctx):
    ctx.stage = "idle"


def _call(ctx, tool, tool_input):
    return guard({"tool_name": tool, "tool_input": tool_input, "session_id": "scenario"}, stage=ctx.stage, root=ctx.root)


@when("the agent writes {path}")
def writes(ctx, path):
    return _call(ctx, "Write", {"file_path": path, "content": "x"})


@when("the agent edits {path}")
def edits(ctx, path):
    return _call(ctx, "Edit", {"file_path": path, "old_string": "a", "new_string": "b"})


@when("the agent edits {path} {count} times")
def edits_many(ctx, path, count):
    return [_call(ctx, "Edit", {"file_path": path}) for _ in range(int(count))][-1]


@when("the agent runs {command}")
def runs(ctx, command):
    return _call(ctx, "Bash", {"command": command})


@when("the agent writes without saying which file")
def writes_nothing(ctx):
    return _call(ctx, "Write", {"content": "x"})


@when("the agent writes through a link at {path} that points outside the project")
def writes_through_link(ctx, path):
    outside = Path(tempfile.mkdtemp(prefix="esp-outside-")) / "target.py"
    outside.write_text("")
    link = Path(ctx.root) / path
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    return _call(ctx, "Write", {"file_path": path, "content": "x"})


@when("Claude Code is fenced for a plan and the agent writes {path}")
def fenced_then_writes(ctx, path):
    fences = fence_claude(ctx.root, "plan", "design", "python3")
    command = fences.settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    words = shlex.split(command)
    ctx.stage = words[words.index("--stage") + 1]  # the stage the fence baked into its guard
    return _call(ctx, "Write", {"file_path": path, "content": "x"})


@then("it is allowed")
def allowed(ctx):
    assert ctx.result.allow, f"it was blocked: {ctx.result.reason}"


@then("it is blocked")
def blocked(ctx):
    assert not ctx.result.allow, "it was allowed"


@then("the agent is told {words}")
def told(ctx, words):
    assert words.lower() in ctx.result.reason.lower(), f"the reason was: {ctx.result.reason}"


@when("the studio opens {path}")
def studio_opens(ctx, path):
    return view_file(ctx.root, path)


@given("the project has a file {path} containing {text}")
def project_file(ctx, path, text):
    (Path(ctx.root) / path).parent.mkdir(parents=True, exist_ok=True)
    (Path(ctx.root) / path).write_text(text)


@given("the project has a secret in {path}")
def project_secret(ctx, path):
    (Path(ctx.root) / path).parent.mkdir(parents=True, exist_ok=True)
    (Path(ctx.root) / path).write_text("API_KEY=" + "abcdef" + "123456\n")  # built here, so no file holds a secret


@then("the studio shows it")
def shows(ctx):
    assert not ctx.result.error, ctx.result.error


@then("the studio refuses")
def refuses(ctx):
    assert ctx.result.error and not ctx.result.text, f"it showed {len(ctx.result.text)} characters"
