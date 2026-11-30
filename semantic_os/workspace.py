"""A Semantic OS project: designs you edit, builds an agent makes, versions you can roll back to.

Layout inside the user's project::

    semantic-os.json          settings (where code, rules and harness live; which agent builds)
    design/<flow>.mmd         the draft design: what you want (edited in the studio or by hand)
    design/<flow>/<box>.mmd   a box's inner layer: how it works, mostly filled in by the agent
                              (see semantic_os.layers); checked and built like the outer design
    .semantic-os/             local state (not committed)
        versions/<n>.json     what was built: design text, git commit, receipt summary
        receipts/<flow>/      the latest check of each flow
        history/<flow>.jsonl  previous drafts, for undo
        build/                the current build: brief, log, state
        plan/                 the current plan: brief, state, the designs before the agent planned

*Draft* is the design file now. *Built* is the design as of the latest version. A build
hands the difference to a coding agent, checks the result, and records a version (a git
commit) only when every flow passes. Rollback reverts the code and design to a version.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from semantic_os.agents.agent_run import AGENTS, AgentError, AgentRun, run_agent
from semantic_os.design import (
    Decision, Design, DesignError, DesignRule, diff_designs, diff_mermaid, parse_design, render_mermaid, slug,
)
from semantic_os.layers import describe_origins, layer_files, layer_flow_for

PLAN_MODES = {
    "ask": "asks you about every decision before anything is built",
    "mixed": "fills implementation details itself, asks you about behavior",
    "auto": "fills everything itself and marks its guesses about behavior as assumed",
}

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = "semantic-os.json"
STATE_DIR = ".semantic-os"
DEFAULTS: dict[str, Any] = {
    "designs": "design",
    "code": "src",
    "rules": "checks/rules.py",
    "harness": "checks/harness.py",
    "cases": 100,
    "python": "",  # interpreter for checks; empty = the one running Semantic OS
    "agent": "claude",  # "claude" or "codex" run headless, fenced; "handoff" waits for your own agent
    "agent_model": "",
    "agent_args": {},  # per agent, a base command replacing the default, e.g. {"codex": ["codex", "exec", "--full-auto"]}
    "max_rounds": 3,
}


class WorkspaceError(Exception):
    pass


@dataclass
class Version:
    number: int
    created_at: str
    commit: str
    designs: dict[str, str]  # flow -> design text
    summary: list[str]  # what changed, in design terms
    receipts: dict[str, dict[str, Any]]  # flow -> receipt json summary
    rollback_of: int | None = None
    approved_by: str = ""
    note: str = ""
    files: list[str] = field(default_factory=list)
    approved_via: str = ""  # "studio" | "terminal" | "unattended" (no person at a terminal: possibly an agent)
    attempts: int = 0  # failed checks during this build before it passed


@dataclass
class BuildState:
    status: str = "idle"  # idle | running | waiting_for_agent | checking | passed | failed | error
    mode: str = ""
    round: int = 0
    started_at: str = ""
    message: str = ""
    version: int | None = None
    summary: list[str] = field(default_factory=list)
    base_commit: str = ""
    files: list[str] = field(default_factory=list)  # what an approval would commit
    preexisting: list[str] = field(default_factory=list)  # files already changed when the build started
    attempts: int = 0  # failed checks so far in this build
    review: dict[str, Any] = field(default_factory=dict)  # what an approver should look at (see _review)


class Project:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        config_path = self.root / CONFIG_FILE
        if not config_path.exists():
            raise WorkspaceError(f"{self.root} is not a Semantic OS project (no {CONFIG_FILE}); run `sos init` there")
        self.config: dict[str, Any] = {**DEFAULTS, **json.loads(config_path.read_text())}
        self.state = self.root / STATE_DIR
        for sub in ("versions", "receipts", "history", "build", "plan"):
            (self.state / sub).mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    # --- setup ----------------------------------------------------------------------

    @classmethod
    def init(cls, root: Path, flow: str = "main", code: str | None = None) -> Project:
        root = root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        config = dict(DEFAULTS)
        if code:
            config["code"] = code
        config_path = root / CONFIG_FILE
        if not config_path.exists():
            config_path.write_text(json.dumps({k: config[k] for k in ("designs", "code", "rules", "harness", "agent")}, indent=2) + "\n")
        project = cls(root)
        design_file = project.design_path(slug(flow))
        if not design_file.exists():
            design_file.parent.mkdir(parents=True, exist_ok=True)
            design_file.write_text(f"%% flow: {slug(flow)}\nflowchart LR\n")
        ignore = root / ".gitignore"
        lines = ignore.read_text().splitlines() if ignore.exists() else []
        for entry in (f"{STATE_DIR}/", "sos-out/", "__pycache__/"):
            if entry not in lines:
                lines.append(entry)
        ignore.write_text("\n".join(lines) + "\n")
        if not (root / ".git").exists():
            project._git("init", "-q")
        return project

    # --- designs --------------------------------------------------------------------

    def design_path(self, flow: str) -> Path:
        """design/checkout.mmd for a flow; design/checkout/charge_card.mmd for the inner layer of a box."""
        *outer, name = flow.split(".")
        return self.root / self.config["designs"] / Path(*outer, f"{name}.mmd") if outer else \
            self.root / self.config["designs"] / f"{flow}.mmd"

    def flows(self) -> list[str]:
        folder = self.root / self.config["designs"]
        return sorted(p.stem for p in folder.glob("*.mmd")) if folder.exists() else []

    def layers(self, flow: str) -> list[str]:
        """The inner layers under a flow, outermost first: ['checkout.charge_card', ...]."""
        top = self.design_path(flow)
        return [layer_flow_for(top, flow, f) for f in layer_files(top, flow)]

    def designs(self) -> list[str]:
        """Every design file: each flow followed by its inner layers."""
        return [d for flow in self.flows() for d in [flow, *self.layers(flow)]]

    def draft_text(self, flow: str) -> str:
        path = self.design_path(flow)
        if not path.exists():
            raise WorkspaceError(f"no flow named '{flow}' (designs: {', '.join(self.flows()) or 'none yet'})")
        return path.read_text()

    def draft(self, flow: str) -> Design:
        return parse_design(self.draft_text(flow), str(self.design_path(flow).relative_to(self.root)))

    def built_text(self, flow: str) -> str | None:
        latest = self.latest_version()
        return latest.designs.get(flow) if latest else None

    def built(self, flow: str) -> Design | None:
        text = self.built_text(flow)
        return parse_design(text) if text else None

    def new_flow(self, name: str) -> str:
        flow = slug(name)
        path = self.design_path(flow)
        if path.exists():
            raise WorkspaceError(f"flow '{flow}' already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"%% flow: {flow}\nflowchart LR\n")
        return flow

    def save_draft(self, flow: str, text: str, note: str = "edit") -> Design:
        """Validate and save new design text, keeping the previous draft for undo."""
        design = parse_design(text, f"{flow}.mmd")
        if design.flow != flow:
            raise DesignError(f"the flow line says '{design.flow}', but this is flow '{flow}'; keep '%% flow: {flow}'")
        previous = self.draft_text(flow)
        if previous == text:
            return design
        with (self.state / "history" / f"{flow}.jsonl").open("a") as fh:
            fh.write(json.dumps({"at": _now(), "note": note, "text": previous}) + "\n")
        self.design_path(flow).write_text(text)
        return design

    def undo(self, flow: str) -> str:
        path = self.state / "history" / f"{flow}.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        if not lines:
            raise WorkspaceError("nothing to undo")
        entry = json.loads(lines[-1])
        self.design_path(flow).write_text(entry["text"])
        path.write_text("".join(line + "\n" for line in lines[:-1]))
        return entry["note"]

    def discard_draft(self, flow: str) -> None:
        built = self.built_text(flow)
        if built is None:
            raise WorkspaceError(f"'{flow}' has never been built, so there is no built design to go back to")
        self.save_draft(flow, built, note="discard draft")

    def changes(self, flow: str) -> list[str]:
        if not self.design_path(flow).exists():  # an inner layer that was built, then removed
            built = self.built(flow)
            return [f"Remove the inner layer '{flow}'"] if built else []
        return diff_designs(self.built(flow), self.draft(flow)).summary(self.built(flow), self.draft(flow))

    def diff_diagram(self, flow: str) -> str:
        return diff_mermaid(self.built(flow), self.draft(flow))

    # --- structured edits (the compose tools) ---------------------------------------

    def edit(self, flow: str, op: str, **args: Any) -> list[str]:
        """Apply one compose operation to the draft. Returns the draft's changes."""
        design = self.draft(flow)
        note = _apply(design, op, args)
        self.save_draft(flow, render_mermaid(design), note=note)
        self.last_edit_note = note
        if op == "rename_id":
            self.last_edit_note += "; " + self._rename_in_code(flow, args["step"], design.local(design.qualify(slug(args["new_id"]))))
        return self.changes(flow)

    last_edit_note = ""

    def _rename_in_code(self, flow: str, old: str, new: str) -> str:
        """Rewrite ``"flow.old"`` to ``"flow.new"`` in the code, rules and harness (a mechanical refactor)."""
        changed = []
        roots = [self.root / self.config["code"], self.root / self.config["rules"], self.root / self.config["harness"]]
        files = {f for r in roots if r.exists() for f in ([r] if r.is_file() else r.rglob("*.py"))}
        pattern = re.compile(rf"""(["']){re.escape(flow)}\.{re.escape(old)}\1""")
        for file in sorted(files):
            text = file.read_text()
            updated = pattern.sub(lambda m: f"{m.group(1)}{flow}.{new}{m.group(1)}", text)
            if updated != text:
                file.write_text(updated)
                changed.append(str(file.relative_to(self.root)))
        return f"updated {len(changed)} code file(s): {', '.join(changed)}" if changed else "no code referred to it yet"

    def ask(self, flow: str, instruction: str) -> dict[str, Any]:
        """Change the draft from a plain-language instruction, using the configured LLM."""
        current = self.draft_text(flow)
        prompt = _EDIT_PROMPT.format(flow=flow, design=current, instruction=instruction)
        reply = self._llm(prompt)
        match = re.search(r"```(?:mermaid)?\s*\n(.*?)```", reply, re.S)
        if not match:
            raise WorkspaceError(f"the model did not return a design. It said: {reply.strip()[:400]}")
        text = match.group(1).strip() + "\n"
        note_match = re.search(r"NOTE:\s*(.+)", reply)
        before = self.changes(flow)
        self.save_draft(flow, text, note=f"ask: {instruction}")
        after = self.changes(flow)
        return {"note": note_match.group(1).strip() if note_match else "", "changes": after, "new": [c for c in after if c not in before]}

    def _llm(self, prompt: str) -> str:
        command = os.environ.get("SOS_LLM_CMD")
        args = shlex.split(command) if command else ["claude", "-p", "--tools", "", "--output-format", "text"]
        if not command and self.config.get("agent_model"):
            args += ["--model", self.config["agent_model"]]
        try:
            done = subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=180, cwd=self.root)
        except FileNotFoundError as exc:
            raise WorkspaceError("no LLM available: install Claude Code (`claude`) or set SOS_LLM_CMD to a command that reads a prompt on stdin") from exc
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError("the model took longer than 3 minutes") from exc
        if done.returncode != 0:
            raise WorkspaceError(_agent_failure(done.returncode, done.stderr + done.stdout))
        return done.stdout

    def scaffold(self) -> list[str]:
        """Add a failing stub to the rules file for every design rule without a check, and a harness
        skeleton if there is none. Stubs fail until someone writes them, so they can't pass by accident."""
        written: list[str] = []
        rules_file = self.root / self.config["rules"]
        existing = rules_file.read_text() if rules_file.exists() else "from semantic_os import NOT_APPLICABLE, rule\n"
        have = {(m.group(1), " ".join(m.group(2).lower().split())) for m in re.finditer(r"""@rule\(\s*["']([^"']+)["']\s*,\s*["'](.+?)["']\s*\)""", existing)}
        stubs = []
        for flow in self.designs():
            design = self.draft(flow)
            for r in design.rules:
                node_id = design.qualify(r.step) if r.step else flow
                if (node_id, " ".join(r.text.lower().split())) in have:
                    continue
                name = slug(f"{r.step or flow}_{r.text}")[:60]
                stubs.append(
                    f'\n\n@rule("{node_id}", "{r.text}")\ndef {name}(ctx):\n'
                    f"    # Write this from the rule's text, not from the code. ctx.inputs / ctx.output / ctx.failed /\n"
                    f"    # ctx.root / ctx.world. Return None if it holds, NOT_APPLICABLE if this run isn't a case\n"
                    f"    # the rule is about, or a counterexample in plain words.\n"
                    f'    return "not written yet"\n'
                )
                written.append(f"{node_id}: {r.text}")
        if stubs:
            rules_file.parent.mkdir(parents=True, exist_ok=True)
            rules_file.write_text(existing.rstrip("\n") + "\n" + "".join(stubs))
        harness = self.root / self.config["harness"]
        if not harness.exists():
            harness.parent.mkdir(parents=True, exist_ok=True)
            entries = ", ".join(self.flows())
            harness.write_text(_HARNESS_STUB.format(flows=entries))
            written.append(f"harness skeleton: {self.config['harness']}")
        return written

    # --- checking -------------------------------------------------------------------

    def check(self, flow: str, cases: int | None = None) -> dict[str, Any]:
        """Run the checker on one flow; returns the receipt summary (also saved to disk)."""
        out = self.state / "receipts" / flow
        python = self.config.get("python") or sys.executable
        args = [
            python, "-m", "semantic_os", "check",
            "--design", str(self.design_path(flow)), "--code", str(self.root / self.config["code"]),
            "--cases", str(cases or self.config["cases"]), "--out", str(out),
        ]
        for key in ("rules", "harness"):
            if (self.root / self.config[key]).exists():
                args += [f"--{key}", str(self.root / self.config[key])]
        started = time.time()
        for stale in ("receipt.json", "receipt.md", "receipt.html", "trace.jsonl"):
            (out / stale).unlink(missing_ok=True)  # a crashed run must not leave the last receipt looking current
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PACKAGE_ROOT), str(self.root), os.environ.get("PYTHONPATH", "")])}
        done = subprocess.run(args, capture_output=True, text=True, cwd=self.root, env=env, timeout=900)
        summary_path = out / "receipt.json"
        if not summary_path.exists() or summary_path.stat().st_mtime < started or done.returncode not in (0, 1):
            error = (done.stderr or done.stdout).strip().splitlines()
            return {"flow": flow, "passed": False, "error": "\n".join(error[-15:]) or "check did not run", "nodes": [], "problems": []}
        return json.loads(summary_path.read_text())

    def last_check(self, flow: str) -> dict[str, Any] | None:
        path = self.state / "receipts" / flow / "receipt.json"
        return json.loads(path.read_text()) if path.exists() else None

    # --- building -------------------------------------------------------------------

    def build_state(self) -> BuildState:
        path = self.state / "build" / "state.json"
        return BuildState(**json.loads(path.read_text())) if path.exists() else BuildState()

    def _set_build(self, **changes: Any) -> BuildState:
        state = self.build_state()
        for key, value in changes.items():
            setattr(state, key, value)
        (self.state / "build" / "state.json").write_text(json.dumps(asdict(state), indent=2))
        return state

    def build_log(self, tail: int = 200) -> str:
        path = self.state / "build" / "log.txt"
        return "\n".join(path.read_text().splitlines()[-tail:]) if path.exists() else ""

    def _log(self, text: str) -> None:
        with (self.state / "build" / "log.txt").open("a") as fh:
            fh.write(text.rstrip("\n") + "\n")

    def pending(self) -> dict[str, list[str]]:
        """Designs (flows and inner layers) whose draft differs from what was built, with their changes."""
        latest = self.latest_version()
        gone = [f for f in (latest.designs if latest else {}) if f not in self.designs() and "." in f]
        if gone:
            return {**{f: self.changes(f) for f in gone}, **{flow: c for flow in self.designs() if (c := self.changes(flow))}}
        return {flow: changes for flow in self.designs() if (changes := self.changes(flow))}

    def start_build(self, mode: str | None = None, wait: bool = False) -> BuildState:
        """Hand the draft to a coding agent. ``mode`` is 'claude', 'codex' or 'handoff'."""
        mode = mode or self.config["agent"]
        if mode not in AGENTS:
            raise WorkspaceError(f"unknown agent {mode!r}; use one of {', '.join(AGENTS)}")
        if self.build_state().status in ("running", "checking"):
            raise WorkspaceError("a build is already running")
        if self.plan_state().get("status") in ("running", "waiting_for_agent"):
            raise WorkspaceError("a plan is in progress; check it (`sos plan --check`) before building")
        questions = self.questions()
        if questions:
            listed = "; ".join(f"{q['where']}: {q['topic']}?" for q in questions[:5])
            raise WorkspaceError(f"{len(questions)} open question(s) in the design: {listed}. Answer them "
                                 "(`sos questions`, or in the studio) or let the agent decide, then build.")
        self._refuse_git_in_progress()
        preexisting = self._dirty_code()  # allowed (scaffold, rename-id, your own edits); shown at approval
        summary = [f"{flow}: {c}" for flow, changes in self.pending().items() for c in changes]
        (self.state / "build" / "log.txt").write_text("")
        for leftover in ("problems.md", "attempts.md"):
            (self.state / "build" / leftover).unlink(missing_ok=True)
        brief = self.write_brief(problems=None)
        base = self._git("rev-parse", "HEAD").strip() if self._has_commits() else ""
        self._set_build(status="running", mode=mode, round=1, started_at=_now(), message="", version=None,
                        summary=summary, base_commit=base, files=[], preexisting=preexisting, attempts=0, review={})
        self._log(f"[{_now()}] build started ({mode}); brief: {brief.relative_to(self.root)}")
        if preexisting:
            self._log(f"[{_now()}] already changed before the build started (they will be part of it): {', '.join(preexisting)}")
        if mode == "handoff":
            self._run_agent(brief.read_text(), "build", "handoff")  # writes the contract only
            return self._set_build(
                status="waiting_for_agent",
                message=f"Ask your coding agent to follow {brief.relative_to(self.root)}, then press Check.",
            )
        if wait:
            self._run_agent_loop()
        else:
            threading.Thread(target=self._run_agent_loop, daemon=True).start()
        return self.build_state()

    def finish_build(self) -> BuildState:
        """Check every flow against the agent's work. If all pass, the build waits for approval."""
        state = self.build_state()
        if state.status not in ("waiting_for_agent", "failed", "running", "ready"):
            raise WorkspaceError("no build is in progress. Start one first (`sos build`, or Build in the studio).")
        self._set_build(status="checking", round=max(state.round, 1))
        results = {flow: self.check(flow) for flow in self.flows()}
        if all(r.get("passed") for r in results.values()):
            (self.state / "build" / "problems.md").unlink(missing_ok=True)
            files = self._changed_files()
            secrets_ = {f: why for f in files if (why := _secret_reason(self.root / f, f))}
            if secrets_:
                listed = "; ".join(f"{f} ({why})" for f, why in secrets_.items())
                self._log(f"[{_now()}] checks pass, but refusing to commit files that look like secrets: {listed}")
                return self._set_build(status="failed", files=files, message=(
                    f"Checks pass, but these files look like they contain secrets and would be committed: {listed}. "
                    "Remove the secret or add the file to .gitignore, then check again."))
            review = self._review(files, state.preexisting)
            self._log(f"[{_now()}] all checks pass; {len(files)} files changed; waiting for approval")
            return self._set_build(status="ready", files=files, review=review, message=(
                "All checks pass. Review the receipt, the changed checks and files, then approve to record a version."))
        problems = self._problems(results)
        (self.state / "build" / "problems.md").write_text(problems)
        with (self.state / "build" / "attempts.md").open("a") as fh:
            fh.write(f"## Attempt {state.attempts + 1} failed ({_now()})\n\n{problems}\n\n")
        self.write_brief(problems=problems)
        self._log(f"[{_now()}] checks failed:\n{problems}")
        return self._set_build(status="failed", attempts=state.attempts + 1,
                               message="Checks failed. The brief now lists the problems; fix them and check again, or edit the design.")

    def _review(self, files: list[str], preexisting: list[str]) -> dict[str, Any]:
        """What an approver should look at besides the receipt."""
        code = self.config["code"].rstrip("/") + "/"
        designs = self.config["designs"].rstrip("/") + "/"
        checks = [self.config["rules"], self.config["harness"]]
        known = lambda f: (f.startswith((code, designs)) or f in checks or f in (CONFIG_FILE, ".gitignore", *AGENT_FILES))  # noqa: E731
        diffs = {f: self._file_diff(f) for f in files if f in checks}
        return {
            "checks_diff": diffs,
            "code_and_checks_changed": bool(diffs) and any(f.startswith(code) for f in files),
            "other_files": [f for f in files if not known(f)],
            "preexisting": [f for f in preexisting if f in files],
        }

    def _file_diff(self, path: str) -> str:
        tracked = self._has_commits() and subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{path}"], cwd=self.root, capture_output=True).returncode == 0
        if tracked:
            return self._git("diff", "HEAD", "--", path)
        file = self.root / path
        return ("(new file)\n" + file.read_text()) if file.exists() else "(deleted)"

    def approve(self, note: str = "", approver: str | None = None, via: str = "terminal",
                include_other: bool = False) -> Version:
        """Record the checked build as a version: a git commit of exactly the changed files.

        ``via`` says how the approval was given ("studio", "terminal" or "unattended"); it is
        recorded honestly, because a local tool cannot prove a person pressed the button.
        """
        state = self.build_state()
        if state.status != "ready":
            raise WorkspaceError("there is no checked build waiting for approval (run a build and a check first)")
        if self._changed_files() != state.files:
            raise WorkspaceError("files changed after the check ran; check again before approving")
        others = state.review.get("other_files", [])
        if others and not include_other:
            raise WorkspaceError(
                "these files are outside the code, checks and design, and would be committed too: " + ", ".join(others[:8])
                + ". Remove them or add them to .gitignore, or commit them on purpose: `sos approve --include-other`, "
                "or tick 'also commit' in the studio.")
        results = {flow: self.last_check(flow) or {} for flow in self.flows()}
        stale = [f for f, r in results.items() if not r.get("passed")]
        if stale:
            raise WorkspaceError(f"the latest check of {', '.join(stale)} is not a pass; check again")
        summary = [f"{flow}: {c}" for flow, changes in self.pending().items() for c in changes]  # what really changed
        version = self.record_version(summary or ["(no design changes)"], results, files=state.files,
                                      approved_by=approver or self._git_user(), note=note, via=via, attempts=state.attempts)
        self._log(f"[{_now()}] approved by {version.approved_by} via {via}; recorded version {version.number} ({version.commit[:8]})")
        self._set_build(status="passed", version=version.number, message=f"Recorded version {version.number}.")
        return version

    def reject(self) -> BuildState:
        """Leave the agent's changes in place but do not record them; the build goes back to failed."""
        return self._set_build(status="failed", message="Not approved. Change the code or the design, then check again.")

    def _run_agent_loop(self) -> None:
        try:
            problems = None
            for round_ in range(1, int(self.config["max_rounds"]) + 1):
                self._set_build(status="running", round=round_)
                brief = self.write_brief(problems)
                agent = self.build_state().mode
                self._log(f"[{_now()}] round {round_}: {_AGENT_NAMES.get(agent, agent)} is building from {brief.relative_to(self.root)}")
                self._run_agent(brief.read_text(), "build", agent)
                self._log(f"[{_now()}] round {round_}: checking")
                state = self.finish_build()
                if state.status == "ready":
                    return
                problems = (self.state / "build" / "problems.md").read_text()
            self._set_build(status="failed", message=f"Still failing after {self.config['max_rounds']} rounds. See the receipt; the design or a rule may need changing.")
        except Exception as exc:  # noqa: BLE001 — surface any failure in the UI
            self._log(f"[{_now()}] error: {exc}")
            self._set_build(status="error", message=str(exc))

    def _run_agent(self, prompt: str, stage: str, agent: str) -> AgentRun:
        """Run an agent through the middle layer (semantic_os.agents, built from design/agent_run.mmd):
        the contract, the fences for this stage, then the agent on the brief."""
        try:
            return run_agent(str(self.root), agent, stage, prompt, designs=self.config["designs"].rstrip("/"),
                             python=self.config.get("python") or sys.executable, agent_args=self.config.get("agent_args") or {},
                             model=self.config.get("agent_model") or "", log_path=str(self.state / "build" / "log.txt"))
        except AgentError as exc:
            raise WorkspaceError(_agent_failure(agent, str(exc))) from exc

    def write_brief(self, problems: str | None) -> Path:
        path = self.state / "build" / "brief.md"
        sections = []
        for name in self.designs():
            draft = self.draft(name)
            changes = self.changes(name)
            kind = (f"### Inner layer `{name}`: how '{self._box_label(name)}' works ({describe_origins(draft)})"
                    if draft.is_layer else f"## Flow `{name}`")
            sections.append(
                f"{kind} ({self.design_path(name).relative_to(self.root)})\n\n"
                f"```mermaid\n{self.draft_text(name).strip()}\n```\n\n"
                + ("Changes since the last build:\n" + "\n".join(f"- {c}" for c in changes) + "\n" if changes else "No design changes since the last build.\n") + "\n"
                + _step_table(draft) + _decision_list(draft)
            )
        path.write_text(_BRIEF.format(
            code=self.config["code"], rules=self.config["rules"], harness=self.config["harness"],
            designs=self.config["designs"], flows="\n\n".join(sections),
            problems=f"\n## Problems from the last check: fix these first\n\n{problems}\n" if problems else "",
        ))
        return path

    @staticmethod
    def _problems(results: dict[str, dict[str, Any]]) -> str:
        out = []
        for flow, result in results.items():
            if result.get("passed"):
                continue
            out.append(f"### {flow}")
            if result.get("error"):
                out.append(f"The check could not run:\n```\n{result['error']}\n```")
            out += [f"- {p}" for p in result.get("problems", [])]
        return "\n".join(out)


    # --- planning: the agent fills in the lower layers, before any code -------------

    def plan_state(self) -> dict[str, Any]:
        path = self.state / "plan" / "state.json"
        return json.loads(path.read_text()) if path.exists() else {"status": "idle"}

    def _set_plan(self, **changes: Any) -> dict[str, Any]:
        state = {**self.plan_state(), **changes}
        (self.state / "plan" / "state.json").write_text(json.dumps(state, indent=2))
        return state

    def start_plan(self, mode: str = "mixed", agent: str | None = None, wait: bool = False) -> dict[str, Any]:
        """Ask the agent to fill in how each box works: inner layers and decisions, but no code.

        ``mode`` is 'ask', 'mixed' or 'auto' (see PLAN_MODES). ``agent`` is 'claude', 'codex' or 'handoff'.
        """
        if mode not in PLAN_MODES:
            raise WorkspaceError(f"plan mode must be one of {', '.join(PLAN_MODES)}")
        agent = agent or self.config["agent"]
        if agent not in AGENTS:
            raise WorkspaceError(f"unknown agent {agent!r}; use one of {', '.join(AGENTS)}")
        if self.build_state().status in ("running", "checking"):
            raise WorkspaceError("a build is running; wait for it before planning")
        before = {d: self.draft_text(d) for d in self.designs()}
        (self.state / "plan" / "before.json").write_text(json.dumps(before, indent=2))
        brief = self.state / "plan" / "brief.md"
        brief.write_text(self._plan_brief(mode))
        state = self._set_plan(status="running", mode=mode, agent=agent, started_at=_now(), message="",
                               code_before=self._dirty_code(), notes=[])
        if agent == "handoff":
            self._run_agent(brief.read_text(), "plan", "handoff")  # writes the contract only
            return self._set_plan(status="waiting_for_agent", message=(
                f"Ask your coding agent to follow {brief.relative_to(self.root)}, then press Check plan "
                "(`sos plan --check`)."))
        def run() -> None:
            try:
                self._run_agent(brief.read_text(), "plan", agent)
                self.finish_plan()
            except Exception as exc:  # noqa: BLE001
                self._set_plan(status="failed", message=str(exc))
        if wait:
            run()
        else:
            threading.Thread(target=run, daemon=True).start()
        return state

    def finish_plan(self) -> dict[str, Any]:
        """Check what the agent planned and enforce the rules of planning:

        - your own layer keeps its steps, arrows and rules; the agent may only add decisions to it
        - nothing the agent wrote can be marked *stated*: only you state things
        - the mode decides what becomes a question: in 'auto' none do, in 'ask' every decision does
        - no code is written while planning
        """
        state = self.plan_state()
        if state.get("status") not in ("running", "waiting_for_agent", "failed", "ready"):
            raise WorkspaceError("no plan is in progress. Start one (`sos plan`, or Plan in the studio).")
        before: dict[str, str] = json.loads((self.state / "plan" / "before.json").read_text())
        mode = state.get("mode", "mixed")
        notes: list[str] = []
        try:
            for flow in self.flows():
                old = parse_design(before[flow]) if flow in before else None
                new = self.draft(flow)
                if old is not None:
                    kept = parse_design(before[flow])
                    if render_mermaid(_without_decisions(old)) != render_mermaid(_without_decisions(new)):
                        notes.append(f"{flow}: the agent changed your own layer (steps, arrows or rules); that was undone, "
                                     "only its decisions were kept")
                    old_keys = {d.key for d in old.decisions}
                    kept.decisions = old.decisions + [d for d in new.decisions if d.key not in old_keys]
                    new = kept
                self._enforce_origins(flow, new, parse_design(before[flow]) if flow in before else None, mode, notes)
                for layer in self.layers(flow):
                    design = self.draft(layer)
                    self._enforce_origins(layer, design, parse_design(before[layer]) if layer in before else None, mode, notes)
            from semantic_os.layers import discover_layers
            for flow in self.flows():
                discover_layers(self.draft(flow), self.design_path(flow))  # misplaced or mislabeled layers fail here
        except (DesignError, WorkspaceError) as exc:
            return self._set_plan(status="failed", message=f"The plan does not parse: {exc}. Fix it and check again.")
        wrote_code = [f for f in self._dirty_code() if f not in state.get("code_before", [])]
        if wrote_code:
            notes.append(f"the agent changed code while planning ({', '.join(wrote_code[:5])}); planning should not "
                         "write code. Those changes are still in your working tree; the build will check them.")
        questions = self.questions()
        message = (f"Plan ready, {len(questions)} question(s) for you." if questions
                   else "Plan ready. Nothing is waiting on you; build when you like.")
        return self._set_plan(status="ready", notes=notes, message=message)

    def _enforce_origins(self, flow: str, design: Design, before: Design | None, mode: str, notes: list[str]) -> None:
        was = {d.key: d for d in before.decisions} if before else {}
        for d in design.decisions:
            old = was.get(d.key)
            if old is not None and (old.choice, old.origin) == (d.choice, d.origin):
                continue  # not touched by this plan
            if d.origin == "stated" and not (old and old.origin == "stated" and old.choice == d.choice):
                d.origin = "filled"
                notes.append(f"{flow}: '{d.topic}' was marked stated by the agent; only you state things, so it is filled")
            if mode == "auto" and d.origin == "open":
                d.origin, d.choice = "assumed", d.choice or (d.options[0] if d.options else "")
            if mode == "ask" and d.origin in ("filled", "assumed"):
                d.origin, d.options = "open", d.options or ([d.choice] if d.choice else [])
        fresh = [n for n in design.directive_list("stated") if not (before and n in before.directive_list("stated"))]
        if fresh and design.is_layer:
            design.directives["stated"] = [n for n in design.directive_list("stated") if n not in fresh]
            design.directives.setdefault("filled", []).extend(fresh)
            notes.append(f"{flow}: steps {', '.join(fresh)} were marked stated by the agent; they are filled")
        if design.is_layer and "origin" not in design.directives:
            design.directives = {"origin": ["filled"], **design.directives}
        text = render_mermaid(design)
        if text != self.draft_text(flow):
            self.save_draft(flow, text, note="plan: origins checked")

    def _plan_brief(self, mode: str) -> str:
        sections = []
        for flow in self.flows():
            sections.append(f"## Flow `{flow}` ({self.design_path(flow).relative_to(self.root)})\n\n"
                            f"```mermaid\n{self.draft_text(flow).strip()}\n```\n")
            for layer in self.layers(flow):
                sections.append(f"### Inner layer `{layer}` ({self.design_path(layer).relative_to(self.root)})\n\n"
                                f"```mermaid\n{self.draft_text(layer).strip()}\n```\n")
        return _PLAN_BRIEF.format(mode=mode, mode_text=PLAN_MODES[mode], designs=self.config["designs"],
                                  flows="\n".join(sections), mode_rules=_PLAN_MODE_RULES[mode])

    # --- questions and decisions ----------------------------------------------------

    def decisions(self) -> list[dict[str, Any]]:
        """Every decision in every layer, with who made it."""
        out = []
        for flow in self.designs():
            design = self.draft(flow)
            for d in design.decisions:
                node = design.qualify(d.step) if d.step else flow
                where = (design.label(node) if d.step else (flow if not design.is_layer else self._box_label(flow)))
                out.append({"id": f"{flow}|{d.key}", "design": flow, "step": d.step, "where": where, "topic": d.topic,
                            "choice": d.choice, "origin": d.origin, "options": d.options, "layer": design.is_layer})
        return out

    def questions(self) -> list[dict[str, Any]]:
        return [d for d in self.decisions() if d["origin"] == "open"]

    def _box_label(self, layer: str) -> str:
        outer, box = layer.rsplit(".", 1)
        try:
            return self.draft(outer).labels.get(box, box)
        except WorkspaceError:
            return box

    def find_decision(self, ref: str) -> dict[str, Any]:
        """A decision by its id, a number from `sos questions`, or words from its topic."""
        items = self.decisions()
        if ref.isdigit():
            questions = self.questions()
            if 1 <= int(ref) <= len(questions):
                return questions[int(ref) - 1]
        exact = [d for d in items if d["id"] == ref]
        if exact:
            return exact[0]
        words = ref.lower()
        matches = [d for d in items if words in d["topic"].lower() or words in d["id"].lower()]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise WorkspaceError(f"no decision matches '{ref}'")
        raise WorkspaceError(f"'{ref}' matches several decisions: " + "; ".join(f"{d['where']}: {d['topic']}" for d in matches[:6]))

    def answer(self, ref: str, choice: str | None = None, reject: bool = False, agent_decides: bool = False) -> dict[str, Any]:
        """Answer a question (or change any decision).

        ``choice``: an option's number or text, or your own words; it becomes *stated*.
        ``agent_decides``: leave it to the agent (it becomes *filled*, keeping the proposal).
        ``reject``: none of these; the proposal is dropped and the next plan must offer another.
        """
        item = self.find_decision(ref)
        design = self.draft(item["design"])
        d = next(x for x in design.decisions if f"{item['design']}|{x.key}" == item["id"])
        if reject:
            d.options = [o for o in d.options if o != d.choice]
            d.choice, d.origin = "", "open"
            note = f"rejected the proposal for '{d.topic}'"
        elif agent_decides:
            d.choice = d.choice or (d.options[0] if d.options else "")
            if not d.choice:
                raise WorkspaceError("there is no proposal to accept yet; run a plan so the agent proposes one")
            d.origin, d.options = "filled", []
            note = f"left '{d.topic}' to the agent"
        else:
            if not choice:
                raise WorkspaceError("give a choice: an option's number or text, or your own words")
            if choice.isdigit() and 1 <= int(choice) <= len(d.options):
                choice = d.options[int(choice) - 1]
            d.choice, d.origin, d.options = choice.strip(), "stated", []
            note = f"decided '{d.topic}': {d.choice}"
            if d.step and design.step_origin(d.step) == "assumed" and all(
                    x.origin in ("stated", "filled") for x in design.decisions_for(d.step)):
                # the guess this step stood for is now settled by you; the step itself is still the agent's
                design.directives["assumed"] = [n for n in design.directive_list("assumed") if n != d.step]
        self.save_draft(item["design"], render_mermaid(design), note=note)
        return {**item, "choice": d.choice, "origin": d.origin, "note": note}

    def keep(self, ref: str) -> dict[str, Any]:
        """Make the agent's decision yours: it becomes *stated*, and later plans won't change it."""
        item = self.find_decision(ref)
        if item["origin"] == "open":
            raise WorkspaceError("that is an open question; answer it instead")
        return self.answer(ref, choice=item["choice"])

    def decide(self, flow: str, topic: str, choice: str, step: str | None = None) -> dict[str, Any]:
        """State a lower-level decision yourself, e.g. ``storage = Postgres`` on a box."""
        design = self.draft(flow)
        local = _find(design, step) if step else None
        key = f"{local or ''}/{slug(topic)}"
        existing = next((d for d in design.decisions if d.key == key), None)
        if existing:
            existing.choice, existing.origin, existing.options = choice, "stated", []
        else:
            design.decisions.append(Decision(local, topic.strip(), choice.strip(), "stated"))
        self.save_draft(flow, render_mermaid(design), note=f"decided {topic}: {choice}")
        return {"id": f"{flow}|{key}", "topic": topic, "choice": choice, "origin": "stated"}

    def record_decision(self, flow: str, topic: str, choice: str, step: str | None = None, origin: str = "filled",
                        options: list[str] | None = None) -> dict[str, Any]:
        """An agent records a lower-level choice (from the sos tools). Never *stated*, and it may not
        overwrite a decision you stated."""
        if origin not in ("filled", "assumed", "open"):
            raise WorkspaceError(f"an agent records decisions as filled, assumed or open, not {origin!r}; only you state things")
        design = self.draft(flow)
        local = _find(design, step) if step else None
        key = f"{local or ''}/{slug(topic)}"
        existing = next((d for d in design.decisions if d.key == key), None)
        if existing and existing.origin == "stated":
            raise WorkspaceError(f"'{topic}' was stated by the user ({existing.choice}); follow it, or ask them to change it")
        choice = choice.strip() or "?"
        if existing:
            existing.choice, existing.origin, existing.options = choice, origin, list(options or [])
        else:
            design.decisions.append(Decision(local, topic.strip(), choice, origin, list(options or [])))
        self.save_draft(flow, render_mermaid(design), note=f"agent recorded {topic}: {choice} ({origin})")
        recorded = next(d for d in self.draft(flow).decisions if d.key == key)
        return {"id": f"{flow}|{key}", "text": recorded.text(), "origin": recorded.origin}

    # --- versions -------------------------------------------------------------------

    def versions(self) -> list[Version]:
        items = [Version(**json.loads(p.read_text())) for p in (self.state / "versions").glob("*.json")]
        return sorted(items, key=lambda v: v.number)

    def latest_version(self) -> Version | None:
        versions = self.versions()
        return versions[-1] if versions else None

    def record_version(self, summary: list[str], results: dict[str, dict[str, Any]], files: list[str],
                       approved_by: str, note: str = "", rollback_of: int | None = None, via: str = "terminal",
                       attempts: int = 0) -> Version:
        with self._lock:
            number = (self.latest_version().number + 1) if self.latest_version() else 1
            title = f"Roll back to version {rollback_of}" if rollback_of else f"Build version {number}"
            body = "\n".join(f"- {s}" for s in summary[:30])
            listed = "\n".join(f"  {f}" for f in files[:60])
            trailer = (f"Semantic-OS-Version: {number}\nApproved-by: {approved_by}\nApproved-via: {via}"
                       + (f"\nApproval-note: {note}" if note else "") + (f"\nFailed-attempts: {attempts}" if attempts else ""))
            if files:
                present = [f for f in files if (self.root / f).exists()]
                gone = [f for f in files if f not in present]
                if present:
                    self._git("add", "-A", "--", *present)
                if gone:
                    self._git("rm", "-q", "--cached", "--ignore-unmatch", "--", *gone)
                staged = set(self._git("diff", "--cached", "--name-only", "-z").split("\0")) - {""}
                extra = staged - set(files)
                if extra:
                    raise WorkspaceError("other files are staged in git and would be committed too: "
                                         + ", ".join(sorted(extra)[:8]) + ". Unstage them first.")
                self._git("commit", "-q", "-m", f"{title}\n\n{body}\n\nFiles:\n{listed}\n\n{trailer}\n")
            commit = self._git("rev-parse", "HEAD").strip() if self._has_commits() else ""
            version = Version(
                number=number, created_at=_now(), commit=commit,
                designs={flow: self.draft_text(flow) for flow in self.designs()},
                summary=summary, receipts={f: {k: r.get(k) for k in ("passed", "counts", "summary")} for f, r in results.items()},
                rollback_of=rollback_of, approved_by=approved_by, note=note, files=files,
                approved_via=via, attempts=attempts,
            )
            (self.state / "versions" / f"{number:04d}.json").write_text(json.dumps(asdict(version), indent=2))
            frozen = self.state / "versions" / f"{number:04d}"
            for flow in self.flows():
                source = self.state / "receipts" / flow
                if source.exists():
                    shutil.copytree(source, frozen / flow, dirs_exist_ok=True)
            frozen.mkdir(parents=True, exist_ok=True)
            for name in ("log.txt", "attempts.md", "brief.md"):  # the build's history, failed attempts included
                if (self.state / "build" / name).exists():
                    shutil.copy2(self.state / "build" / name, frozen / f"build-{name}")
            return version

    def foreign_commits(self, number: int) -> list[str]:
        """Commits after version ``number`` that Semantic OS did not make (a rollback undoes them too)."""
        target = next((v for v in self.versions() if v.number == number), None)
        if target is None or not target.commit:
            return []
        log = self._git("log", "--format=%h %s%x00%b%x01", f"{target.commit}..HEAD")
        out = []
        for entry in filter(None, (e.strip() for e in log.split("\x01"))):
            head, _, body = entry.partition("\x00")
            if "Semantic-OS-Version:" not in body:
                out.append(head)
        return out

    def rollback(self, number: int, force: bool = False, approver: str | None = None) -> Version:
        """Restore the code and design of version ``number`` as a new version. Nothing is deleted from history.

        The restored tree is checked first; if a check fails, nothing changes unless ``force``.
        """
        target = next((v for v in self.versions() if v.number == number), None)
        if target is None:
            raise WorkspaceError(f"no version {number}")
        self._refuse_git_in_progress()
        dirty = self._dirty_code(include_config=True) + [str(self.design_path(f).relative_to(self.root)) for f in self.pending()]
        dirty += [f for f in self._status_paths() if f.startswith(self.config["designs"].rstrip("/") + "/")
                  and f not in dirty]
        if dirty:
            raise WorkspaceError("there are uncommitted or unbuilt changes; build, commit or discard them before rolling back: "
                                 + ", ".join(dirty[:8]))
        head = self._git("rev-parse", "HEAD").strip()
        foreign = self.foreign_commits(number)
        try:
            self._git("read-tree", "-u", "--reset", target.commit)
            results = {flow: self.check(flow) for flow in self.flows()}
            failing = [f for f, r in results.items() if not r.get("passed")]
            if failing and not force:
                raise WorkspaceError(
                    f"the checks fail on version {number}'s code ({', '.join(failing)}: "
                    + "; ".join((results[f].get("problems") or [results[f].get("error", "")])[0] for f in failing)
                    + "). That can be the old code or the checker setup. Nothing was changed. "
                    "Use `sos rollback --force` (or force in the studio) to roll back anyway.")
            files = self._changed_files()
        except Exception:
            self._git("read-tree", "-u", "--reset", head)  # put everything back as it was
            raise
        summary = [f"Rolled back to version {number} (commit {target.commit[:8]})"]
        if foreign:
            summary.append(f"This also undid {len(foreign)} commit(s) made outside Semantic OS: " + "; ".join(foreign[:5]))
        version = self.record_version(summary, results, files=files, approved_by=approver or self._git_user(),
                                      note="rollback" + (" (forced, checks failing)" if failing else ""), rollback_of=number)
        self._log(f"[{_now()}] rolled back to version {number}; recorded version {version.number}")
        self._set_build(status="passed", mode="rollback", version=version.number, summary=summary, files=files,
                        message=f"Rolled back to v{number}; recorded as v{version.number}.")
        return version

    # --- git ------------------------------------------------------------------------

    def _git(self, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True)
        if done.returncode != 0:
            raise WorkspaceError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
        return done.stdout

    def _dirty_code(self, include_config: bool = False) -> list[str]:
        """Uncommitted files other than the design (and the config, unless asked)."""
        if not (self.root / ".git").exists() or not self._has_commits():
            return []
        designs = self.config["designs"].rstrip("/") + "/"
        return [p for p in self._status_paths()
                if not p.startswith(designs) and not p.startswith(STATE_DIR) and (include_config or p != CONFIG_FILE)]

    def _changed_files(self) -> list[str]:
        """Every file the build would commit: changed, added or deleted since the last commit."""
        return sorted(p for p in self._status_paths() if not p.startswith(STATE_DIR))

    def _status_paths(self) -> list[str]:
        out = self._git("status", "--porcelain", "--untracked-files=all", "-z")
        paths, entries = [], out.split("\0")
        i = 0
        while i < len(entries):
            entry = entries[i]
            if len(entry) > 3:
                paths.append(entry[3:])
                if entry[0] in "RC":
                    i += 1  # the rename's source path follows
            i += 1
        return paths

    def _refuse_git_in_progress(self) -> None:
        git_dir = self.root / ".git"
        for marker, what in (("sequencer", "a revert or cherry-pick"), ("MERGE_HEAD", "a merge"),
                             ("REVERT_HEAD", "a revert"), ("rebase-merge", "a rebase"), ("rebase-apply", "a rebase")):
            if (git_dir / marker).exists():
                raise WorkspaceError(f"git is in the middle of {what}; finish or abort it first (e.g. `git revert --abort`)")

    def _git_user(self) -> str:
        """Who git would record as the author (the same identity the commit gets)."""
        try:
            ident = self._git("var", "GIT_AUTHOR_IDENT").strip()
        except WorkspaceError:
            return "unknown"
        return re.sub(r"\s+\d+\s+[+-]\d{4}$", "", ident)

    def _has_commits(self) -> bool:
        return subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=self.root, capture_output=True).returncode == 0

    # --- summary for the studio -----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        flows = []
        for flow in self.flows():
            entry = self._design_entry(flow, self.last_check(flow))
            entry["layers"] = [self._design_entry(layer, ((entry.get("check") or {}).get("layers") or {}).get(layer))
                               for layer in self.layers(flow)]
            inner = {layer["name"]: layer for layer in entry["layers"]}
            for design_entry in [entry, *entry["layers"]]:
                for step in design_entry["steps"]:
                    child = inner.get(f"{design_entry['name']}.{step['id']}")
                    step["inner"] = child["name"] if child else None
                    step["inside"] = child["summary"] if child else ""
            flows.append(entry)
        return {
            "root": str(self.root), "name": self.root.name, "config": self.config, "flows": flows,
            "versions": [asdict(v) | {"foreign": self.foreign_commits(v.number) if i else []}
                         for i, v in enumerate(reversed(self.versions()))],
            "build": asdict(self.build_state()), "log": self.build_log(80),
            "questions": self._safe(self.questions, []), "plan": self.plan_state(), "plan_modes": PLAN_MODES,
        }

    @staticmethod
    def _safe(fn: Any, default: Any) -> Any:
        try:
            return fn()
        except (DesignError, WorkspaceError):
            return default

    def _design_entry(self, name: str, check: dict[str, Any] | None) -> dict[str, Any]:
        """What the studio shows for one design: a flow, or the inner layer of a box."""
        try:
            draft = self.draft(name)
            return {
                "name": name, "file": str(self.design_path(name).relative_to(self.root)), "layer": draft.is_layer,
                "box": self._box_label(name) if draft.is_layer else None,
                "summary": describe_origins(draft), "text": self.draft_text(name), "built": self.built_text(name) is not None,
                "changes": self.changes(name), "diagram": self.diff_diagram(name),
                "steps": [
                    {"id": n, "label": draft.labels[n], "rules": draft.rules_for(draft.qualify(n)),
                     "next": sorted(b for a, b in draft.edges if a == n), "prev": sorted(a for a, b in draft.edges if b == n),
                     "nondeterministic": n in draft.directive_list("nondeterministic"),
                     "decision": draft.shapes.get(n) == "{", "origin": draft.step_origin(n),
                     "decisions": [_decision_json(name, d) for d in draft.decisions_for(n)],
                     "labels": {b: draft.edge_labels[(a, b)] for a, b in draft.edges if a == n and (a, b) in draft.edge_labels}}
                    for n in draft.labels
                ],
                "flow_rules": draft.rules_for(draft.flow),
                "flow_decisions": [_decision_json(name, d) for d in draft.decisions_for(None)],
                "check": check, "error": None,
            }
        except DesignError as exc:
            path = self.design_path(name)
            return {"name": name, "text": path.read_text() if path.exists() else "", "error": str(exc), "changes": [],
                    "steps": [], "layer": "." in name, "summary": "", "flow_decisions": [], "flow_rules": []}


# --- compose operations ------------------------------------------------------------------


def _apply(design: Design, op: str, a: dict[str, Any]) -> str:
    def need(key: str) -> str:
        value = str(a.get(key) or "").strip()
        if not value:
            raise WorkspaceError(f"'{op}' needs '{key}'")
        return value

    def step(key: str) -> str:
        value = need(key)
        if value not in design.labels:
            by_label = [n for n, label in design.labels.items() if label.lower() == value.lower()]
            if len(by_label) == 1:
                return by_label[0]
            raise WorkspaceError(f"no step '{value}' in flow '{design.flow}' (steps: {', '.join(design.labels)})")
        return value

    def add_edge(x: str, y: str, label: str = "") -> None:
        if (x, y) not in design.edges:
            design.edges.add((x, y))
            design.edge_order.append((x, y))
        if label:
            design.edge_labels[(x, y)] = label

    if op == "add_step":
        label = need("label")
        new_id = slug(a.get("id") or label)
        if new_id in design.labels:
            raise WorkspaceError(f"a step '{new_id}' already exists")
        after = [_find(design, s) for s in _as_list(a.get("after"))]
        before = [_find(design, s) for s in _as_list(a.get("before"))]
        branch = bool(a.get("branch")) or a.get("insert") is False
        notes: list[str] = []
        if after and not before and not branch:
            for x in after:
                successors = [q for p, q in design.edges if p == x]
                if len(successors) > 1 and design.shapes.get(x) != "{":
                    names = ", ".join(design.labels[q] for q in successors)
                    raise WorkspaceError(
                        f"'{design.labels[x]}' already leads to {names}, so it is unclear where '{label}' goes. "
                        f"Say which step it comes before (--before), or add it as another branch (--branch)."
                    )
        design.labels[new_id] = label
        if a.get("decision"):
            design.shapes[new_id] = "{"
        if after and before:
            for x in after:
                for y in before:
                    design.edges.discard((x, y))  # the new step goes between them
        for x in after:
            add_edge(x, new_id)
        for y in before:
            add_edge(new_id, y)
        if after and not before:
            for x in after:
                successors = [q for p, q in design.edges if p == x and q != new_id]
                if branch or design.shapes.get(x) == "{" or not successors:
                    if successors:
                        why = "it is a decision" if design.shapes.get(x) == "{" and not branch else "you asked for a branch"
                        notes.append(f"added as a new branch from '{design.labels[x]}' ({why}); label the arrow with `sos label`")
                    continue
                for q in successors:  # exactly one: insert between x and it
                    design.edges.discard((x, q))
                    add_edge(new_id, q, design.edge_labels.pop((x, q), ""))
                    notes.append(f"inserted between '{design.labels[x]}' and '{design.labels[q]}'")
        return f"add step {label}" + (f" ({'; '.join(notes)})" if notes else "")
    if op == "rename_step":
        node = step("step")
        design.labels[node] = need("label")
        return f"rename {node}"
    if op == "rename_id":
        node = step("step")
        new_id = slug(need("new_id"))
        if new_id in design.labels:
            raise WorkspaceError(f"a step '{new_id}' already exists")
        design.labels = {(new_id if k == node else k): v for k, v in design.labels.items()}
        swap = lambda x: new_id if x == node else x  # noqa: E731
        design.edge_order = [(swap(a), swap(b)) for a, b in design.edge_order]
        design.edges = {(swap(a), swap(b)) for a, b in design.edges}
        design.edge_labels = {(swap(a), swap(b)): l for (a, b), l in design.edge_labels.items()}
        if node in design.shapes:
            design.shapes[new_id] = design.shapes.pop(node)
        for r in design.rules:
            r.step = swap(r.step) if r.step else r.step
        for key in design.directives:
            design.directives[key] = [swap(v) for v in design.directives[key]]
        return f"renamed id {node} to {new_id}"
    if op == "set_decision":
        node = step("step")
        if a.get("value", True):
            design.shapes[node] = "{"
        else:
            design.shapes.pop(node, None)
        return f"decision {node}"
    if op == "label_arrow":
        edge = (step("from"), step("to"))
        if edge not in design.edges:
            raise WorkspaceError("those steps are not connected")
        label = str(a.get("label") or "").strip()
        if label:
            design.edge_labels[edge] = label
        else:
            design.edge_labels.pop(edge, None)
        return "label arrow"
    if op == "remove_step":
        node = step("step")
        dropped = [r.text for r in design.rules if r.step == node]
        preds = [p for p, q in design.edges if q == node]
        succs = [q for p, q in design.edges if p == node]
        design.edges = {e for e in design.edges if node not in e}
        if a.get("reconnect", True):
            for p in preds:
                for q in succs:
                    add_edge(p, q)
        del design.labels[node]
        design.rules = [r for r in design.rules if r.step != node]
        for key in list(design.directives):
            design.directives[key] = [v for v in design.directives[key] if v != node]
        return f"remove {node}" + (f" (and its rules: {'; '.join(dropped)})" if dropped else "")
    if op == "connect":
        add_edge(step("from"), step("to"), str(a.get("label") or ""))
        return "connect"
    if op == "disconnect":
        edge = (step("from"), step("to"))
        if edge not in design.edges:
            raise WorkspaceError("those steps are not connected")
        design.edges.discard(edge)
        return "disconnect"
    if op == "add_rule":
        target = a.get("step")
        node = None if target in (None, "", design.flow) else step("step")
        design.rules.append(DesignRule(node, need("text")))
        return "add rule"
    if op == "remove_rule":
        target = a.get("step")
        node = None if target in (None, "", design.flow) else step("step")
        text = need("text")
        before = len(design.rules)
        design.rules = [r for r in design.rules if not (r.step == node and r.text == text)]
        if len(design.rules) == before:
            raise WorkspaceError("no such rule")
        return "remove rule"
    if op == "set_nondeterministic":
        node = step("step")
        values = [v for v in design.directive_list("nondeterministic") if v != node]
        if a.get("value", True):
            values.append(node)
        design.directives["nondeterministic"] = values
        return f"nondeterministic {node}"
    raise WorkspaceError(f"unknown edit '{op}'")


def _find(design: Design, value: str) -> str:
    value = value.strip()
    if value in design.labels:
        return value
    matches = [n for n, label in design.labels.items() if label.lower() == value.lower()]
    if len(matches) == 1:
        return matches[0]
    raise WorkspaceError(f"no step '{value}' in flow '{design.flow}' (steps: {', '.join(design.labels)})")


def _as_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [v for v in (s.strip() for s in value.split(",")) if v]
    return [str(v) for v in value]


def _decision_json(design: str, d: Decision) -> dict[str, Any]:
    return {"id": f"{design}|{d.key}", "topic": d.topic, "choice": d.choice, "origin": d.origin, "options": d.options}


def _without_decisions(design: Design) -> Design:
    copy_ = parse_design(render_mermaid(design))
    copy_.decisions = []
    return copy_


def _decision_list(design: Design) -> str:
    if not design.decisions:
        return ""
    rows = ["\nDecisions (follow them; stated ones are the user's and must not change):"]
    for d in design.decisions:
        on = f" on {design.labels.get(d.step, d.step)}" if d.step else ""
        rows.append(f"- {d.topic}{on}: {d.choice or '(open question, not answered)'} ({d.origin})")
    return "\n".join(rows) + "\n"


def _step_table(design: Design) -> str:
    rows = ["| Step | Annotate with | Rules (each needs one `@rule` with exactly this text) |", "|---|---|---|"]
    rows.append(f"| (whole flow) | `@node(\"{design.flow}\")` on the entry point | {'<br>'.join(design.rules_for(design.flow)) or '—'} |")
    for n, label in design.labels.items():
        rules = design.rules_for(design.qualify(n))
        rows.append(f"| {label} | `@node(\"{design.qualify(n)}\")` | {'<br>'.join(rules) or '—'} |")
    return "\n".join(rows) + "\n"


_SECRET_CONTENT = [
    (re.compile(r"[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s@/]+@"), "a URL with a password"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "an AWS access key"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "a private key"),
    (re.compile(r"\b(sk|rk)-[A-Za-z0-9_-]{20,}"), "an API key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "a GitHub token"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "a Slack token"),
    (re.compile(r"(?i)\b(password|passwd|secret|api_?key|token)\s*[:=]\s*(['\"]?[^\s'\"]{6,})"), "a password or key assignment"),
]


_ASSIGNMENT = "a password or key assignment"


def _secret_reason(path: Path, name: str) -> str:
    """Why a file looks like it holds a secret, or "" if it doesn't."""
    if _looks_secret(name):
        return "its name"
    try:
        if not path.is_file() or path.stat().st_size > 1_000_000:
            return ""
        text = path.read_text(errors="ignore")
    except OSError:
        return ""
    for pattern, what in _SECRET_CONTENT:
        for match in pattern.finditer(text):
            if what == _ASSIGNMENT and _not_a_literal(match.group(2)):
                continue
            return f"it contains {what}"
    return ""


def _not_a_literal(value: str) -> bool:
    """`TOKEN = secrets.token_urlsafe(16)`, `"__TOKEN__"`, `${API_KEY}`: code or a placeholder, not a secret."""
    value = value.strip("'\"")
    return ("(" in value or re.fullmatch(r"__\w+__", value) is not None or value[:1] in "${<"
            or re.fullmatch(r"[A-Za-z_][\w.]*", value) is not None and "." in value)


_SECRET_NAMES = (".env", ".pem", ".key", ".p12", "id_rsa", "id_ed25519", "credentials", "secret", ".netrc")


def _looks_secret(path: str) -> bool:
    name = Path(path).name.lower()
    return name.startswith(".env") or any(token in name for token in _SECRET_NAMES[1:])


_AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex", "handoff": "your agent"}
AGENT_FILES = ("CLAUDE.md", "AGENTS.md", ".mcp.json", ".claude/settings.json")


def _agent_failure(agent: str | int, output: str) -> str:
    name = _AGENT_NAMES.get(str(agent), "The model") if isinstance(agent, str) else "Claude Code"
    lowered = output.lower()
    if "authenticate" in lowered or "login" in lowered or "log in" in lowered:
        return (f"{name} is not signed in for headless use (it said: {output.strip().splitlines()[-1][:160]}). "
                "Sign it in from a terminal, or use hand-off (`sos build --handoff`, or 'hand off to my agent' in the "
                "studio; `sos setup` gives your agent the guard and the sos tools). To edit the design without a "
                "model, use the compose tools (`sos add-step`, `sos rule`, …).")
    if isinstance(agent, int):
        return f"Claude Code exited with code {agent}: {output.strip()[-400:]}"
    return f"{output.strip()[-600:]}"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


_EDIT_PROMPT = """You edit software designs written as Mermaid flowcharts for Semantic OS.

Rules for the format:
- Keep the first line exactly: %% flow: {flow}
- Steps are boxes: id[Label] (or id{{Label}} for a decision). ids are lower_snake_case and stable:
  never rename an existing id, only its label.
- Arrows: a --> b, with optional labels a -->|yes| b.
- Behavior rules are comment lines: `%% rule <step_id>: <plain sentence>` for one step,
  `%% rule: <sentence>` for the whole flow. Write rules as checkable facts about inputs and outputs.
- `%% nondeterministic: <ids>` lists steps that may give different results for the same input
  (LLM calls, clocks, randomness). `%% io: <patterns>` lists the project's I/O calls.
- Keep everything the instruction does not ask to change exactly as it is.

Current design:
```mermaid
{design}
```

Change requested: {instruction}

Reply with the complete new design in one ```mermaid block, then one line starting
with NOTE: that says in plain words what you changed or anything you were unsure about."""


_HARNESS_STUB = '''"""Drives the flows ({flows}) with generated cases. Semantic OS records every annotated step."""
import random


def run(cases: int, seed: int):
    rng = random.Random(seed)
    world = None  # build fake external services and test data here, using rng only
    for _ in range(cases):
        pass  # call a flow's entry point with varied inputs; reach every arrow in the design
    return world  # rules see this as ctx.world
'''


_PLAN_MODE_RULES = {
    "ask": "Write **every** decision as an open question with your proposal first:\n"
           "`%% decision <step>: <topic> = <your proposal> (open) options: <proposal> | <alternative> | ...`.\n"
           "Nothing is decided until the user answers.",
    "mixed": "Implementation details (storage, schema, libraries, data structures, retry mechanics) are yours:\n"
             "write them as `(filled)`. Anything that changes behavior the user would notice and the design does\n"
             "not settle (partial failures, limits, what happens on a decline, ordering, retention) is a question:\n"
             "`%% decision <step>: <topic> = <your proposal> (open) options: <proposal> | <alternative> | ...`.",
    "auto": "Decide everything yourself. Implementation details are `(filled)`. Anything that changes behavior\n"
            "the user would notice and the design does not settle is `(assumed)`, so the user can find it later.\n"
            "Ask nothing.",
}


_PLAN_BRIEF = """# Plan brief from Semantic OS (mode: {mode}, the agent {mode_text})

Fill in how each box of the design works, one layer down. **Do not write code**: only design
files under `{designs}/`. The user reviews the plan before anything is built.

## What to write

1. For each box that does real work (I/O such as a database, network, payment or LLM call;
   anything that may vary; anything with more than one meaningful sub-step), write its
   **inner layer**: `{designs}/<flow>/<box>.mmd`, starting with

   ```
   %% flow: <flow>.<box>
   %% origin: filled
   flowchart LR
       ...the box's inner steps and arrows...
   ```

   Same format as the flow: steps, labeled arrows for decisions, `%% rule <step>: ...` for
   checkable facts about the inner steps, `%% nondeterministic: <steps>` for inner steps that
   may vary. Every I/O call must get an inner step of its own, so tests can replace it. A box
   that is simple and pure needs no inner layer. Go one more level down only if an inner step
   is itself complex.
2. Record lower-level **decisions** in the inner layer (or, for a box with no inner layer, in
   the flow's own file, as the only change you make there):
   `%% decision <step>: <topic> = <choice> (filled)`, or `%% decision: ...` for the whole box.
   Topics: storage, schema, external services, libraries, error and retry policy, concurrency,
   data retention, and any behavior the design leaves open.
3. {mode_rules}

## What not to do

- Do not change the user's own design: its steps, arrows and rules stay exactly as they are.
- Never mark anything `(stated)`: stated means the user said it.
- Keep every decision already marked `(stated)` exactly as it is; it is the user's.
- Do not write or change code, rules or the harness.

## The design

{flows}
When you are done, Semantic OS checks the plan and shows the user what you filled in.
"""


_BRIEF = """# Build brief from Semantic OS

The design below is the source of truth. Make the code match it. Do not edit the design
files under `{designs}/`; if the design looks wrong or impossible, say so in your final
message instead.
{problems}
## How code maps to the design

- Code lives under `{code}/`.
- Each flow has one entry point decorated `@node("<flow>")`. Each step `x` is implemented by
  exactly one function decorated `@node("<flow>.x")`, or a `with node("<flow>.x"):` block.
  `from semantic_os import node`. The entry point calls the steps in the order of the arrows.
- All I/O (database, network, LLM, files) happens inside a step, never in the code between steps.
- Clock, randomness and IDs are only used inside steps the design marks `%% nondeterministic`,
  or are passed in (inject a clock or ID source).
- A decision (a step with labeled arrows) calls `choose("<label>")` (`from semantic_os import choose`)
  with the label of the arrow it takes. The checker fails runs that go down another arrow.
- A `with node("<flow>.x", amount=amount) as step:` block records its keyword arguments as inputs;
  call `step.output(value)` to record what it produced.
- If a step handles a separate request (it runs at a different time from the rest), it belongs in
  its own flow with its own entry point.
- Every `%% rule` line needs exactly one check in `{rules}`. A rule on a step is `@rule("<flow>.<step>", ...)`;
  a rule on the whole flow (`%% rule: ...`) is `@rule("<flow>", ...)` and sees the entry point's run.
  `sos scaffold` writes failing stubs with the exact text:

  ```python
  from semantic_os import NOT_APPLICABLE, rule

  @rule("<flow>.<step>", "<the rule text, exactly as written in the design>")
  def name(ctx):
      # ctx.inputs (the step's arguments), ctx.output (its return value), ctx.failed (it raised;
      # ctx.span.error says why), ctx.root (the whole flow run), ctx.world (what the harness returned)
      if <this run is not a case the rule is about>:
          return NOT_APPLICABLE
      return None if <rule holds> else "<counterexample in plain words>"
  ```

  Rules also run on runs where the step raised. Write each check from the rule's text, not from
  your implementation: it must be able to fail. The checker alters outputs to confirm that it can,
  and fails rules that never apply.
- **Inner layers.** A box with an inner layer (`### Inner layer` below) is built from it: each inner step
  `y` of box `<flow>.<box>` is a function decorated `@node("<flow>.<box>.y")`, called by the box's own
  function in the order of the inner arrows. Every inner layer is checked exactly like the flow: I/O
  inside the box must happen inside one of its inner steps, and its rules need checks too.
- Prefer decorated functions over `with node(...)` blocks for any step that does I/O or varies, so tests
  can replace it: `with override("<flow>.<box>.y", raises=SomeError()):` or `returns=...` (from
  `semantic_os import override`). Use overrides in the harness to reach failure paths (declines,
  timeouts, bad replies) instead of hoping random inputs get there.
- Follow the decisions listed with each design. If you must make a new lower-level choice (a library,
  a table layout, a retry policy), add it to that box's inner layer as
  `%% decision <step>: <topic> = <choice> (filled)`, or `(assumed)` if it changes behavior the user
  would notice. Using a database, network, payment, LLM or messaging library without a decision that
  names it fails the check.
- `{harness}` defines `run(cases, seed)`: build a small test world (fake external services,
  seeded randomness), call each flow's entry point `cases` times with varied generated inputs
  that reach every arrow and every rule's case (including failures, limits and edge cases),
  and return the world. Same seed, same runs. An arrow or step no case reaches fails the check.

## The design

{flows}
When you are done, Semantic OS checks the code against the design. You do not need to run it.
"""
