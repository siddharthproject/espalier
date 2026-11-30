"""The ``esp`` command: work on a project's design, build it, and manage versions.

    esp init [DIR] --flow checkout --code src     start a project
    esp studio                                    open the web studio
    esp status                                    drafts, last checks, build, versions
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
    esp build --check                             after a hand-off: check the agent's work
    esp approve -m "why" | esp reject             record the checked build as a version (a commit), or not
    esp versions | esp rollback N

Lower layers (how each box works; mostly filled in by the agent, always checked the same way):

    esp plan [--ask | --auto] [--handoff]        the agent fills in inner layers and decisions, no code
    esp setup [claude|codex]                      give your own agent the contract, the guard and the Espalier tools
    esp plan --check                             after a hand-off: check the plan
    esp explain                                  your design, and what is inside each box, by who decided it
    esp questions | esp answer 1 2 | esp answer 1 "ship what is in stock" | esp answer 1 --agent | --reject
    esp keep "retries"                           make the agent's decision yours
    esp decide "storage = Postgres" --step charge_card    state a lower-level decision yourself

``--flow`` can be left out when the project has one flow.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from espalier.design import DesignError
from espalier.workspace import Project, WorkspaceError


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    try:
        return _run(args)
    except (WorkspaceError, DesignError) as exc:
        print(f"esp: {exc}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    if args.command == "init":
        project = Project.init(Path(args.dir), flow=args.flow, code=args.code)
        flow = project.flows()[0]
        print(f"Started an Espalier project in {project.root}")
        print(f"  design: {project.design_path(flow).relative_to(project.root)}   code: {project.config['code']}/")
        print("Next: `esp studio` to design in the browser, or `esp ask \"...\"` to describe the flow.")
        return 0
    project = Project(_find_root(Path(args.project)))
    flow = _flow(project, getattr(args, "flow", None))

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
        print("\n".join(f"  + {w}" for w in written) if written else "Every design rule already has a check, and the harness exists.")
        if written:
            print(f"Stubs fail until written. Edit {project.config['rules']} and {project.config['harness']}.")
        return 0
    if args.command == "undo":
        print(f"Undid: {project.undo(flow)}")
        _print_changes(project, flow)
        return 0
    if args.command == "discard":
        project.discard_draft(flow)
        print(f"Draft of '{flow}' reset to the built version.")
        return 0
    if args.command == "check":
        result = project.check(flow)
        print(result.get("summary") or result.get("error"))
        for problem in result.get("problems", []):
            print(f"  - {problem}")
        print(f"Receipt: {project.state / 'receipts' / flow / 'receipt.md'}")
        return 0 if result.get("passed") else 1
    if args.command == "build":
        if args.check:
            state = project.finish_build()
        else:
            if not project.pending() and not args.force:
                print("Nothing to build: every draft matches the last built version (use --force to rebuild).")
                return 0
            state = project.start_build("handoff" if args.handoff else args.agent, wait=True)
            if state.status == "waiting_for_agent":
                brief = project.state / "build" / "brief.md"
                print(f"Brief written to {brief}.\nGive it to your coding agent, e.g. in Claude Code:\n"
                      f"  Follow {brief.relative_to(project.root)}\nThen run `esp build --check`.")
                return 0
        return _report_build(project, state)
    if args.command == "approve":
        if not sys.stdin.isatty() and not args.unattended:
            raise WorkspaceError(
                "approval is meant for a person at a terminal (or in the studio). If you are running this from a script "
                "or an agent on purpose, add --unattended; the version will record that nobody was at the terminal.")
        via = "unattended" if args.unattended or not sys.stdin.isatty() else "terminal"
        version = project.approve(note=args.message or "", via=via, include_other=args.include_other)
        print(f"Recorded version {version.number} ({version.commit[:8]}), approved by {version.approved_by} ({via}).")
        return 0
    if args.command == "reject":
        project.reject()
        print("Not approved. The agent's changes are still in your working tree; fix and `esp build --check` again.")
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
                      f"  Follow {brief.relative_to(project.root)}\nThen run `esp plan --check`.")
                return 0
        print(state.get("message", state["status"]))
        for note in state.get("notes", []):
            print(f"  ⚠ {note}")
        if state["status"] == "ready":
            _print_explain(project)
            _print_questions(project)
        return 0 if state["status"] == "ready" else 1
    if args.command == "setup":
        from espalier.connect import codex_hint, connect
        for name in connect(project, args.agent):
            print(f"  wrote {name}")
        if args.agent == "claude":
            print("Claude Code in this folder now gets the guard (follows whether a plan or build is running), "
                  "a Stop hook that runs the check, and the Espalier tools. Restart it to pick them up.")
        else:
            print("Codex reads the contract from AGENTS.md. Add the Espalier tools with:\n  " + codex_hint(project))
            print("Codex has no tool hooks, so the fences are the checks after it finishes (`esp build --check`).")
        return 0
    if args.command == "explain":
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
            tries = f", after {v.attempts} failed check(s)" if v.attempts else ""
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
    parser = argparse.ArgumentParser(prog="esp", description="Design, build and check software with Espalier.")
    parser.add_argument("--project", default=".", help="project folder (default: here, or the nearest parent with espalier.json)")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("init", help="start a project")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--flow", default="main", help="name of the first flow")
    p.add_argument("--code", default=None, help="folder the code lives in (default: src)")

    def with_flow(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        p.add_argument("--flow", help="which flow (optional if there is only one)")
        return p

    p = with_flow("studio", "open the web studio")
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--no-browser", action="store_true")
    with_flow("status", "drafts, checks, build and versions at a glance")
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
    sub.add_parser("scaffold", help="write failing stubs for design rules with no check, and a harness skeleton")
    with_flow("undo", "undo the last design edit")
    with_flow("discard", "drop the draft and go back to the built design")
    with_flow("check", "check the code against the draft design now")
    p = sub.add_parser("build", help="build the draft (Claude Code by default)")
    p.add_argument("--handoff", action="store_true", help="write a brief for your own coding agent instead")
    p.add_argument("--agent", choices=["claude", "codex", "handoff"], help="which agent builds (default: \"agent\" in espalier.json)")
    p.add_argument("--check", action="store_true", help="after a hand-off: check and record a version")
    p.add_argument("--force", action="store_true", help="build even if the design did not change")
    p = sub.add_parser("approve", help="record the checked build as a version (a git commit)")
    p.add_argument("-m", "--message", help="why you approve it (kept in the commit and the version)")
    p.add_argument("--unattended", action="store_true", help="approve without a person at a terminal (recorded as such)")
    p.add_argument("--include-other", action="store_true", help="also commit changed files outside the code, checks and design")
    p = sub.add_parser("plan", help="the agent fills in how each box works (inner layers, decisions), without code")
    p.add_argument("--ask", action="store_true", help="ask me about every decision")
    p.add_argument("--auto", action="store_true", help="decide everything, mark guesses about behavior as assumed")
    p.add_argument("--handoff", action="store_true", help="write a brief for your own agent instead of running Claude Code")
    p.add_argument("--agent", choices=["claude", "codex", "handoff"], help="which agent plans (default: \"agent\" in espalier.json)")
    p.add_argument("--check", action="store_true", help="after a hand-off: check the plan")
    with_flow("explain", "show your design and what is inside each box, by who decided it")
    p = sub.add_parser("setup", help="give an agent you run yourself the contract, the guard and the Espalier tools")
    p.add_argument("agent", nargs="?", default="claude", choices=["claude", "codex"])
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
    sub.add_parser("reject", help="don't record the checked build")
    sub.add_parser("versions", help="list built versions")
    p = sub.add_parser("rollback", help="go back to a built version (as a new version)")
    p.add_argument("version", type=int)
    p.add_argument("--yes", action="store_true", help="go ahead even if it undoes commits made outside Espalier")
    p.add_argument("--force", action="store_true", help="roll back even if that version's checks now fail")
    return parser


def _report_build(project: Project, state) -> int:
    if state.status == "ready":
        check = {f: project.last_check(f) for f in project.flows()}
        print("Checks pass:")
        for flow, result in check.items():
            print(f"  {flow}: {result['summary'] if result else '?'}")
            for warning in (result or {}).get("warnings", [])[:5]:
                print(f"    ⚠ {warning}")
        review = state.review or {}
        print(f"\n{len(state.files)} file(s) would be committed:")
        for f in state.files[:30]:
            tags = [t for t, hit in (("changed before the build started", f in review.get("preexisting", [])),
                                     ("outside code/checks/design: needs --include-other", f in review.get("other_files", [])))
                    if hit]
            print(f"  {f}" + (f"   ({'; '.join(tags)})" if tags else ""))
        diffs = review.get("checks_diff", {})
        if diffs:
            print("\nThe checks themselves changed in this build. Read these: a weakened check can make a bad build pass.")
            if review.get("code_and_checks_changed"):
                print("  ⚠ Both the code and the checks for it changed: make sure the checks still say what the design says.")
            for name, diff in diffs.items():
                print(f"\n--- {name}\n{diff.rstrip()}")
        print("\nReview the receipt, then `esp approve -m \"why\"` to record a version (or `esp reject`).")
        return 0
    print(f"Build {state.status}. {state.message}")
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
    return flows[0] if flows else ""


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
        verdict = check["summary"] if check else "not checked yet"
        changes = project.changes(flow)
        print(f"\nFlow {flow}: {len(changes)} unbuilt change(s); last check: {verdict}")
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
