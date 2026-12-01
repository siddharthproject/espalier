"""The ``esp`` command: design, write code against the design, compile it, keep versions.

    esp init [DIR] --flow checkout --code src     start a project
    esp studio                                    open the web studio
    esp status                                    drafts, last compiles, build, versions
    esp show [--flow F]                           the draft design and what changed
    esp ask "add a fraud check before approve"    change the draft in plain words
    esp add-step "Notify customer" --after approve
    esp rename approve "Approve refund"   |  esp remove review  |  esp connect a b [--label yes]
    esp rule approve "never approves more than the charge"   (no step: a rule for the flow)
    esp rename-id approve approve_refund  |  esp label fraud_check approve ok  |  esp mark fraud_check decision
    esp flow accept_invite                        add a flow (a separate request)
    esp brief | esp scaffold                      the contract for code | failing stubs for unwritten rules
    esp undo | esp discard                        step back one edit | drop the whole draft
    esp build [--agent claude|codex] [--handoff]  build the draft with Claude Code, Codex, or your own agent
    esp compile [--flow F]                        compile the code against the design now (writes a receipt)
    esp build --compile                           after a hand-off: compile the agent's work
    esp approve -m "why" | esp reject             record the compiled build as a version (a commit), or not
    esp versions | esp rollback N

Lower layers (how each box works; mostly filled in by the agent, always compiled the same way):

    esp plan [--ask | --auto] [--handoff]        the agent fills in inner layers and decisions, no code
    esp setup [claude|codex]                      give your own agent the contract, the guard and the Espalier tools
    esp mutate [--flow F]                         plant small bugs in each box and show what the compile misses
    esp test [NAME] | --list | new "what to test" run tests on demand, or write one from a description
    esp test keep|promote|delete|resolve NAME    keep a run-once test, move one into the compiler, …
    esp plan --compile                           after a hand-off: compile the plan
    esp explain                                  your design, and what is inside each box, by who decided it
    esp questions | esp answer 1 2 | esp answer 1 "ship what is in stock" | esp answer 1 --agent | --reject
    esp keep "retries"                           make the agent's decision yours
    esp decide "storage = Postgres" --step charge_card    state a lower-level decision yourself

``--flow`` can be left out when the project has one flow.
"""
from __future__ import annotations

import re
import argparse
import json
import os
import sys
from pathlib import Path

from espalier.design import DesignError
from espalier.workspace import Project, WorkspaceError


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.command:  # plain `esp`: where you are, and the one next step
        try:
            root = _find_root(Path(args.project))
        except WorkspaceError:
            print(_START_HERE)
            return 0
        return _print_next(Project(root))
    try:
        return _run(args)
    except (WorkspaceError, DesignError) as exc:
        print(f"esp: {exc}", file=sys.stderr)
        return 1


def _compile_hints(result: dict) -> None:
    """After a compile: the warnings on screen (they were only in the receipt), and what "no rule" means."""
    for w in result.get("warnings", [])[:6]:
        print(f"  ⚠ {w}")
    import re as _re
    m = _re.search(r"(\d+) ran with no rule", result.get("summary") or "")
    if m and result.get("passed"):
        print(f"  {m.group(1)} step(s) have no rule yet: compiling shows they ran in the designed order, not that they did "
              "the right thing. Add one: esp rule \"what it must do\" --step <step>")


_START_HERE = """Espalier: design what it should do, write the code against it, and compile to know it behaves.

You're not in an Espalier project. Start one:

  esp new my-service "a service that reminds people about their todos"
        a new project; Espalier drafts the design from your words (or leave the words out and draw it)
  esp import path/to/existing/code
        bring in a project built elsewhere: Espalier reads the code and writes the design, markers and harness
  esp studio
        the same, in the browser

Every project goes: Design → Build → Compile → Version. In a project, `esp` tells you the next step."""


def _print_next(project: Project) -> int:
    life = project.lifecycle()
    marks = {"done": "✓", "now": "▶", "later": "·", "optional": "○"}
    print(f"{project.root.name}: " + "  →  ".join(f"{marks[s['state']]} {s['title']}" for s in life["stages"]))
    for s in life["stages"]:
        print(f"  {marks[s['state']]} {s['title']:<9} {s['summary']}")
    n = life["next"]
    print(f"\nNext: {n['label']}. {n['why'][:1].upper() + n['why'][1:]}.\n  {n['cli']}")
    return 0


def _run(args: argparse.Namespace) -> int:
    if args.command in ("design", "talk"):
        project = Project(_find_root(Path(args.project)))
        talk = project.conversation("build" if getattr(args, "build", False) else "design", resume=args.resume)
        if not talk["command"]:
            print(f"With your own agent, give it this to start the conversation ({talk['prompt_file']}):\n\n{talk['prompt']}")
            return 0
        print(f"Starting a {talk['stage']} conversation with {talk['agent']} in {project.root.name}…")
        os.chdir(project.root)
        os.execvp("sh", ["sh", "-c", talk["command"]])
    if args.command == "next":
        return _print_next(Project(_find_root(Path(args.project))))
    if args.command == "import":
        from espalier.importer import analyze, apply, render_preview
        plan = analyze(Path(args.dir), entry=args.entry, flow=args.flow)
        if not args.yes or plan.entry is None:
            print(render_preview(plan))
        if plan.entry is None:
            return 1
        if not args.yes:
            print("\nNothing was written. To import: esp import" + (f" {args.dir}" if args.dir != "." else "") +
                  (f" --entry {args.entry}" if args.entry else "") + " --yes")
            return 0
        result = apply(plan)
        print("\n" + result["message"])
        if not result["ok"]:
            return 1
        for t in result.get("todo", []):
            print(f"  to do: {t}")
        print("\nNext: esp compile   (then `esp` shows where the project stands)")
        return 0
    if args.command == "new":
        target = Path(args.name)
        if target.exists() and any(target.iterdir()):
            raise WorkspaceError(f"{target} already has files. To bring existing code in, use: esp import {target}")
        project = Project.init(target, flow=args.flow or target.name.replace("-", "_"), code=args.code)
        flow = project.flows()[0]
        print(f"Created {project.root}")
        print(f"  design/{flow}.mmd   the design (empty until you describe or draw it)")
        print(f"  espalier.json      settings (code goes in {project.config['code']}/)")
        if args.describe:
            project.brief_path().parent.mkdir(parents=True, exist_ok=True)
            project.brief_path().write_text(f"# What it should do\n\n{args.describe}\n")
            print(f"  {project.brief_path().relative_to(project.root)}     your description, kept as the first research note")
            try:
                result = project.ask(flow, f"Draft the first design for this: {args.describe}")
                print(f"\nDrafted the design from your words{': ' + result['note'] if result.get('note') else ''}.")
            except WorkspaceError as exc:
                print(f"\nCouldn't draft the design automatically ({exc}).\nDraw it in the studio (esp studio) or add steps: esp add-step \"...\"")
        print()
        return _print_next(project)
    if args.command == "init":
        from espalier.importer import _py_files
        has_code = [p for p in _py_files(Path(args.dir).resolve()) if ".espalier" not in p.parts][:1] if Path(args.dir).exists() else []
        if has_code and not args.empty:
            raise WorkspaceError(f"{Path(args.dir).resolve()} already has code. To bring it in with a design drawn from the code, "
                                 f"run: esp import {args.dir}\n(or start an empty design next to it anyway: esp init --empty)")
        project = Project.init(Path(args.dir), flow=args.flow, code=args.code)
        flow = project.flows()[0]
        print(f"Started an Espalier project in {project.root}")
        print(f"  design: {project.design_path(flow).relative_to(project.root)}   code: {project.config['code']}/")
        print()
        _print_next(project)
        return 0
    if args.command == "studio":  # outside a project, the studio opens on its welcome screen
        from espalier.studio import serve
        try:
            root = _find_root(Path(args.project))
        except WorkspaceError:
            serve(None, port=args.port, open_browser=not args.no_browser)
            return 0
        serve(Project(root), port=args.port, open_browser=not args.no_browser)
        return 0
    project = Project(_find_root(Path(args.project)))
    flow = _flow(project, getattr(args, "flow", None))
    if args.command in ("show", "ask", "add-step", "rename", "remove", "connect", "disconnect", "rule", "unrule",
                        "rename-id", "label", "mark", "undo", "discard"):
        _need_flow(project, args)

    if args.command == "studio":
        from espalier.studio import serve
        serve(project, port=args.port, open_browser=not args.no_browser)
        return 0
    if args.command == "status":
        _print_status(project)
        return 0
    if args.command == "show":
        print(project.draft_text(flow))
        _print_changes(project, flow)
        return 0
    if args.command == "ask":
        before = project.changes(flow)
        result = project.ask(flow, " ".join(args.instruction))
        if result["note"]:
            print(f"Model: {result['note']}")
        _print_delta(before, result["changes"])
        return 0
    if args.command in _EDITS:
        op, fields = _EDITS[args.command]
        values = {k.rstrip("_"): getattr(args, k) for k in fields}
        if args.command == "mark":
            if args.kind in ("decision", "step"):
                op, values = "set_decision", {"step": args.step, "value": args.kind == "decision"}
            else:
                op, values = "set_nondeterministic", {"step": args.step, "value": args.kind == "nondeterministic"}
        before = project.changes(flow)
        after = project.edit(flow, op, **values)
        if project.last_edit_note and any(k in project.last_edit_note for k in
                                          ("and its rules", "code file", "no code", "branch from", "inserted between")):
            print(f"Note: {project.last_edit_note}")
        _print_delta(before, after)
        _print_arrows(project, flow)
        print(f"({len(after)} unbuilt change(s); `esp build` builds them)")
        return 0
    if args.command == "flow":
        new = project.new_flow(args.name)
        print(f"Added flow '{new}' ({project.design_path(new).relative_to(project.root)}). Use --flow {new} with other commands.")
        return 0
    if args.command == "brief":
        print(project.write_brief(problems=None).read_text())
        return 0
    if args.command == "scaffold":
        written = project.scaffold()
        print("\n".join(f"  + {w}" for w in written) if written else "Every design rule already has a definition, and the harness exists.")
        if written:
            code = sorted({str(p.relative_to(project.root)) for p in (project.root / project.config["code"]).rglob("*.py")
                           if "NotImplementedError" in p.read_text()}) if (project.root / project.config["code"]).exists() else []
            print("Fill these in (each stub says what its step must do, and fails until it's written):")
            for f in code + [project.config["harness"]] + ([project.config["rules"]] if (project.root / project.config["rules"]).exists() else []):
                print(f"  {f}")
            print("Then: esp compile")
        return 0
    if args.command == "undo":
        print(f"Undid: {project.undo(flow)}")
        _print_changes(project, flow)
        return 0
    if args.command == "discard":
        project.discard_draft(flow)
        print(f"Draft of '{flow}' reset to the built version.")
        return 0
    if args.command in ("compile", "check"):
        named = getattr(args, "flow", None)
        targets = [named] if named else (project.flows() or [flow])  # no flow named: compile every flow, not just the first
        passed_all = True
        for target in targets:
            result = project.check(target, mutate=True if getattr(args, "mutate", False) else None,
                                   fresh=bool(getattr(args, "fresh", False)))
            if len(targets) > 1:
                print(f"== {target}")
            if result.get("cached"):
                print("Nothing changed since the last compile (same design, code, checks and compiler): reusing its receipt.")
            print(result.get("summary") or result.get("error"))
            for problem in result.get("problems", []):
                print(f"  - {problem}")
            _compile_hints(result)
            if (project.state / "receipts" / target / "receipt.md").exists():  # never point at a receipt that isn't there
                print(f"Receipt: {project.state / 'receipts' / target / 'receipt.md'}")
            passed_all = passed_all and bool(result.get("passed"))
        return 0 if passed_all else 1
    if args.command == "build":
        if args.check:
            print(f"Compiling {len(project.flows())} flow(s) against the design…", flush=True)
            state = project.finish_build()
        else:
            if not project.pending() and not args.force:
                print("Nothing to build: every draft matches the last built version (use --force to rebuild).")
                return 0
            state = project.start_build("handoff" if args.handoff else args.agent, wait=True)
            if state.status == "waiting_for_agent":
                brief = project.state / "build" / "brief.md"
                print(f"Brief written to {brief}.\nGive it to your coding agent, e.g. in Claude Code:\n"
                      f"  Follow {brief.relative_to(project.root)}\nThen run `esp build --compile`.")
                return 0
        return _report_build(project, state)
    if args.command == "approve":
        if not sys.stdin.isatty() and not args.unattended:
            raise WorkspaceError(
                "recording a version needs a yes from a person, and this isn't an interactive terminal. If you mean it, "
                "run `esp approve --unattended` (the version notes that nobody confirmed it at a terminal), or press "
                "Record a version in the studio.")
        via = "unattended" if args.unattended or not sys.stdin.isatty() else "terminal"
        version = project.approve(note=args.message or "", via=via, include_other=args.include_other)
        print(f"Recorded version {version.number} ({version.commit[:8]}), approved by {version.approved_by} ({via}).")
        return 0
    if args.command == "reject":
        project.reject()
        print("Not approved. The agent's changes are still in your working tree; fix and `esp build --compile` again.")
        return 0
    if args.command == "plan":
        if args.check:
            state = project.finish_plan()
        else:
            mode = "ask" if args.ask else "auto" if args.auto else "mixed"
            state = project.start_plan(mode, agent="handoff" if args.handoff else args.agent, wait=True)
            if state["status"] == "waiting_for_agent":
                brief = project.state / "plan" / "brief.md"
                print(f"Plan brief written ({mode} mode). Give it to your coding agent, e.g. in Claude Code:\n"
                      f"  Follow {brief.relative_to(project.root)}\nThen run `esp plan --compile`.")
                return 0
        print(state.get("message", state["status"]))
        for note in state.get("notes", []):
            print(f"  ⚠ {note}")
        if state["status"] == "ready":
            _print_explain(project)
            _print_questions(project)
        return 0 if state["status"] == "ready" else 1
    if args.command == "interface":
        print(project.interface_text(), end="")
        return 0
    if args.command == "verify":
        if args.done:
            state = project.finish_verify()
        else:
            state = project.start_verify(agent="handoff" if args.handoff else args.agent, wait=True)
            if state["status"] == "waiting_for_agent":
                print(state["message"])
                return 0
        print(state.get("message", state["status"]))
        for gap in state.get("gaps", []):
            print(f"  - {gap}")
        return 0 if state["status"] == "ready" else 1
    if args.command == "mutate" and getattr(args, "accept", None):
        n = project.accept_mutants(flow, args.accept)
        print(f"{n} planted bug(s) accepted as known gaps for {flow}. The mutation gate now fails only on new ones.")
        return 0
    if args.command == "mutate":
        print(f"Compiling {flow} once as it is, then once per planted bug…", flush=True)
        data = project.mutate(flow, per_box=args.per_box, limit=args.limit)
        if not data["baseline_ok"]:
            print(data["note"])
            return 1
        print(f"{data['killed']} of {data['total']} planted bugs were caught by the compile.")
        for m in data["mutants"]:
            if m["outcome"] == "survived":
                print(f"  ✗ got through · {data['labels'].get(m['box'], m['box'])}: {m['change']} ({m['file']}:{m['line']})")
        print(f"Report: {project.state / 'receipts' / flow / 'mutation.md'}")
        return 0 if data["killed"] == data["total"] else 1
    if args.command == "test":
        return _test_command(project, args)
    if args.command == "setup":
        from espalier.connect import codex_hint, connect
        for name in connect(project, args.agent):
            print(f"  wrote {name}")
        if args.agent == "claude":
            print("Claude Code in this folder now gets the guard (follows whether a plan or build is running), "
                  "a Stop hook that compiles before it may finish, and the Espalier tools. Restart it to pick them up.")
        else:
            print("Codex reads the contract from AGENTS.md. Add the Espalier tools with:\n  " + codex_hint(project))
            print("Codex has no tool hooks, so the fence is compiling after it finishes (`esp build --compile`).")
        return 0
    if args.command == "explain":
        if getattr(args, "topic", None) and re.match(r"^[Ee]\d{4}$", args.topic):
            from espalier.codes import explain
            print(explain(args.topic))
            return 0
        _print_explain(project, args.flow)
        return 0
    if args.command == "questions":
        if not _print_questions(project):
            print("No open questions.")
        return 0
    if args.command == "answer":
        result = project.answer(args.ref, choice=" ".join(args.choice) or None, reject=args.reject, agent_decides=args.agent)
        print(f"{result['where']}: {result['note']} ({result['origin']}).")
        left = project.questions()
        print(f"{len(left)} question(s) left." if left else "No questions left; `esp build` builds the design.")
        return 0
    if args.command == "keep":
        result = project.keep(args.ref)
        print(f"{result['where']}: '{result['topic']} = {result['choice']}' is now stated by you.")
        return 0
    if args.command == "decide":
        topic, sep, choice = " ".join(args.decision).partition("=")
        if not sep or not topic.strip() or not choice.strip():
            raise WorkspaceError('write it as "topic = choice", e.g. "storage = Postgres"')
        result = project.decide(flow, topic.strip(), choice.strip(), step=args.step)
        print(f"Stated: {result['topic']} = {result['choice']} ({result['id']}). Build to apply it.")
        return 0
    if args.command == "versions":
        for v in reversed(project.versions()):
            tag = f" (rollback to v{v.rollback_of})" if v.rollback_of else ""
            via = f" via {v.approved_via}" if v.approved_via else ""
            tries = f", after {v.attempts} failed compile(s)" if v.attempts else ""
            print(f"v{v.number}  {v.created_at}  {v.commit[:8]}{tag}  approved by {v.approved_by or '?'}{via}{tries}"
                  + (f": {v.note}" if v.note else ""))
            for line in v.summary[:6]:
                print(f"      {line}")
        if not project.versions():
            print("No versions yet. `esp build` makes the first one.")
        return 0
    if args.command == "rollback":
        foreign = project.foreign_commits(args.version)
        if foreign and not args.yes:
            print(f"Rolling back to v{args.version} also undoes {len(foreign)} commit(s) made outside Espalier:")
            for line in foreign[:10]:
                print(f"  {line}")
            print("Re-run with --yes to go ahead.")
            return 1
        version = project.rollback(args.version, force=args.force)
        print(f"Rolled back: recorded version {version.number} ({version.commit[:8]}), same code and design as v{args.version}.")
        for line in version.summary[1:]:
            print(f"  {line}")
        return 0
    raise WorkspaceError(f"unknown command {args.command}")


_EDITS = {
    "add-step": ("add_step", ["label", "after", "before", "decision", "branch"]),
    "rename": ("rename_step", ["step", "label"]),
    "remove": ("remove_step", ["step"]),
    "connect": ("connect", ["from_", "to", "label"]),
    "disconnect": ("disconnect", ["from_", "to"]),
    "rule": ("add_rule", ["step", "text"]),
    "unrule": ("remove_rule", ["step", "text"]),
    "rename-id": ("rename_id", ["step", "new_id"]),
    "label": ("label_arrow", ["from_", "to", "label"]),
    "mark": ("set_decision", ["step"]),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="esp", description="Espalier: design differently, write code differently, and compile for deterministic behavior.")
    parser.add_argument("--project", default=".", help="project folder (default: here, or the nearest parent with espalier.json)")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("new", help="start a new project, optionally from a description in words")
    p.add_argument("name", help="the project's folder (created)")
    p.add_argument("describe", nargs="?", help='what it should do, in words: Espalier drafts the design from it')
    p.add_argument("--flow", default=None, help="name of the first flow (default: the project's name)")
    p.add_argument("--code", default=None, help="folder the code will live in (default: src)")
    p = sub.add_parser("import", help="bring in a project built elsewhere: design, markers and harness from its code")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--entry", help="the function the flow starts at (default: the one the tests use most)")
    p.add_argument("--flow", help="name of the flow (default: the entry's module)")
    p.add_argument("--yes", action="store_true", help="write it (without --yes it only shows what it would do)")
    p = sub.add_parser("design", help="design with your agent, in conversation: research, discuss, and keep the design current")
    p.add_argument("--resume", "--continue", dest="resume", action="store_true", help="pick up the last conversation")
    p.add_argument("--build", action="store_true", help="a build conversation instead: the agent builds while you watch")
    sub.add_parser("next", help="where the project stands (Research → Design → Build → Compile → Version) and the next step")
    p = sub.add_parser("init", help="start a project in this folder (for a folder with code, use `esp import`)")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--empty", action="store_true", help="start an empty design even if the folder has code")
    p.add_argument("--flow", default="main", help="name of the first flow")
    p.add_argument("--code", default=None, help="folder the code lives in (default: src)")

    def with_flow(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        p.add_argument("--flow", help="which flow (optional if there is only one)")
        return p

    p = with_flow("studio", "open the web studio")
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--no-browser", action="store_true")
    with_flow("status", "drafts, compiles, build and versions at a glance")
    with_flow("show", "print the draft design and its unbuilt changes")
    p = with_flow("ask", "change the draft in plain words")
    p.add_argument("instruction", nargs="+")
    p = with_flow("add-step", "add a step")
    p.add_argument("label")
    p.add_argument("--after", help="step(s) it comes after; it is inserted before what followed them")
    p.add_argument("--before", help="step(s) it leads to")
    p.add_argument("--decision", action="store_true", help="draw it as a decision")
    p.add_argument("--branch", action="store_true", help="with --after: add it as another branch instead of inserting it")
    p = with_flow("rename", "change a step's label")
    p.add_argument("step")
    p.add_argument("label")
    p = with_flow("remove", "remove a step (its neighbors are reconnected)")
    p.add_argument("step")
    for name in ("connect", "disconnect"):
        p = with_flow(name, f"{name} two steps")
        p.add_argument("from_", metavar="from")
        p.add_argument("to")
        if name == "connect":
            p.add_argument("--label", default="")
    p = with_flow("rule", "add a behavior rule to a step, or to the whole flow if no step is given")
    p.add_argument("text")
    p.add_argument("--step")
    p = with_flow("unrule", "remove a rule")
    p.add_argument("text")
    p.add_argument("--step")
    p = with_flow("rename-id", "change a step's id (also updates @node/@rule references in the code)")
    p.add_argument("step")
    p.add_argument("new_id")
    p = with_flow("label", "label an arrow (an empty label removes it)")
    p.add_argument("from_", metavar="from")
    p.add_argument("to")
    p.add_argument("label")
    p = with_flow("mark", "mark a step as a decision, a plain step, nondeterministic or deterministic")
    p.add_argument("step")
    p.add_argument("kind", choices=["decision", "step", "nondeterministic", "deterministic"])
    p = sub.add_parser("flow", help="add a flow (for a separate request or entry point)")
    p.add_argument("name")
    sub.add_parser("brief", help="print the build brief: the design and the contract code must follow")
    sub.add_parser("scaffold", help="write failing stubs for design rules with no definition, and a harness skeleton")
    with_flow("undo", "undo the last design edit")
    with_flow("discard", "drop the draft and go back to the built design")
    p = with_flow("compile", "compile the code against the draft design now (writes a receipt)")
    p.add_argument("--mutate", action="store_true", help="also plant bugs in every box; fail unless the compile catches them all")
    p.add_argument("--fresh", action="store_true", help="compile even if nothing changed since the last compile")
    with_flow("check", argparse.SUPPRESS)  # the name before it was called compiling
    p = sub.add_parser("build", help="build the draft (Claude Code by default)")
    p.add_argument("--handoff", action="store_true", help="write a brief for your own coding agent instead")
    p.add_argument("--agent", choices=["claude", "codex", "handoff"], help="which agent builds (default: \"agent\" in espalier.json)")
    p.add_argument("--compile", "--check", dest="check", action="store_true", help="after a hand-off: compile, then wait for approval")
    p.add_argument("--force", action="store_true", help="build even if the design did not change")
    p = sub.add_parser("approve", help="record the compiled build as a version (a git commit)")
    p.add_argument("-m", "--message", help="why you approve it (kept in the commit and the version)")
    p.add_argument("--unattended", action="store_true", help="approve without a person at a terminal (recorded as such)")
    p.add_argument("--include-other", action="store_true", help="also commit changed files outside the code, rules, tests and design")
    p = sub.add_parser("verify", help="a separate agent writes the checks from the design, without seeing the code")
    p.add_argument("--handoff", action="store_true", help="write a brief for a separate agent of your own instead")
    p.add_argument("--agent", choices=["claude", "codex", "handoff"], help="which agent verifies")
    p.add_argument("--done", action="store_true", help="after a hand-off: check the checks are complete")
    sub.add_parser("interface", help="print the code's interface: signatures, markers, docstrings, no bodies")
    p = sub.add_parser("plan", help="the agent fills in how each box works (inner layers, decisions), without code")
    p.add_argument("--ask", action="store_true", help="ask me about every decision")
    p.add_argument("--auto", action="store_true", help="decide everything, mark guesses about behavior as assumed")
    p.add_argument("--handoff", action="store_true", help="write a brief for your own agent instead of running Claude Code")
    p.add_argument("--agent", choices=["claude", "codex", "handoff"], help="which agent plans (default: \"agent\" in espalier.json)")
    p.add_argument("--compile", "--check", dest="check", action="store_true", help="after a hand-off: compile the plan")
    p = with_flow("explain", "show your design and what is inside each box, by who decided it; or explain a code: esp explain E0006")
    p.add_argument("topic", nargs="?", help="an error code like E0006")
    p = sub.add_parser("setup", help="give an agent you run yourself the contract, the guard and the Espalier tools")
    p.add_argument("agent", nargs="?", default="claude", choices=["claude", "codex"])
    p = with_flow("mutate", "plant small bugs in each box's code and show the ones the compile does not notice")
    p.add_argument("--per-box", type=int, default=6, help="at most this many planted bugs per box")
    p.add_argument("--limit", type=int, default=60, help="at most this many in all")
    p.add_argument("--accept", metavar="REASON", help="accept today's surviving planted bugs as known gaps, with a reason")
    p = sub.add_parser("test", help="tests: run on demand, write from a description, keep, move into the compiler")
    p.add_argument("words", nargs="*", help="[new|add|keep|promote|delete|resolve|steps] and a test name, a description or a file")
    p.add_argument("--list", action="store_true", help="list tests, where they live and how they last ran")
    p.add_argument("--compiler", action="store_true", help="run the tests that are part of the compiler")
    p.add_argument("--keep", action="store_true", help="with new/add: keep it (committed) instead of running it once")
    p.add_argument("--box", help="with new: the box it is about")
    p.add_argument("--flow", help="with new: the flow it is about")
    p.add_argument("--agent", choices=["claude", "codex", "handoff"], help="with steps: who writes the step definitions")
    sub.add_parser("questions", help="list open questions from planning")
    p = sub.add_parser("answer", help="answer a question: an option number, your own words, --agent or --reject")
    p.add_argument("ref", help="question number from `esp questions`, or words from its topic")
    p.add_argument("choice", nargs="*")
    p.add_argument("--agent", action="store_true", help="let the agent decide (accept its proposal as filled)")
    p.add_argument("--reject", action="store_true", help="none of these: the next plan must propose something else")
    p = sub.add_parser("keep", help="make one of the agent's decisions yours (stated)")
    p.add_argument("ref")
    p = with_flow("decide", 'state a lower-level decision: esp decide "storage = Postgres" --step charge_card')
    p.add_argument("decision", nargs="+")
    p.add_argument("--step", help="the box it is about (default: the whole flow); --flow can name an inner layer")
    sub.add_parser("reject", help="don't record the compiled build")
    sub.add_parser("versions", help="list built versions")
    p = sub.add_parser("rollback", help="go back to a built version (as a new version)")
    p.add_argument("version", type=int)
    p.add_argument("--yes", action="store_true", help="go ahead even if it undoes commits made outside Espalier")
    p.add_argument("--force", action="store_true", help="roll back even if that version no longer compiles")
    return parser


def _report_build(project: Project, state) -> int:
    if state.status == "ready":
        check = {f: project.last_check(f) for f in project.flows()}
        print("Compiled. It compiles:")
        for flow, result in check.items():
            print(f"  {flow}: {result['summary'] if result else '?'}")
            for warning in (result or {}).get("warnings", [])[:5]:
                print(f"    ⚠ {warning}")
        review = state.review or {}
        print(f"\n{len(state.files)} file(s) would be committed:")
        for f in state.files[:30]:
            tags = [t for t, hit in (("changed before the build started", f in review.get("preexisting", [])),
                                     ("outside code, rules, tests and design: needs --include-other", f in review.get("other_files", [])))
                    if hit]
            print(f"  {f}" + (f"   ({'; '.join(tags)})" if tags else ""))
        diffs = review.get("checks_diff", {})
        if diffs:
            print("\nThe rule definitions or tests changed in this build. Read these: a weakened one can make a bad build compile.")
            if review.get("code_and_checks_changed"):
                print("  ⚠ Both the code and the rule definitions changed: make sure they still say what the design says.")
            for name, diff in diffs.items():
                print(f"\n--- {name}\n{diff.rstrip()}")
        print("\nReview the receipt, then `esp approve -m \"why\"` to record a version (or `esp reject`).")
        return 0
    print(state.message if state.status == "failed" else f"Build {state.status}. {state.message}")
    for flow, outcome in (state.compile or {}).items():
        print(f"  {'✓' if outcome == 'compiles' else '✗'} {flow}: {outcome}")
    problems = project.state / "build" / "problems.md"
    if state.status == "failed" and problems.exists():
        print(problems.read_text())
    return 1


def _find_root(start: Path) -> Path:
    for folder in [start.resolve(), *start.resolve().parents]:
        if (folder / "espalier.json").exists() or (folder / "semantic-os.json").exists():
            return folder
    raise WorkspaceError("not inside an Espalier project (no espalier.json here or above); run `esp init`")


def _flow(project: Project, name: str | None) -> str:
    flows = project.flows()
    if name:
        return name
    if len(flows) == 1:
        return flows[0]
    return flows[0] if flows else ""  # commands that act on one flow check this themselves (see _need_flow)


def _need_flow(project: Project, args: argparse.Namespace) -> None:
    """A command that changes or shows one flow must not quietly pick the first of several."""
    flows = project.flows()
    if len(flows) > 1 and not getattr(args, "flow", None):
        raise WorkspaceError(f"this project has {len(flows)} flows ({', '.join(flows)}); say which with --flow")


def _print_changes(project: Project, flow: str, changes: list[str] | None = None) -> None:
    changes = project.changes(flow) if changes is None else changes
    if not changes:
        print("No unbuilt changes." if project.built_text(flow) else "")
        return
    title = "Not built yet:" if project.built_text(flow) else "Not built yet (first build):"
    print(title)
    for c in changes:
        print(f"  + {c}" if c.startswith("Add") else f"  - {c}" if c.startswith("Remove") else f"  ~ {c}")


def _print_delta(before: list[str], after: list[str]) -> None:
    gone = [c for c in before if c not in after]
    new = [c for c in after if c not in before]
    for c in new:
        print(f"  {_mark(c)} {c}")
    for c in gone:
        print(f"  (dropped from the draft) {c}")
    if not new and not gone:
        print("  (no change to the design)")


def _print_arrows(project: Project, flow: str) -> None:
    design = project.draft(flow)
    if not design.labels:
        return
    arrows = [f"{design.labels[a]} -{('[' + design.edge_labels[(a, b)] + ']') if (a, b) in design.edge_labels else ''}-> {design.labels[b]}"
              for a, b in design.edge_order if (a, b) in design.edges]
    alone = [design.labels[n] for n in design.labels if not any(n in e for e in design.edges)]
    print("Flow now: " + "; ".join(arrows + [f"{n} (not connected)" for n in alone]))
    if alone and len(design.labels) > 1:
        last = next((b for a, b in reversed(design.edge_order) if (a, b) in design.edges), None) or \
            next(n for n in design.labels if design.labels[n] not in alone)
        for n in alone:
            print(f"  ⚠ “{n}” isn't connected to anything, so it never runs after another step. Join it: "
                  f"esp connect {last} {next(k for k, v in design.labels.items() if v == n)}")


def _mark(change: str) -> str:
    return "+" if change.startswith("Add") else "-" if change.startswith("Remove") else "~"


_ORIGIN_TAG = {"stated": "you", "filled": "agent", "assumed": "agent ASSUMED", "open": "OPEN QUESTION"}


def _print_explain(project: Project, only: str | None = None) -> None:
    """Your layer first; under each box, what the agent filled in, and who decided each thing."""
    for flow in [only] if only else project.flows():
        design = project.draft(flow)
        layers = {name: project.draft(name) for name in project.layers(flow) if name.count(".") >= 1}
        print(f"\n{flow}  ({'your design' if not design.is_layer else 'inner layer'})")
        _explain_design(design, layers, "  ")


def _explain_design(design, layers, indent: str) -> None:
    for d in design.decisions_for(None):
        print(f"{indent}● {d.text()}   [{_ORIGIN_TAG[d.origin]}]")
    for n, label in design.labels.items():
        node = design.qualify(n)
        bits = [_ORIGIN_TAG[design.step_origin(n)]]
        if n in design.directive_list("nondeterministic"):
            bits.append("may vary")
        rules = design.rules_for(node)
        if rules:
            bits.append(f"{len(rules)} rule{'s' if len(rules) > 1 else ''}")
        print(f"{indent}{label:<28} {' · '.join(bits)}")
        for d in design.decisions_for(n):
            print(f"{indent}    ● {d.text()}   [{_ORIGIN_TAG[d.origin]}]")
        inner = layers.get(node)
        if inner is not None:
            from espalier.layers import describe_origins
            print(f"{indent}  └─ inside ({describe_origins(inner)}):")
            _explain_design(inner, layers, indent + "     ")


def _print_questions(project: Project) -> bool:
    questions = project.questions()
    if not questions:
        return False
    print(f"\n{len(questions)} question(s) for you:")
    for i, q in enumerate(questions, 1):
        print(f"  {i}. {q['where']}: {q['topic']}?" + (f"  (agent proposes: {q['choice']})" if q["choice"] else ""))
        for j, option in enumerate(q["options"], 1):
            print(f"       {j}) {option}")
    print('Answer: `esp answer N <option number or your own words>`, `esp answer N --agent` (let it decide), or --reject.')
    return True


def _print_status(project: Project) -> None:
    print(f"Project {project.root.name}  ({project.root})")
    for flow in project.flows():
        check = project.last_check(flow)
        verdict = check["summary"] if check else "not compiled yet"
        changes = project.changes(flow)
        print(f"\nFlow {flow}: {len(changes)} unbuilt change(s); last compile: {verdict}")
        for c in changes[:10]:
            print(f"  · {c}")
        layers = project.layers(flow)
        if layers:
            print(f"  inner layers: {', '.join(layers)}")
    questions = project.questions()
    if questions:
        print(f"\n{len(questions)} open question(s): `esp questions`")
    state = project.build_state()
    print(f"\nBuild: {state.status}" + (f" — {state.message}" if state.message else ""))
    latest = project.latest_version()
    print(f"Latest version: v{latest.number} ({latest.commit[:8]}, {latest.created_at})" if latest else "No versions yet.")


if __name__ == "__main__":
    raise SystemExit(main())


_TEST_ACTIONS = ("new", "add", "keep", "promote", "delete", "resolve", "steps")
_MARK = {"passed": "✓", "failed": "✗", "undefined": "?", "error": "!", None: "·"}


def _pick_test(project: Project, words: list[str]) -> dict:
    query = " ".join(words).strip().lower()
    tests = project.tests()
    exact = [t for t in tests if t["id"].lower() == query or t["name"].lower() == query]
    hits = exact or [t for t in tests if query and query in t["name"].lower()]
    if len(hits) != 1:
        names = ", ".join(f"“{t['name']}”" for t in (hits or tests)[:8])
        raise WorkspaceError(f"{'no test matches' if not hits else 'several tests match'} {query!r}: {names}")
    return hits[0]


def _print_test_result(r: dict) -> None:
    print(f"  {_MARK.get(r['status'], '?')} {r['name']}  ({r['status']}, {r['ms']} ms)")
    if r["message"]:
        print(f"      {r['message']}")
    from espalier.scenarios import trails
    for trail, count in trails(r["path"])[:4]:
        print(f"      path: {trail}" + (f"  (×{count})" if count > 1 else ""))
    if r.get("undecided"):
        print(f"      ⚠ nobody decided this: {r['undecided']['summary']}")
        print("        keep it (`esp test resolve NAME keep`) or ask about it (`esp test resolve NAME question`)")


def _test_command(project: Project, args) -> int:
    words = list(args.words)
    action = words.pop(0) if words and words[0] in _TEST_ACTIONS else None
    level = "kept" if args.keep else "scratch"
    if args.list:
        for t in project.tests():
            last = t.get("last") or {}
            stale = f"  ⚠ may be stale: {', '.join(t['stale'])} changed" if t["stale"] else ""
            print(f"{_MARK.get(last.get('status'))} [{t['level']:<8}] {t['name']}  ({t['file']}){stale}")
        return 0
    if action == "new":
        text = project.test_draft(" ".join(words), flow=args.flow, box=args.box)
        file = project.test_save(text, level=level)
        print(text.rstrip() + f"\n\nSaved to {file} ({'kept' if args.keep else 'run once'}). Run it: esp test")
        return 0
    if action == "add":
        path = Path(words[0])
        file = project.test_save(path.read_text(), level=level, name=path.stem)
        print(f"Saved to {file}.")
        return 0
    if action == "steps":
        result = project.test_steps(args.agent)
        print(result["message"])
        return 0
    if action in ("keep", "promote", "delete", "resolve"):
        how = words.pop() if action == "resolve" and words and words[-1] in ("keep", "question") else None
        test = _pick_test(project, words)
        if action == "keep":
            print(f"Kept: {project.test_keep(test['id'])['file']}")
        elif action == "promote":
            result = project.test_promote(test["id"])
            print(result["message"])
            return 0 if result["moved"] else 1
        elif action == "delete":
            project.test_delete(test["id"])
            print(f"Deleted “{test['name']}”.")
        else:
            if not how:
                raise WorkspaceError("say how: `esp test resolve NAME keep` or `esp test resolve NAME question`")
            print(project.test_resolve(test["id"], how)["message"])
        return 0
    ids = [_pick_test(project, words)["id"]] if words else None
    results = project.test_run(ids, level="compiler" if args.compiler else None)
    if not results:
        print("No tests to run. Write one: esp test new \"what to test\"")
        return 0
    print(f"{sum(r['status'] == 'passed' for r in results)} of {len(results)} passed")
    for r in results:
        _print_test_result(r)
    return 0 if all(r["status"] == "passed" for r in results) else 1
