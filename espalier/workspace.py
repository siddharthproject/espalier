"""An Espalier project: designs you edit, builds an agent makes, versions you can roll back to.

Layout inside the user's project::

    espalier.json          settings (where code, rules and harness live; which agent builds)
    design/<flow>.mmd         the draft design: what you want (edited in the studio or by hand)
    design/<flow>/<box>.mmd   a box's inner layer: how it works, mostly filled in by the agent
                              (see espalier.layers); checked and built like the outer design
    .espalier/             local state (not committed)
        versions/<n>.json     what was built: design text, git commit, receipt summary
        receipts/<flow>/      the latest compile of each flow
        history/<flow>.jsonl  previous drafts, for undo
        build/                the current build: brief, log, state
        plan/                 the current plan: brief, state, the designs before the agent planned

*Draft* is the design file now. *Built* is the design as of the latest version. A build
hands the difference to a coding agent, checks the result, and records a version (a git
commit) only when every flow passes. Rollback reverts the code and design to a version.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shlex
import signal
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from espalier.agents.agent_run import AGENTS, AgentError, AgentRun, run_agent
from espalier.design import (
    Decision, Design, DesignError, DesignRule, diff_designs, diff_mermaid, parse_design, render_mermaid, slug,
)
from espalier.leaks import secret_reason as _secret_reason
from espalier.scenarios import BUILTIN_PHRASES, EXPLORE, box_hash, observed_then_steps, parse_feature, scenario_text
from espalier.layers import describe_origins, layer_files, layer_flow_for

PLAN_MODES = {
    "ask": "asks you about every decision before anything is built",
    "mixed": "fills implementation details itself, asks you about behavior",
    "auto": "fills everything itself and marks its guesses about behavior as assumed",
}

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = "espalier.json"
STATE_DIR = ".espalier"
OLD_CONFIG_FILE = "semantic-os.json"  # projects started before the rename to Espalier
OLD_STATE_DIR = ".semantic-os"
DEFAULTS: dict[str, Any] = {
    "designs": "design",
    "code": "src",
    "rules": "checks/rules.py",
    "harness": "checks/harness.py",
    "steps": "checks/steps.py",  # @given/@when/@then step definitions for scenarios
    "scenarios": "scenarios",  # kept, on-demand scenarios (.feature); compiler ones live in design/<flow>.feature
    "cases": 100,
    "python": "",  # interpreter for checks; empty = the one running Espalier
    "agent": "claude",  # "claude" or "codex" run headless, fenced; "handoff" waits for your own agent
    "agent_model": "",
    "agent_args": {},  # per agent, a base command replacing the default, e.g. {"codex": ["codex", "exec", "--full-auto"]}
    "max_rounds": 3,
    "mutation_gate": None,  # e.g. 1.0: compiling also plants bugs; it fails if fewer than this share are caught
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
    status: str = "idle"  # idle | running (the agent writes code) | waiting_for_agent | compiling | ready | passed | failed | error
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
    compile: dict[str, str] = field(default_factory=dict)  # flow -> "waiting" | "compiling" | "compiles" | "doesn't compile"


class Project:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        config_path = self.root / CONFIG_FILE
        if not config_path.exists() and (self.root / OLD_CONFIG_FILE).exists():
            config_path = self.root / OLD_CONFIG_FILE  # still read the old name; nothing is renamed behind your back
        if not config_path.exists():
            raise WorkspaceError(f"{self.root} is not an Espalier project (no {CONFIG_FILE}); run `esp init` there")
        self.config: dict[str, Any] = {**DEFAULTS, **json.loads(config_path.read_text())}
        self.state = self.root / STATE_DIR
        old_state = self.root / OLD_STATE_DIR
        if old_state.is_dir() and not self.state.exists():
            old_state.rename(self.state)  # Espalier's own state (gitignored): safe to move to the new name
        for sub in ("versions", "receipts", "history", "build", "plan", "verify"):
            (self.state / sub).mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _reload_config(self) -> None:
        """Pick up edits made to espalier.json outside this process (the studio is long-lived)."""
        for name in (CONFIG_FILE, OLD_CONFIG_FILE):
            path = self.root / name
            if path.exists():
                try:
                    loaded = json.loads(path.read_text())
                except (OSError, ValueError):
                    return
                if isinstance(loaded, dict):
                    self.config = {**DEFAULTS, **loaded}
                return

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
        for entry in (f"{STATE_DIR}/", "esp-out/", "__pycache__/"):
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
        by_label = {label.strip().lower(): local for local, label in design.labels.items()}
        for key in ("step", "from_", "to", "after", "before"):
            value = args.get(key)
            if isinstance(value, str) and value not in design.labels and value.strip().lower() in by_label:
                args[key] = by_label[value.strip().lower()]  # "Add tip" works as well as add_tip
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
        command = os.environ.get("ESP_LLM_CMD") or os.environ.get("SOS_LLM_CMD")
        args = shlex.split(command) if command else ["claude", "-p", "--tools", "", "--output-format", "text"]
        if not command and self.config.get("agent_model"):
            args += ["--model", self.config["agent_model"]]
        try:
            done = subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=180, cwd=self.root)
        except FileNotFoundError as exc:
            raise WorkspaceError("no LLM available: install Claude Code (`claude`) or set ESP_LLM_CMD to a command that reads a prompt on stdin") from exc
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError("the model took longer than 3 minutes") from exc
        if done.returncode != 0:
            Project._agent_cache = None  # look again: it may have just signed out
            self._model_status(False, done.stderr + done.stdout)
            raise WorkspaceError(_agent_failure(done.returncode, done.stderr + done.stdout))
        self._model_status(True)
        return done.stdout

    def _model_status(self, ok: bool, why: str = "") -> None:
        try:
            (self.state / "model.json").write_text(json.dumps({"ok": ok, "why": why.strip()[-300:], "at": _now()}))
        except OSError:
            pass

    def model_ok(self) -> bool | None:
        """Whether the agent can run: Claude Code's own sign-in state when that's the agent, else whether the last
        call to a model worked (None when nobody knows yet)."""
        live = self.agent_status().get("ok")
        if live is not None:
            return live
        path = self.state / "model.json"
        return json.loads(path.read_text()).get("ok") if path.exists() else None

    _agent_cache: tuple[float, dict[str, Any]] | None = None

    def agent_status(self) -> dict[str, Any]:
        """Is the configured agent ready to draft and build? (checked at most every 20 seconds)"""
        if os.environ.get("ESP_LLM_CMD") or os.environ.get("SOS_LLM_CMD"):
            return {"ok": None, "agent": self.config.get("agent")}
        agent = str(self.config.get("agent") or "claude")
        if Project._agent_cache and Project._agent_cache[1].get("agent") == agent and time.time() - Project._agent_cache[0] < 20:
            return Project._agent_cache[1]
        status = agent_status(agent)
        Project._agent_cache = (time.time(), status)
        return status

    def scaffold(self) -> list[str]:
        """Add a failing stub to the rules file for every design rule without a definition, and a harness
        skeleton if there is none. Stubs fail until someone writes them, so they can't pass by accident."""
        written: list[str] = []
        rules_file = self.root / self.config["rules"]
        existing = rules_file.read_text() if rules_file.exists() else "from espalier import NOT_APPLICABLE, rule\n"
        have = set()
        lit = r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""  # a Python string literal, escapes included
        for m in re.finditer(rf"@rule\(\s*{lit}\s*,\s*{lit}\s*\)", existing):
            try:
                have.add((ast.literal_eval(m.group(1)), " ".join(ast.literal_eval(m.group(2)).lower().split())))
            except (ValueError, SyntaxError):
                continue
        stubs = []
        for flow in self.designs():
            design = self.draft(flow)
            for r in design.rules:
                if r.writes is not None or r.check is not None:
                    continue  # a `%% writes` or `%% check` line: the compiler checks it itself, nobody writes a definition
                node_id = design.qualify(r.step) if r.step else flow
                if (node_id, " ".join(r.text.lower().split())) in have:
                    continue
                name = slug(f"{r.step or flow}_{r.text}")[:60]
                stubs.append(
                    f'\n\n@rule({json.dumps(node_id)}, {json.dumps(r.text)})\ndef {name}(ctx):\n'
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
        written += self._step_stubs()
        written += self._code_stubs()
        return written

    def _step_stubs(self) -> list[str]:
        """A starter checks/steps.py: one failing stub for each Given/When/Then line in the scenarios that no
        built-in phrase or existing definition covers, so nobody has to learn the step API from another project."""
        from espalier.scenarios import StepDef, _builtin_steps, parse_feature
        folder = self.root / self.config["designs"]
        features = sorted(folder.rglob("*.feature")) if folder.exists() else []
        steps_file = self.root / self.config["steps"]
        existing = steps_file.read_text() if steps_file.exists() else ""
        lit = r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
        defined = []
        for m in re.finditer(rf"@(given|when|then)\(\s*{lit}\s*\)", existing):
            try:
                defined.append(StepDef(m.group(1).capitalize(), ast.literal_eval(m.group(2)), lambda *a, **k: None))
            except (ValueError, SyntaxError):
                continue
        builtin = _builtin_steps()
        wanted: dict[tuple[str, str], None] = {}
        for feature in features:
            try:
                scenarios = parse_feature(feature.read_text(), str(feature))
            except ValueError:
                continue
            for sc in scenarios:
                for st in sc.steps:
                    if any(d.keyword == st.keyword and d.match(st.text) is not None for d in defined + builtin):
                        continue
                    wanted[(st.keyword, st.text)] = None
        if not wanted:
            return []
        header = ("from espalier.scenarios import given, when, then\n\n"
                  "# One function per Given / When / Then line in the scenarios. The pattern is the line's words; {name} in a\n"
                  "# pattern takes one word or a quoted value and passes it in. Set up on ctx in a Given, call the code in a\n"
                  "# When (what it returns becomes ctx.result; if it raises, the error is in ctx.error), and assert in a Then.\n"
                  "# To expect a failure, use a Then line such as \"it fails\", \"it is rejected\" or \"it raises ValueError\".\n")
        blocks, out = [], []
        for n, ((kw, text), _) in enumerate(wanted.items(), 1):
            name = slug(f"{kw}_{text}")[:50] or f"step_{n}"
            blocks.append(f"\n\n@{kw.lower()}({json.dumps(text)})\ndef {name}(ctx):\n    raise NotImplementedError({json.dumps('write this step')})\n")
            out.append(f"step definition stub: {kw} {text}")
        steps_file.parent.mkdir(parents=True, exist_ok=True)
        steps_file.write_text((existing.rstrip("\n") + "\n" if existing else header) + "".join(blocks))
        return out

    def _code_stubs(self) -> list[str]:
        """Write the @node skeleton for every box that has no code yet: the marker, a function, its rules and
        arrows as a docstring, and a body that raises until someone writes it. Deterministic: it comes from
        the design alone, so the agent only fills in bodies and never invents or misplaces a marker."""
        code_root = self.root / self.config["code"]
        present = set()
        for file in code_root.rglob("*.py") if code_root.exists() else []:
            present |= set(re.findall(r"""node\(\s*["']([^"']+)["']""", file.read_text()))
        written: list[str] = []
        has_code = code_root.exists() and any(
            re.search(r"^\s*(def|class) ", f.read_text(), re.M) for f in code_root.rglob("*.py") if "__pycache__" not in f.parts)
        if has_code and not present:
            # existing code with no markers yet (an import): stubs would be dead code next to the real thing.
            # Put them aside, as a list of the markers to place on the functions that already do the work.
            code_root = self.state / "scaffold"
            written.append(f"the code has no @node markers yet, so the stubs went to {code_root.relative_to(self.root)}/ "
                           "instead of into your code: put each marker on the function that already does that step")
        for flow in self.flows():
            designs = [self.draft(flow), *[self.draft(n) for n in self.layers(flow)]]
            blocks = []
            for d in designs:
                prefix = d.flow[len(flow) + 1:].replace(".", "_") + "_" if d.is_layer else ""
                if d.flow not in present and not d.is_layer:
                    order = "\n    ".join(f"{d.labels[a]} -> {d.labels[b]}" + (f" [{d.edge_labels[(a, b)]}]" if (a, b) in d.edge_labels else "")
                                         for a, b in d.edge_order)
                    blocks.append(f'@node("{d.flow}")\ndef {slug(d.flow)}(*args, **kwargs):\n'
                                  f'    """Entry point of {d.flow}. Call the steps in the order of the arrows:\n    {order}\n    """\n'
                                  f'    raise NotImplementedError("{d.flow}")\n')
                for n, label in d.labels.items():
                    node_id = d.qualify(n)
                    if node_id in present:
                        continue
                    rules = d.rules_for(node_id)
                    outs = [(b, d.edge_labels.get((a, b))) for a, b in d.edge_order if a == n]
                    decision = d.shapes.get(n) == "{" or any(lbl for _, lbl in outs)
                    doc = [label + ("" if label.endswith(("?", ".")) else ".")]
                    doc += [f"Rule: {r}" for r in rules]
                    if decision:
                        doc.append("A decision: call choose(...) with the arrow it takes: "
                                   + ", ".join(f'"{lbl}" -> {d.labels[b]}' for b, lbl in outs if lbl))
                    body = "\n    ".join(doc).replace("\\", "\\\\").replace('"""', '\\"\\"\\"')  # safe inside a docstring
                    blocks.append(f'@node("{node_id}")\ndef {prefix}{n}(*args, **kwargs):\n    """{body}\n    """\n'
                                  f'    raise NotImplementedError({json.dumps(label)})\n')
                    written.append(f"code stub: {node_id}")
            if not blocks:
                continue
            target = code_root / f"{slug(flow)}.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                text = target.read_text().rstrip("\n") + "\n\n\n# --- boxes added by esp scaffold (fill in each body) ---\n\n"
            else:
                text = (f'"""{flow}: generated from {self.design_path(flow).relative_to(self.root)} by esp scaffold.\n'
                        f'Fill in each body. Keep the @node markers and the choose(...) calls."""\n'
                        f"from espalier import choose, node\n\n\n")
                (code_root / "__init__.py").touch()
            target.write_text(text + "\n\n".join(blocks))
        return written

    # --- checking -------------------------------------------------------------------

    def inputs_key(self, flow: str, cases: int | None = None, compiler: bool = True) -> str:
        """A hash of everything a compile of this flow depends on: its designs, the code, the checks, the compiler
        tests, the case count, the Python version and the compiler itself. Same key, same receipt."""
        import hashlib
        import platform
        h = hashlib.sha256()
        files = self._input_files(flow)
        if compiler:
            files += sorted((PACKAGE_ROOT / "espalier").glob("*.py"))
        for f in files:
            if f.is_file() and "__pycache__" not in f.parts:
                h.update(str(f).encode() + b"\0" + f.read_bytes() + b"\0")
        h.update(f"{cases or self.config['cases']}|{platform.python_version()}".encode())
        return h.hexdigest()[:20]

    def check(self, flow: str, cases: int | None = None, mutate: bool | None = None, fresh: bool = False) -> dict[str, Any]:
        """Compile one flow (see ``_check_flow``); a compile that passes marks this design as the one the code is built from."""
        summary = self._check_flow(flow, cases, mutate, fresh)
        if summary.get("passed") and "error" not in summary:
            self._mark_built(flow)
        return summary

    # --- the watermark: what the code was built against, and whether anything has drifted since ---

    def _built_dir(self) -> Path:
        return self.state / "build" / "built"

    def _mark_built(self, flow: str) -> None:
        """Remember the design (flow, inner layers, scenarios) a compile just verified the code against."""
        folder = self._built_dir()
        folder.mkdir(parents=True, exist_ok=True)
        for name in [flow, *self.layers(flow)]:
            if self.design_path(name).exists():
                (folder / f"{name}.mmd").write_text(self.design_path(name).read_text())
        feature = self.design_path(flow).with_suffix(".feature")
        if feature.exists():
            (folder / f"{flow}.feature").write_text(feature.read_text())

    def baseline_text(self, name: str) -> str | None:
        """The design the code was last built and compiled against; else the last saved version's."""
        snapshot = self._built_dir() / f"{name}.mmd"
        return snapshot.read_text() if snapshot.exists() else self.built_text(name)

    def _baseline(self, name: str) -> Design | None:
        text = self.baseline_text(name)
        return parse_design(text) if text else None

    def changes_since_built(self, name: str) -> list[str]:
        base = self._baseline(name)
        if not self.design_path(name).exists():
            return [f"Remove the inner layer '{name}'"] if base else []
        return diff_designs(base, self.draft(name)).summary(base, self.draft(name))

    def sync(self) -> dict[str, Any]:
        """Where the project stands: has the design moved since the code was built (needs a build), have the code,
        checks or compiler moved since the last compile (needs a compile), or is everything in step."""
        import hashlib
        self._reload_config()
        flows = self.flows()
        fresh = bool(flows) and all(self._source_current(f) for f in flows)  # the compile saw today's design, code and checks
        passed = fresh and all((self.last_check(f) or {}).get("passed") for f in flows)
        markers = self.code_markers()
        for f in flows:  # a project whose code already has a marker for every step was built from this design
            if not (self._built_dir() / f"{f}.mmd").exists():
                draft = self._safe(lambda f=f: self.draft(f), None)
                if draft is not None and draft.node_ids and set(draft.node_ids) <= markers:
                    self._mark_built(f)
        changes = sum(len(self._safe(lambda n=n: self.changes_since_built(n), [])) for n in self.designs())
        has_code = bool(markers)
        key = hashlib.sha256("|".join(self.inputs_key(f) for f in flows).encode()).hexdigest()[:16]
        errors = [(self.state / "receipts" / f / "error.txt") for f in flows]
        why = next((e.read_text().strip().splitlines()[-1] for e in errors if e.exists() and e.read_text().strip()), "")
        return {"design_changes": changes, "design_drift": changes > 0 or not has_code, "has_code": has_code, "compile_error": why,
                "compile_fresh": fresh, "compile_passed": passed, "compile_drift": has_code and not fresh,
                "auto_compile": bool(self.config.get("auto_compile")), "key": key}

    def _unsaved(self) -> bool:
        """Is there anything a version would record? (Notes, the README and settings alone don't count.)"""
        files = self._safe(self._changed_files, [])
        other = set(self._review(files, []).get("other_files", [])) if files else set()
        return any(f not in other and f not in (CONFIG_FILE, ".gitignore", *AGENT_FILES) for f in files)

    def _check_flow(self, flow: str, cases: int | None = None, mutate: bool | None = None, fresh: bool = False) -> dict[str, Any]:
        """Compile one flow: run the code against its design. Returns the receipt summary (also saved to disk).

        With a mutation gate (``"mutation_gate": 1.0`` in espalier.json, or ``mutate=True``), a compile that passes
        then plants small bugs in every box and fails unless the compile catches at least that share of them.
        """
        self._reload_config()
        out = self.state / "receipts" / flow
        key = self.inputs_key(flow, cases)
        src_key = self.inputs_key(flow, cases, compiler=False)  # taken before the run: an edit made during it must show as drift
        cache = out / "cache.json"
        cached = _read_json(cache) if cache.exists() and not fresh else {}
        if cached.get("key") == key and "summary" in cached and (out / "receipt.json").exists():
            summary = {**cached["summary"], "cached": True}  # nothing it depends on changed: reuse the compile
        else:
            summary = self._check(flow, cases)
            out.mkdir(parents=True, exist_ok=True)
            if "error" not in summary:
                _write_atomic(cache, json.dumps({"key": key, "src_key": src_key, "summary": summary}, default=str))
                (out / "error.txt").unlink(missing_ok=True)
            else:  # the compiler couldn't run (import error, missing module): remember why, so the studio can say so
                (out / "error.txt").write_text(str(summary.get("error", ""))[-600:])
        gate = self.config.get("mutation_gate")
        if mutate is True and gate is None:
            gate = 1.0
        if mutate is False or gate is None or not summary.get("passed"):
            return summary
        gated = out / "mutation.json"
        previous = json.loads(gated.read_text()) if gated.exists() and not fresh else {}
        if previous.get("key") == key and previous.get("complete"):
            data = previous  # the same code, checks and design were already graded
        else:
            data = self.mutate(flow, per_box=10_000, limit=10_000)  # a gate covers every site in every box
            data["key"], data["complete"] = key, True
            gated.write_text(json.dumps(data, indent=2))
        if not data["total"]:
            return summary
        from espalier.mutate import hint
        accepted = self._mutation_baseline(flow)
        known = [m for m in data["mutants"] if m["outcome"] == "survived" and _mutant_key(m) in accepted]
        for m in known:
            m["outcome"] = "accepted"
        share = (data["killed"] + len(known)) / data["total"]
        summary["mutation"] = {"caught": data["killed"], "total": data["total"], "gate": gate}
        line = (f"mutation gate: {data['killed']} of {data['total']} planted bugs caught"
                + (f", {len(known)} accepted as known gaps" if known else "") + f" (needs {round(100 * gate)}%)")
        summary.setdefault("warnings", []).extend(
            f"{data['labels'].get(m['box'], m['box'])}: known gap, accepted: {m['change']} ({accepted[_mutant_key(m)]})"
            for m in known)
        if share + 1e-9 < gate:
            summary["passed"] = False
            summary["summary"] = f"DOESN'T COMPILE · {line}"
            blind = bool(self.config.get("isolate_checks"))  # the verifier must not learn the code from the hint
            from espalier.codes import tag
            summary["problems"] = summary.get("problems", []) + [tag(
                f"{data['labels'].get(m['box'], m['box'])}: a planted bug got through"
                + ("" if blind else f": {m['change']} ({m['file']}:{m['line']})") + f". {hint(m['kind'])}")
                for m in data["mutants"] if m["outcome"] == "survived"]
        else:
            at_box = data.get("killed_at_box", 0)
            summary["summary"] = (f"{summary.get('summary', 'COMPILES')} · {line}, "
                                  f"{at_box} by a rule on the box itself")
        out = self.state / "receipts" / flow
        (out / "receipt.json").write_text(json.dumps(summary, indent=2, default=str))
        with (out / "receipt.md").open("a") as fh:
            fh.write(f"\n\n**{line}**" + ("" if summary["passed"] else " — see mutation.md for what got through") + "\n")
        return summary

    def _mutation_baseline(self, flow: str) -> dict[str, str]:
        path = self.state / "receipts" / flow / "mutation-accepted.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def accept_mutants(self, flow: str, reason: str) -> int:
        """Accept today's surviving planted bugs as known gaps (an imported flow, or bugs that change nothing
        observable), with a reason. The gate then fails only on new ones. Returns how many were accepted."""
        if not reason.strip():
            raise WorkspaceError("say why these planted bugs are acceptable (--reason)")
        data = json.loads((self.state / "receipts" / flow / "mutation.json").read_text()) \
            if (self.state / "receipts" / flow / "mutation.json").exists() else self.mutate(flow, per_box=10_000, limit=10_000)
        accepted = self._mutation_baseline(flow)
        for m in data["mutants"]:
            if m["outcome"] == "survived":
                accepted[_mutant_key(m)] = f"{reason.strip()} · {_now()[:10]}"
        (self.state / "receipts" / flow / "mutation-accepted.json").write_text(json.dumps(accepted, indent=2, sort_keys=True))
        return len(accepted)

    def _check(self, flow: str, cases: int | None = None) -> dict[str, Any]:
        out = self.state / "receipts" / flow
        python = self.config.get("python") or sys.executable
        args = [
            python, "-m", "espalier", "compile",
            "--design", str(self.design_path(flow)), "--code", str(self.root / self.config["code"]),
            "--cases", str(cases or self.config["cases"]), "--out", str(out),
        ]
        for key in ("rules", "harness", "steps"):
            if (self.root / self.config[key]).exists():
                args += [f"--{key}", str(self.root / self.config[key])]
        compiler_tests = self.design_path(flow).with_suffix(".feature")
        if compiler_tests.exists():
            args += ["--scenarios", str(compiler_tests)]
        started = time.time()
        for stale in ("receipt.json", "receipt.md", "receipt.html", "trace.jsonl"):
            (out / stale).unlink(missing_ok=True)  # a crashed run must not leave the last receipt looking current
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PACKAGE_ROOT), str(self.root), os.environ.get("PYTHONPATH", "")])}
        limit = int(self.config.get("compile_timeout") or 900)
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=self.root, env=env,
                                stdin=subprocess.DEVNULL, start_new_session=True)  # its own process group, so we can stop all of it
        try:
            stdout, stderr = proc.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # the compiler and the replay it started
            except OSError:
                pass
            proc.communicate()
            return {"flow": flow, "passed": False, "nodes": [], "problems": [], "error": (
                f"the compile ran longer than {limit} seconds and was stopped. A harness that loops, sleeps or waits for "
                "input never finishes; make it return, or raise `compile_timeout` in espalier.json.")}
        done = subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
        summary_path = out / "receipt.json"
        if not summary_path.exists() or summary_path.stat().st_mtime < started or done.returncode not in (0, 1):
            error = (done.stderr or done.stdout).strip().splitlines()
            return {"flow": flow, "passed": False, "error": "\n".join(error[-15:]) or "the compiler did not run", "nodes": [], "problems": []}
        return json.loads(summary_path.read_text())

    def mutate(self, flow: str, per_box: int = 6, limit: int = 60) -> dict[str, Any]:
        """Plant small bugs in each box's code and report the ones the compile did not notice
        (see espalier/mutate.py). The project must compile as it is first."""
        from espalier.mutate import render_markdown, run_mutation
        extra: list[str] = []
        for key in ("rules", "harness", "steps"):
            if (self.root / self.config[key]).exists():
                extra += [f"--{key}", str(self.root / self.config[key])]
        compiler_tests = self.design_path(flow).with_suffix(".feature")
        if compiler_tests.exists():
            extra += ["--scenarios", str(compiler_tests)]
        designs = {n: self.draft(n) for n in [flow, *self.layers(flow)]}
        boxes = {d.qualify(n) for d in designs.values() for n in d.labels}
        labels = {d.qualify(n): label for d in designs.values() for n, label in d.labels.items()}
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PACKAGE_ROOT), str(self.root), os.environ.get("PYTHONPATH", "")])}
        report = run_mutation(flow=flow, project_root=self.root, design=self.design_path(flow),
                              code=self.root / self.config["code"], extra=extra,
                              python=self.config.get("python") or sys.executable, env=env,
                              cases=int(self.config["cases"]), boxes=boxes, per_box=per_box, limit=limit)
        out = self.state / "receipts" / flow
        out.mkdir(parents=True, exist_ok=True)
        data = report.to_json() | {"labels": labels}
        (out / "mutation.json").write_text(json.dumps(data, indent=2))
        (out / "mutation.md").write_text(render_markdown(report, labels))
        return data

    def last_check(self, flow: str) -> dict[str, Any] | None:
        path = self.state / "receipts" / flow / "receipt.json"
        return _read_json(path) or None

    # --- building -------------------------------------------------------------------

    def build_state(self) -> BuildState:
        path = self.state / "build" / "state.json"
        try:
            return BuildState(**json.loads(path.read_text())) if path.exists() else BuildState()
        except (ValueError, TypeError, OSError):
            return BuildState()  # a half-written file is a fresh start, not a crash

    def _set_build(self, **changes: Any) -> BuildState:
        state = self.build_state()
        for key, value in changes.items():
            setattr(state, key, value)
        _write_atomic(self.state / "build" / "state.json", json.dumps(asdict(state), indent=2))
        return state

    def files(self) -> list[str]:
        """The project's files as the studio's explorer lists them: what git tracks or would track,
        plus receipts and briefs from Espalier's state."""
        listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=self.root,
                                capture_output=True, text=True).stdout.splitlines()
        out = {f for f in listed if (self.root / f).is_file()}
        for extra in [*self.state.glob("receipts/**/*.html"), *self.state.glob("receipts/**/*.md"),
                      self.state / "build" / "brief.md", self.state / "plan" / "brief.md", self.state / "build" / "log.txt"]:
            if extra.is_file():
                out.add(extra.relative_to(self.root).as_posix())
        return sorted(out)

    def build_log(self, tail: int = 200) -> str:
        path = self.state / "build" / "log.txt"
        return "\n".join(path.read_text().splitlines()[-tail:]) if path.exists() else ""

    def _log(self, text: str) -> None:
        with (self.state / "build" / "log.txt").open("a") as fh:
            fh.write(text.rstrip("\n") + "\n")

    def conversation(self, stage: str = "design", resume: bool = False, agent: str | None = None) -> dict[str, Any]:
        """A live conversation with the project's agent, for designing or for building.

        Designing: the agent is fully itself (web, shell, files, its own tools and memory of the conversation),
        knows the project and Espalier's design format, and keeps the design file current as you agree on things.
        The one fence is that the project's code and checks wait until you build. Building: the same agent, working
        to the build brief, compiling until it compiles. Returns the command to run in a terminal in the project."""
        from espalier.agents.agent_run import write_contract
        if stage not in ("design", "build"):
            raise WorkspaceError("a conversation is for designing or building")
        agent = agent or str(self.config.get("agent") or "claude")
        designs = self.config["designs"].rstrip("/")
        write_contract(str(self.root), designs)
        chat = self.state / "chat"
        chat.mkdir(parents=True, exist_ok=True)
        if stage == "build":
            if not any(self.draft(f).labels for f in self.flows()):
                raise WorkspaceError("there's nothing to build yet: the design has no steps")
            if self.build_state().status not in ("running", "waiting_for_agent"):
                self.start_build("handoff")  # scaffold, brief, and the build state the agent's hooks read
            else:
                self.write_brief(None)
        flows = self.flows()
        prompt = (_DESIGN_TALK if stage == "design" else _BUILD_TALK).format(
            root=self.root, flows=", ".join(f"{designs}/{f}.mmd" for f in flows) or f"{designs}/main.mmd",
            code=self.config["code"], brief=(self.state / "build" / "brief.md").relative_to(self.root),
            notes=str(self.config.get("notes") or "notes"),
            words=(self.brief_path().read_text().strip() if self.brief_path().exists() else "(not written down yet)"))
        (chat / f"{stage}-prompt.md").write_text(prompt)
        python = self.config.get("python") or sys.executable
        rel = lambda p: shlex.quote(str(p.relative_to(self.root)))  # noqa: E731
        if agent == "claude":
            esp = f"{shlex.quote(python)} -m espalier"
            hooks: dict[str, Any] = {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit|NotebookEdit",
                                                     "hooks": [{"type": "command", "command":
                                                                f"{esp} guard --stage auto --root {shlex.quote(str(self.root))} --designs {designs}"}]}]}
            hooks["Stop"] = [{"hooks": [{"type": "command",  # build: it must compile; design: it must parse
                                          "command": f"{esp} stop-compile --stage auto --root {shlex.quote(str(self.root))}"}]}]
            (chat / f"{stage}-settings.json").write_text(json.dumps({"hooks": hooks}, indent=2))
            (chat / "mcp.json").write_text(json.dumps({"mcpServers": {"espalier": {
                "command": python, "args": ["-m", "espalier", "mcp", "--root", str(self.root)]}}}, indent=2))
            base = (f"ESP_DEFAULT_STAGE=design claude --settings {rel(chat / f'{stage}-settings.json')} --mcp-config {rel(chat / 'mcp.json')} "
                    f"--append-system-prompt \"$(cat {rel(chat / f'{stage}-prompt.md')})\"")
            opener = "Let's design this together. Start by telling me what you know so far and asking what you need." \
                if stage == "design" else f"Build the design now: follow {self.state.name}/build/brief.md, and compile until it compiles."
            fresh = f"{base} {shlex.quote(opener)}"
            command = f"{base} --continue || {fresh}" if resume else fresh  # nothing to continue: start fresh
        elif agent == "codex":
            fresh = f"codex --sandbox workspace-write \"$(cat {rel(chat / f'{stage}-prompt.md')})\""
            command = f"codex resume --last || {fresh}" if resume else fresh
        else:
            command = ""
        return {"stage": stage, "agent": agent, "command": command, "prompt": prompt,
                "prompt_file": str((chat / f"{stage}-prompt.md").relative_to(self.root))}

    def save_feature(self, flow: str, text: str) -> str:
        """Save a flow's scenarios (design/<flow>.feature, Gherkin). They must parse, or nothing is written."""
        from espalier.scenarios import parse_feature
        path = self.design_path(flow).with_suffix(".feature")
        if text.strip():
            try:
                found = parse_feature(text, str(path))
            except Exception as exc:  # noqa: BLE001
                raise WorkspaceError(f"that isn't valid Gherkin: {exc}") from None
            if not found:
                raise WorkspaceError("no scenarios found: start with `Feature: <name>`, then `Scenario: <what>` and "
                                     "Given / When / Then lines")
            path.write_text(text.rstrip() + "\n")
        elif path.exists():
            path.unlink()
        return str(path.relative_to(self.root))

    def design_format_problems(self) -> list[str]:
        """Every design file must be in the standard formats: Mermaid flowcharts with Espalier's comment lines,
        and Gherkin scenarios. Returned as problems a design turn has to fix before it ends."""
        from espalier.scenarios import parse_feature
        problems: list[str] = []
        for flow in self.flows():
            for name in [flow, *self._safe(lambda: self.layers(flow), [])]:
                try:
                    named = self.draft(name).flow
                except (DesignError, WorkspaceError) as exc:
                    problems.append(f"{self.design_path(name).relative_to(self.root)} isn't a valid design: {exc}")
                    continue
                if named != name:
                    path = self.design_path(name).relative_to(self.root)
                    problems.append(f"{path} says `%% flow: {named}` but the file is for the flow `{name}`. Keep the flow "
                                    f"name equal to the file name (to rename a flow, rename the file and the line together).")
        folder = self.root / self.config["designs"]
        for feature in sorted(folder.rglob("*.feature")) if folder.exists() else []:
            try:
                if not parse_feature(feature.read_text(), str(feature)):
                    problems.append(f"{feature.relative_to(self.root)} has no scenarios (Feature: …, then Scenario: … with Given/When/Then)")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{feature.relative_to(self.root)} isn't valid Gherkin: {exc}")
        return problems

    def set_config(self, **changes: Any) -> dict[str, Any]:
        """Change settings in espalier.json, keeping everything else in it as it is."""
        path = self.root / CONFIG_FILE
        current = json.loads(path.read_text()) if path.exists() else {}
        current.update(changes)
        _write_atomic(path, json.dumps(current, indent=2) + "\n")
        self.config.update(changes)
        return current

    # --- the lifecycle: where the project stands, and the one next step -------------

    def brief_path(self) -> Path:
        return self.root / str(self.config.get("notes") or "notes") / "brief.md"

    def lifecycle(self) -> dict[str, Any]:
        """Research → Design → Build → Compile → Version, each done / now / later, and the single next step.

        Everything here is read from the project as it is; nothing is stored. The studio's stage bar and
        `esp next` both show this, so a person always knows where they are and what to do."""
        from espalier.checks import check_coverage
        notes = self.root / str(self.config.get("notes") or "notes")
        has_notes = notes.is_dir() and any(notes.rglob("*.md"))
        flows = self.flows()
        drafts = {}
        for f in flows:
            try:
                drafts[f] = self.draft(f)
            except (DesignError, WorkspaceError):
                pass
        steps = sum(len(d.labels) for d in drafts.values())
        questions = len(self._safe(self.questions, []))
        code_root = self.root / self.config["code"]
        missing = []
        for f, d in drafts.items():
            if d.labels and code_root.exists():
                missing += check_coverage(d, code_root, ()).missing
            elif d.labels:
                missing += d.node_ids
        checks = {f: self.last_check(f) for f in flows}
        compiled = bool(flows) and steps > 0 and all((c or {}).get("passed") for c in checks.values())
        stale = [f for f in flows if checks.get(f) and (self.state / "receipts" / f / "cache.json").exists()
                 and json.loads((self.state / "receipts" / f / "cache.json").read_text()).get("key") != self.inputs_key(f)]
        versions = self.versions()
        pending = self._safe(self.pending, {})
        changed = [f for f in self._safe(self._changed_files, []) if not f.startswith((STATE_DIR, "notes/"))] if versions else []
        build = self.build_state().status
        first = flows[0] if flows else "main"

        def stage(key, title, state, summary):
            return {"key": key, "title": title, "state": state, "summary": summary}

        stages = [
            stage("design", "Design", "done" if steps and not questions else "now" if not steps or questions else "later",
                  f"{steps} step(s) in {len(drafts)} flow(s)" + (f", {questions} question(s) for you" if questions else "")
                  if steps else "describe what it should do, or draw it"),
            stage("build", "Build", "done" if steps and not missing else "later",
                  "every step has code" if steps and not missing else f"{len(missing)} step(s) have no code yet" if steps else "after the design"),
            stage("compile", "Compile", "done" if compiled and not stale else "later",
                  "compiles" if compiled and not stale else "out of date: something changed" if stale else
                  "doesn't compile yet" if any(checks.values()) else "not compiled yet"),
            stage("version", "Version", "done" if steps and versions and not pending and not changed else "later",
                  f"v{versions[-1].number} recorded" + (f"; {sum(len(c) for c in pending.values()) + len(changed)} change(s) since"
                                                         if pending or changed else "")
                  if versions else "no version yet"),
        ]

        def nxt(key, label, why, action, cli):
            return {"stage": key, "label": label, "why": why, "action": action, "cli": cli}

        no_model = self.model_ok() is False
        agent = self.agent_status()
        if build in ("running", "compiling", "checking"):
            step = nxt("build", "Wait for the build", "an agent is building; it compiles before it stops", "watch", "esp status")
        elif agent.get("ok") is False and (not steps or missing):
            step = nxt("design" if not steps else "build", "Connect an agent",
                       f"{agent.get('why', 'no agent is connected')}: connect Claude Code, Codex or an API key so Espalier "
                       "can draft and build (or skip it and do it yourself)", "connect",
                       agent.get("login") or "esp connect")
        elif build in ("running", "compiling", "checking"):
            step = nxt("build", "Wait for the build", "an agent is building; it compiles before it stops", "watch", "esp status")
        elif not steps and no_model:
            step = nxt("design", "Add the first step",
                       "no model is signed in (run `claude` once to sign in), so add the steps yourself", "draw",
                       'esp add-step "the first thing it does"')
        elif not steps:
            talked = (self.state / "chat" / "design-prompt.md").exists()
            step = nxt("design", "Continue designing" if talked else "Design it with your agent",
                       "research and talk it through with your agent; it keeps the design current as you agree on things",
                       "talk", "esp design --resume" if talked else "esp design")
        elif questions:
            step = nxt("design", "Answer the design's questions", f"{questions} decision(s) are waiting for you", "questions", "esp questions")
        elif steps and not missing and (stubs := self._unwritten_stubs()):
            step = nxt("build", "Fill in the code", f"{len(stubs)} stub(s) still say “not written yet”, starting in {stubs[0]}: "
                       "write what each step must do, then compile", "files", f"edit {stubs[0]}, then: esp compile")
        elif missing and (no_model or build == "waiting_for_agent"):
            step = nxt("build", "Write the code",
                       "`esp scaffold` writes one function per step; fill them in, then compile "
                       "(or give .espalier/build/brief.md to your coding agent)", "scaffold", "esp scaffold")
        elif missing:
            step = nxt("build", "Build it", f"{len(missing)} step(s) have no code yet: an agent writes them against the "
                       "design (or write them yourself from `esp scaffold`)", "build", "esp build   (or: esp scaffold, and write it yourself)")
        elif not compiled or stale:
            step = nxt("compile", "Compile", "make sure the code does what the design says", "compile", "esp compile")
        elif pending or not versions or changed:
            step = nxt("version", "Record a version", "it compiles: record this state so you can come back to it", "approve",
                       "esp approve")
        else:
            step = nxt("done", "Change the design", "everything is built, compiled and recorded. To change what it does, "
                       "change the design with your agent, then build again", "talk", "esp design --resume")
        for s in stages:
            if s["key"] == step["stage"]:
                s["state"] = "now"
        return {"stages": stages, "next": step}

    def pending(self) -> dict[str, list[str]]:
        """Designs (flows and inner layers) whose draft differs from what was built, with their changes."""
        latest = self.latest_version()
        gone = [f for f in (latest.designs if latest else {}) if f not in self.designs() and "." in f]
        if gone:
            return {**{f: self.changes(f) for f in gone}, **{flow: c for flow in self.designs() if (c := self.changes(flow))}}
        return {flow: changes for flow in self.designs() if (changes := self.changes(flow))}

    # --- design changes during a build: the agent hits a wall, asks (or, if allowed, just does it) ---

    # --- studio-only information (box positions): a hidden file, never committed, never part of the design ---

    def _studio_file(self) -> Path:
        return self.state / "studio.json"

    def studio_data(self) -> dict[str, Any]:
        try:
            return json.loads(self._studio_file().read_text())
        except (OSError, ValueError):
            return {}

    def set_layout(self, flow: str, layout: dict[str, Any]) -> dict[str, Any]:
        """Where the person put each box of ``flow`` in the studio ({step: [dx, dy]}). Only the studio reads this."""
        clean = {str(k): [float(v[0]), float(v[1])] for k, v in layout.items() if isinstance(v, (list, tuple)) and len(v) == 2}
        data = self.studio_data()
        data.setdefault("layout", {})[flow] = clean
        self._studio_file().parent.mkdir(parents=True, exist_ok=True)
        self._studio_file().write_text(json.dumps(data, indent=2))
        return data

    def design_change_mode(self) -> str:
        try:  # read fresh: a long-lived tool server must see the mode the user just changed in the studio
            current = json.loads((self.root / CONFIG_FILE).read_text()).get("design_changes")
        except (OSError, ValueError, AttributeError):
            current = self.config.get("design_changes")
        return "auto" if current == "auto" else "ask"

    def _request_file(self) -> Path:
        return self.state / "build" / "design-request.json"

    def _grant_file(self) -> Path:
        return self.state / "build" / "design-grant.json"

    def design_request(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self._request_file().read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("status") in ("pending", "allowed", "declined") else None

    def request_design_change(self, flow: str, reason: str, change: str) -> dict[str, Any]:
        """The builder says the design can't be built as written. With 'auto' it may edit the design now; with
        'ask' it waits for the user (the studio shows the request)."""
        if self.design_change_mode() == "auto":
            self._record_design_change(flow, reason, change, "auto-accepted")
            return {"status": "auto", "text": "Design changes are auto-accepted in this project: edit the design, "
                    "and say in your final message what you changed and why. The user sees it as a change."}
        request = {"flow": flow, "reason": reason, "change": change, "status": "pending", "at": datetime.now(UTC).isoformat()}
        self._request_file().parent.mkdir(parents=True, exist_ok=True)
        self._request_file().write_text(json.dumps(request, indent=2))
        return {"status": "pending", "text": "Asked the user. Stop building the affected part and tell them what you need; "
                "once they allow it you can edit the design (this call will say so), and you carry on."}

    def answer_design_request(self, allow: bool) -> dict[str, Any]:
        request = self.design_request()
        if not request:
            raise WorkspaceError("there is no design change waiting for an answer")
        request["status"] = "allowed" if allow else "declined"
        self._request_file().write_text(json.dumps(request, indent=2))
        if not allow:
            self._grant_file().unlink(missing_ok=True)  # declining after allowing takes the permission back
        if allow:
            self._grant_file().write_text(json.dumps({"flow": request.get("flow"), "at": datetime.now(UTC).isoformat()}))
            self._record_design_change(request["flow"], request["reason"], request["change"], "allowed by the user")
        return request

    def _record_design_change(self, flow: str, reason: str, change: str, how: str) -> None:
        log = self.state / "build" / "design-changes.md"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as fh:
            one = lambda t: " ".join(str(t).split())[:500]  # noqa: E731 - one line each; a newline must not forge a log entry
            fh.write(f"- {datetime.now(UTC).strftime('%Y-%m-%d %H:%M')} · {one(flow)} · {how}: {one(change)}. Why: {one(reason)}\n")

    def start_build(self, mode: str | None = None, wait: bool = False) -> BuildState:
        """Hand the draft to a coding agent. ``mode`` is 'claude', 'codex' or 'handoff'."""
        mode = mode or self.config["agent"]
        if mode not in AGENTS:
            raise WorkspaceError(f"unknown agent {mode!r}; use one of {', '.join(AGENTS)}")
        if self.build_state().status in ("running", "compiling", "checking"):
            raise WorkspaceError("a build is already running")
        if self.plan_state().get("status") in ("running", "waiting_for_agent"):
            raise WorkspaceError("a plan is in progress; compile it (`esp plan --compile`) before building")
        if not any(self.draft(f).labels for f in self.flows()):
            raise WorkspaceError("there's nothing to build yet: the design has no steps. Describe what it should do "
                                 "(or add the first step), then build")
        questions = self.questions()
        if questions:
            listed = "; ".join(f"{q['where']}: {q['topic']}?" for q in questions[:5])
            raise WorkspaceError(f"{len(questions)} open question(s) in the design: {listed}. Answer them "
                                 "(`esp questions`, or in the studio) or let the agent decide, then build.")
        self._refuse_git_in_progress()
        self._grant_file().unlink(missing_ok=True)  # a new build starts without permission to change the design
        self._request_file().unlink(missing_ok=True)  # (only once the build is really starting: a refused one keeps them)
        preexisting = self._dirty_code()  # allowed (scaffold, rename-id, your own edits); shown at approval
        summary = [f"{flow}: {c}" for flow, changes in self.pending().items() for c in changes]
        (self.state / "build" / "log.txt").write_text("")
        for leftover in ("problems.md", "attempts.md"):
            (self.state / "build" / leftover).unlink(missing_ok=True)
        self.scaffold()  # Espalier writes the skeleton from the design: markers, decisions, rules; the agent fills bodies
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
                message=f"Ask your coding agent to follow {brief.relative_to(self.root)}, then press Compile.",
            )
        if wait:
            self._run_agent_loop()
        else:
            threading.Thread(target=self._run_agent_loop, daemon=True).start()
        return self.build_state()

    def finish_build(self) -> BuildState:
        """Compile every flow with the agent's work. If it compiles, the build waits for approval."""
        state = self.build_state()
        if state.status not in ("waiting_for_agent", "failed", "running", "ready"):
            raise WorkspaceError("no build is in progress. Start one first (`esp build`, or Build in the studio).")
        flows = self.flows()
        progress = {flow: "waiting" for flow in flows}
        self._set_build(status="compiling", round=max(state.round, 1), compile=dict(progress),
                        message=f"Compiling {len(flows)} flow{'s' if len(flows) != 1 else ''} against the design…")
        self._log(f"[{_now()}] compiling: the code against the design ({', '.join(flows)})")
        results = {}
        for flow in flows:  # one flow at a time, so the studio can show where the compiler is
            progress[flow] = "compiling"
            self._set_build(compile=dict(progress))
            results[flow] = self.check(flow)
            progress[flow] = "compiles" if results[flow].get("passed") else "doesn't compile"
            self._set_build(compile=dict(progress))
            self._log(f"[{_now()}]   {flow}: {results[flow].get('summary') or results[flow].get('error', 'did not run')}")
        if all(r.get("passed") for r in results.values()):
            (self.state / "build" / "problems.md").unlink(missing_ok=True)
            files = self._changed_files()
            secrets_ = {f: why for f in files if (why := _secret_reason(self.root / f, f))}
            if secrets_:
                listed = "; ".join(f"{f} ({why})" for f, why in secrets_.items())
                self._log(f"[{_now()}] it compiles, but refusing to commit files that look like secrets: {listed}")
                return self._set_build(status="failed", files=files, message=(
                    f"It compiles, but these files look like they contain secrets and would be committed: {listed}. "
                    "Remove the secret or add the file to .gitignore, then compile again."))
            review = self._review(files, state.preexisting)
            self._log(f"[{_now()}] it compiles; {len(files)} files changed; waiting for approval")
            return self._set_build(status="ready", files=files, review=review, message=(
                "It compiles. Review the receipt, the changed rule definitions and files, then approve to record a version."))
        problems = self._problems(results)
        (self.state / "build" / "problems.md").write_text(problems)
        with (self.state / "build" / "attempts.md").open("a") as fh:
            fh.write(f"## Attempt {state.attempts + 1} failed ({_now()})\n\n{problems}\n\n")
        self.write_brief(problems=problems)
        self._log(f"[{_now()}] it doesn't compile:\n{problems}")
        return self._set_build(status="failed", attempts=state.attempts + 1,
                               message="It doesn't compile. The brief now lists the problems; fix them and compile again, or edit the design.")

    def _review(self, files: list[str], preexisting: list[str]) -> dict[str, Any]:
        """What an approver should look at besides the receipt."""
        code = self.config["code"].rstrip("/") + "/"
        designs = self.config["designs"].rstrip("/") + "/"
        checks = [self.config["rules"], self.config["harness"], self.config["steps"]]
        scenarios = self.config["scenarios"].rstrip("/") + "/"
        helpers = tuple(sorted({Path(c).parent.as_posix() + "/" for c in checks if Path(c).parent.as_posix() not in (".", "")}))  # fakes and fixtures beside the checks
        brief = self.brief_path().relative_to(self.root).as_posix()  # Espalier's own generated brief
        known = lambda f: (f.startswith((code, designs, scenarios, *helpers)) or f in checks or f in (CONFIG_FILE, ".gitignore", brief, *AGENT_FILES))  # noqa: E731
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
            # no agent build is waiting, but code you wrote or imported may compile: that can be recorded too
            fresh = [f for f in self.flows() if (self.last_check(f) or {}).get("passed") and self._source_current(f)]
            if not self.flows() or len(fresh) != len(self.flows()):
                raise WorkspaceError("nothing compiled to record yet: compile first (and fix what it reports)")
            files = self._changed_files()
            if not files:
                raise WorkspaceError("nothing changed since the last version")
            leaks = {f: why for f in files if (why := _secret_reason(self.root / f, f))}
            if leaks:
                raise WorkspaceError("these files look like they contain secrets and would be committed: "
                                     + "; ".join(f"{f} ({why})" for f, why in leaks.items())
                                     + ". Remove the secret or add the file to .gitignore, then record again.")
            first = not self._has_commits()  # a project's first version holds the whole project as it is
            state.files = files
            state.review = {} if first else self._review(files, [])
        elif self._changed_files() != state.files or not all(self._source_current(f) for f in self.flows()):
            # something changed since the build compiled (the agent answered a question, you edited the design):
            # compile again now, and record only if that compiles
            now = self._changed_files()
            moved = sorted(set(now) ^ set(state.files))[:6] or ["the code or design"]
            results = {f: self.check(f) for f in self.flows()}
            bad = [f for f, r in results.items() if not r.get("passed")]
            if bad:
                raise WorkspaceError(f"{', '.join(moved)} changed after it compiled, and compiling again fails for "
                                     f"{', '.join(bad)}: " + "; ".join((results[bad[0]].get("problems") or [results[bad[0]].get("error", "")])[:2]))
            state.files, state.review = now, self._review(now, [])
        state.review = self._review(state.files, state.review.get("preexisting", []))  # judged by today's rules, not the ones at build time
        others = state.review.get("other_files", [])
        if others and not include_other:
            raise WorkspaceError(
                "these files are outside the code, rules, tests and design, and would be committed too: " + ", ".join(others[:8])
                + ". Remove them or add them to .gitignore, or commit them on purpose: `esp approve --include-other`, "
                "or tick 'also commit' in the studio.")
        results = {flow: self.last_check(flow) or {} for flow in self.flows()}
        stale = [f for f, r in results.items() if not r.get("passed")]
        if stale:
            raise WorkspaceError(f"the latest compile of {', '.join(stale)} did not compile; compile again")
        summary = [f"{flow}: {c}" for flow, changes in self.pending().items() for c in changes]  # what really changed
        if not summary:  # a change to the code alone: say which files, so the version isn't a blank
            summary = [f"code changed: {f}" for f in state.files if not f.startswith((STATE_DIR,))][:12]
        version = self.record_version(summary or ["(no design changes)"], results, files=state.files,
                                      approved_by=approver or self._git_user(), note=note, via=via, attempts=state.attempts)
        self._log(f"[{_now()}] approved by {version.approved_by} via {via}; recorded version {version.number} ({version.commit[:8]})")
        self._set_build(status="passed", version=version.number, message=f"Recorded version {version.number}.")
        return version

    def _unwritten_stubs(self) -> list[str]:
        """Code files that still hold a stub from `esp scaffold` (it raises NotImplementedError until written)."""
        code = self.root / self.config["code"]
        if not code.exists():
            return []
        return sorted(str(p.relative_to(self.root)) for p in code.rglob("*.py")
                      if "__pycache__" not in p.parts and "raise NotImplementedError(" in p.read_text())

    def _source_current(self, flow: str) -> bool:
        """The last compile saw this design, code and checks exactly (a newer compiler alone doesn't count as drift)."""
        cache = self.state / "receipts" / flow / "cache.json"
        try:
            data = json.loads(cache.read_text())
        except (OSError, ValueError):
            return False
        if not (self.state / "receipts" / flow / "receipt.json").exists():
            return False  # a compile that was killed mid-run left no result: it still has to run
        now = self.inputs_key(flow, compiler=False)
        if "src_key" not in data and cache.stat().st_mtime >= self._newest_input(flow):
            data["src_key"] = now  # a compile from before watermarks that nothing has touched since: adopt it
            cache.write_text(json.dumps(data, default=str))
        return data.get("src_key") == now

    def _input_files(self, flow: str) -> list[Path]:
        """Everything a compile of ``flow`` reads from the project: designs, scenarios, the checks (and any helper
        module beside them), and every file of the code (data files too, not only .py)."""
        files = [self.design_path(n) for n in [flow, *self.layers(flow)]]
        files += [self.design_path(flow).with_suffix(".feature")]
        folders = set()
        for k in ("rules", "harness", "steps"):
            path = self.root / self.config[k]
            files.append(path)
            if path.parent != self.root:
                folders.add(path.parent)
        for folder in sorted(folders):
            files += sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix != ".pyc")
        code = self.root / self.config["code"]
        files += sorted(p for p in code.rglob("*") if p.is_file() and p.suffix != ".pyc") if code.is_dir() else [code]
        return [f for f in dict.fromkeys(files) if "__pycache__" not in f.parts and not any(part.startswith(".") for part in f.relative_to(self.root).parts)]

    def _newest_input(self, flow: str) -> float:
        files = self._input_files(flow)
        return max((f.stat().st_mtime for f in files if f.is_file() and "__pycache__" not in f.parts), default=0.0)

    def _compiled_current(self, flow: str) -> bool:
        """The last compile of this flow saw exactly what is on disk now."""
        cache = self.state / "receipts" / flow / "cache.json"
        return cache.exists() and json.loads(cache.read_text()).get("key") == self.inputs_key(flow)

    def reject(self) -> BuildState:
        """Leave the agent's changes in place but do not record them; the build goes back to failed."""
        return self._set_build(status="failed", message="Not approved. Change the code or the design, then compile again.")

    def _run_agent_loop(self) -> None:
        try:
            problems = None
            for round_ in range(1, int(self.config["max_rounds"]) + 1):
                self._set_build(status="running", round=round_)
                brief = self.write_brief(problems)
                agent = self.build_state().mode
                self._log(f"[{_now()}] round {round_}: {_AGENT_NAMES.get(agent, agent)} is building from {brief.relative_to(self.root)}")
                self._run_agent(brief.read_text(), "build", agent)
                self._log(f"[{_now()}] round {round_}: compiling")
                state = self.finish_build()
                if state.status == "ready":
                    return
                problems = (self.state / "build" / "problems.md").read_text()
            self._set_build(status="failed", message=f"Still failing after {self.config['max_rounds']} rounds. See the receipt; the design or a rule may need changing.")
        except Exception as exc:  # noqa: BLE001 — surface any failure in the UI
            self._log(f"[{_now()}] error: {exc}")
            self._set_build(status="error", message=str(exc))

    def _run_agent(self, prompt: str, stage: str, agent: str) -> AgentRun:
        """Run an agent through the middle layer (espalier.agents, built from design/agent_run.mmd):
        the contract, the fences for this stage, then the agent on the brief."""
        try:
            return run_agent(str(self.root), agent, stage, prompt, designs=self.config["designs"].rstrip("/"),
                             python=self.config.get("python") or sys.executable, agent_args=self.config.get("agent_args") or {},
                             model=self.config.get("agent_model") or "", log_path=str(self.state / "build" / "log.txt"))
        except AgentError as exc:
            if any(w in str(exc).lower() for w in ("authenticate", "login", "log in", "not found", "no such file")):
                self._model_status(False, str(exc))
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
            designs=self.config["designs"], flows="\n\n".join(sections), steps=self.config["steps"],
            problems=f"\n## Problems from the last compile: fix these first\n\n{problems}\n" if problems else "",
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
                out.append(f"The compiler could not run:\n```\n{result['error']}\n```")
            out += [f"- {p}" for p in result.get("problems", [])]
        return "\n".join(out)


    # --- verifying: a separate agent writes the checks without seeing the code ------

    def interface_text(self) -> str:
        from espalier.interface import interface
        return interface(self.root / self.config["code"])

    def verify_state(self) -> dict[str, Any]:
        path = self.state / "verify" / "state.json"
        return json.loads(path.read_text()) if path.exists() else {"status": "idle"}

    def _set_verify(self, **changes: Any) -> dict[str, Any]:
        state = {**self.verify_state(), **changes}
        (self.state / "verify" / "state.json").write_text(json.dumps(state, indent=2))
        return state

    def verify_gaps(self) -> list[str]:
        """What is missing from the checks, judged without running the code: every check file parses, the
        harness defines run(cases, seed), and every rule in every design has a definition with its exact words."""
        import py_compile
        gaps: list[str] = []
        for key in ("rules", "harness"):
            path = self.root / self.config[key]
            if not path.exists():
                gaps.append(f"{self.config[key]} does not exist yet")
                continue
            try:
                py_compile.compile(str(path), doraise=True)
            except py_compile.PyCompileError as exc:
                gaps.append(f"{self.config[key]} does not parse: {exc.msg.strip().splitlines()[-1]}")
        harness = self.root / self.config["harness"]
        if harness.exists() and not re.search(r"^def run\(\s*cases\b[^,)]*,\s*seed\b", harness.read_text(), re.M):
            gaps.append(f"{self.config['harness']} must define run(cases, seed)")
        rules = (self.root / self.config["rules"]).read_text() if (self.root / self.config["rules"]).exists() else ""
        for flow in self.flows():
            for layer in [flow, *self.layers(flow)]:
                design = self.draft(layer)
                for r in design.rules:
                    if r.writes is None and r.check is None and r.text not in rules:
                        where = design.label(design.qualify(r.step)) if r.step else "the whole flow"
                        gaps.append(f"rule “{r.text}” ({where}) has no definition in {self.config['rules']}")
        return gaps

    def _code_hashes(self) -> dict[str, str]:
        import hashlib
        code = self.root / self.config["code"]
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(code.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}

    def start_verify(self, agent: str | None = None, wait: bool = False) -> dict[str, Any]:
        """Ask a second agent, which never sees the code, to write the checks from the design and the interface.

        The builder writes the code; this agent writes the rule definitions and the harness. The guard keeps
        them apart: while verifying, the code cannot be read and only the checks can be written; with
        ``isolate_checks`` on, the builder cannot change the checks.
        """
        agent = agent or self.config["agent"]
        if agent not in AGENTS:
            raise WorkspaceError(f"unknown agent {agent!r}; use one of {', '.join(AGENTS)}")
        if self.build_state().status in ("running", "compiling", "checking"):
            raise WorkspaceError("a build is running; wait for it before verifying")
        (self.state / "verify" / "interface.py").write_text(self.interface_text())
        brief = self.state / "verify" / "brief.md"
        brief.write_text(self._verify_brief())
        state = self._set_verify(status="running", agent=agent, started_at=_now(), message="",
                                 code_hashes=self._code_hashes())
        if agent == "handoff":
            self._run_agent(brief.read_text(), "verify", "handoff")
            return self._set_verify(status="waiting_for_agent", message=(
                f"Ask a separate agent (not the one that wrote the code) to follow {brief.relative_to(self.root)}, "
                "then run `esp verify --done`."))
        def run() -> None:
            try:
                self._run_agent(brief.read_text(), "verify", agent)
                self.finish_verify()
            except Exception as exc:  # noqa: BLE001
                self._set_verify(status="failed", message=str(exc))
        if wait:
            run()
        else:
            threading.Thread(target=run, daemon=True).start()
        return state

    def finish_verify(self) -> dict[str, Any]:
        state = self.verify_state()
        if state.get("status") not in ("running", "waiting_for_agent", "failed"):
            raise WorkspaceError("no verification is in progress. Start one (`esp verify`).")
        before, now = state.get("code_hashes", {}), self._code_hashes()
        touched = sorted(f for f in set(before) | set(now) if before.get(f) != now.get(f))
        if touched:
            return self._set_verify(status="failed", message="the verifier changed the code, which it must not do: "
                                    + ", ".join(touched))
        gaps = self.verify_gaps()
        if gaps:
            return self._set_verify(status="failed", gaps=gaps, message="The checks are not complete: " + "; ".join(gaps[:5]))
        return self._set_verify(status="ready", gaps=[], finished_at=_now(),
                                message="The checks are written. Compile to see whether the code meets them (`esp compile`).")

    def _verify_brief(self) -> str:
        sections = []
        for flow in self.flows():
            for layer in [flow, *self.layers(flow)]:
                sections.append(f"### `{layer}` ({self.design_path(layer).relative_to(self.root)})\n\n"
                                f"```mermaid\n{self.draft_text(layer).strip()}\n```\n")
        return _VERIFY_BRIEF.format(designs="\n".join(sections), rules=self.config["rules"],
                                    harness=self.config["harness"], code=self.config["code"],
                                    interface=(self.state / "verify" / "interface.py").relative_to(self.root))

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
        if self.build_state().status in ("running", "compiling", "checking"):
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
                f"Ask your coding agent to follow {brief.relative_to(self.root)}, then press Compile plan "
                "(`esp plan --compile`)."))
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
            raise WorkspaceError("no plan is in progress. Start one (`esp plan`, or Plan in the studio).")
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
            from espalier.layers import discover_layers
            for flow in self.flows():
                discover_layers(self.draft(flow), self.design_path(flow))  # misplaced or mislabeled layers fail here
        except (DesignError, WorkspaceError) as exc:
            return self._set_plan(status="failed", message=f"The plan does not parse: {exc}. Fix it and compile again.")
        wrote_code = [f for f in self._dirty_code() if f not in state.get("code_before", [])]
        if wrote_code:
            notes.append(f"the agent changed code while planning ({', '.join(wrote_code[:5])}); planning should not "
                         "write code. Those changes are still in your working tree; the build will compile them.")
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
        """A decision by its id, a number from `esp questions`, or words from its topic."""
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
        """An agent records a lower-level choice (from the Espalier tools). Never *stated*, and it may not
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

    # --- testing: scenarios, on demand or in the compiler ----------------------------
    #
    # A test is evidence that behavior is built the way the design says. Scenarios in the compiler
    # (design/<flow>.feature) run on every check. Everything else runs when you ask: kept ones in
    # scenarios/, run-once ones in .espalier/scratch/ (not committed). A self-contained test can be
    # moved into the compiler (the promote flow decides); others stay on demand.

    def _scratch(self) -> Path:
        return self.state / "scratch"

    def test_files(self) -> dict[str, list[Path]]:
        designs = self.root / self.config["designs"]
        kept = self.root / self.config["scenarios"]
        return {
            "compiler": sorted(designs.glob("*.feature")) if designs.is_dir() else [],
            "kept": sorted(kept.rglob("*.feature")) if kept.is_dir() else [],
            "scratch": sorted(self._scratch().glob("*.feature")) if self._scratch().is_dir() else [],
        }

    def _results(self) -> dict[str, Any]:
        path = self.state / "tests" / "results.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def _all_drafts(self) -> dict[str, Design]:
        out = {}
        for name in self.designs():
            try:
                out[name] = self.draft(name)
            except DesignError:
                pass
        return out

    def tests(self) -> list[dict[str, Any]]:
        """Every scenario, where it lives, how it last ran, and whether a box it touches changed since."""
        results, drafts, out = self._results(), self._all_drafts(), []
        from_checks = {}  # compiler tests also run with every check: use that run when it is newer
        for flow in self.flows():
            check = self.last_check(flow) or {}
            for sc in check.get("scenarios", []):
                meta = self.state / "receipts" / flow / "receipt.meta.json"
                ran_at = check.get("created_at") or (json.loads(meta.read_text()).get("created_at", "") if meta.exists() else "")
                from_checks[sc["id"]] = {**sc, "ran_at": ran_at, "steps": [], "path": [], "rules": [],
                                         "tags": [], "hashes": {}, "in_check": True}
        for level, files in self.test_files().items():
            for file in files:
                rel = file.relative_to(self.root).as_posix()
                for sc in parse_feature(file.read_text(), rel):
                    last = results.get(sc.id)
                    checked = from_checks.get(sc.id)
                    if checked and (not last or checked["ran_at"] > last.get("ran_at", "")):
                        last = checked
                    changed = [n for n, h in (last or {}).get("hashes", {}).items() if h and box_hash(drafts, n) != h]
                    out.append({"id": sc.id, "name": sc.name, "file": rel, "level": level, "tags": sc.tags,
                                "boxes": sc.boxes, "exploration": sc.exploration, "text": scenario_text(sc),
                                "steps": [{"keyword": st.keyword, "text": st.text} for st in sc.steps],
                                "last": last, "stale": changed})
        return out

    def test_run(self, ids: list[str] | None = None, level: str | None = None, repeat: int = 1) -> list[dict[str, Any]]:
        """Run scenarios now (all on-demand ones by default), with recording on."""
        files = self.test_files()
        if ids:
            wanted = {i.split("::", 1)[0] for i in ids}
            chosen = [f for fs in files.values() for f in fs if f.relative_to(self.root).as_posix() in wanted]
        elif level:
            chosen = files.get(level, [])
        else:
            chosen = files["kept"] + files["scratch"]  # on demand; compiler tests run with every check
        if not chosen:
            return []
        out = self.state / "tests" / "last-run.json"
        python = self.config.get("python") or sys.executable
        args = [python, "-m", "espalier", "scenarios", "--designs", str(self.root / self.config["designs"]),
                "--root", str(self.root), "--out", str(out), "--repeat", str(repeat)]
        for f in chosen:
            args += ["--file", str(f)]
        for i in ids or []:
            args += ["--only", i]
        for key in ("steps", "rules"):
            if (self.root / self.config[key]).exists():
                args += [f"--{key}", str(self.root / self.config[key])]
        out.unlink(missing_ok=True)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PACKAGE_ROOT), str(self.root), os.environ.get("PYTHONPATH", "")])}
        done = subprocess.run(args, capture_output=True, text=True, cwd=self.root, env=env, timeout=900)
        if not out.exists():
            raise WorkspaceError("the scenarios could not run:\n" + "\n".join((done.stderr or done.stdout).strip().splitlines()[-12:]))
        results = json.loads(out.read_text())
        store = self._results()
        for r in results:
            r["ran_at"] = _now()
            store[r["id"]] = r
        (self.state / "tests" / "results.json").write_text(json.dumps(store, indent=2, default=str))
        return results

    def test_save(self, text: str, level: str = "scratch", file: str | None = None, name: str = "") -> str:
        """Save scenarios: into an existing feature file, or a new one at the chosen level."""
        if not parse_feature(text):
            raise WorkspaceError("no scenario found: write `Scenario: …` followed by Given/When/Then steps")
        if file:
            path = (self.root / file).resolve()
            if not any(path == f.resolve() for fs in self.test_files().values() for f in fs):
                raise WorkspaceError(f"{file} is not a scenarios file of this project")
            if path.parent == (self.root / self.config["designs"]).resolve():
                raise WorkspaceError("scenarios in the compiler change only by moving a test in (or by editing the design yourself)")
        else:
            if level not in ("kept", "scratch"):
                raise WorkspaceError("new tests start on demand (kept or run once); move them into the compiler afterwards")
            folder = self.root / self.config["scenarios"] if level == "kept" else self._scratch()
            folder.mkdir(parents=True, exist_ok=True)
            base = slug(name or parse_feature(text)[0].name)[:48] or "test"
            path = folder / f"{base}.feature"
            n = 2
            while path.exists():
                path, n = folder / f"{base}-{n}.feature", n + 1
        body = text if text.lstrip().startswith(("Feature:", "@", "#")) and "Feature:" in text else f"Feature: {name or 'tests'}\n\n" + text
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body.rstrip("\n") + "\n")
        return path.relative_to(self.root).as_posix()

    def test_update(self, scenario_id: str, text: str) -> str:
        """Replace one scenario in its file, leaving the others as they are. Returns its new id."""
        found, path = self._scenario(scenario_id)
        if found["level"] == "compiler":
            raise WorkspaceError("a compiler test is part of the design: move it out, or edit the design file yourself")
        new = parse_feature(text)
        if len(new) != 1:
            raise WorkspaceError("write exactly one `Scenario:` here (add more as new tests)")
        lines = path.read_text().splitlines()
        sc = next(s for s in parse_feature("\n".join(lines)) if s.name == found["name"])
        start = sc.line - 1
        while start > 0 and lines[start - 1].strip().startswith("@"):
            start -= 1
        end = sc.line
        while end < len(lines) and not lines[end].strip().startswith(("Scenario:", "Example:", "@")):
            end += 1
        block = ["  " + line if line.strip() else line for line in scenario_text(new[0]).splitlines()]
        path.write_text("\n".join(lines[:start] + block + [""] + lines[end:]).rstrip("\n") + "\n")
        return f"{found['file']}::{new[0].name}"

    def _scenario(self, scenario_id: str) -> tuple[dict[str, Any], Path]:
        found = next((t for t in self.tests() if t["id"] == scenario_id), None)
        if found is None:
            raise WorkspaceError(f"no test {scenario_id!r}")
        return found, self.root / found["file"]

    def test_keep(self, scenario_id: str) -> dict[str, Any]:
        """A run-once test becomes kept (committed, on demand)."""
        found, path = self._scenario(scenario_id)
        if found["level"] != "scratch":
            raise WorkspaceError("only a run-once test can be kept; this one is already committed")
        sc = next(s for s in parse_feature(path.read_text(), found["file"]) if s.name == found["name"])
        new_file = self.test_save(scenario_text(sc), level="kept", name=found["name"])
        self._drop(path, sc.name)
        return {"file": new_file, "id": f"{new_file}::{sc.name}"}

    def test_promote(self, scenario_id: str) -> dict[str, Any]:
        """Move a test into the compiler, if it is small enough (it is run twice first)."""
        from espalier.agents.promote import promote
        found, _ = self._scenario(scenario_id)
        if found["level"] == "compiler":
            raise WorkspaceError("it is already part of the compiler")
        runs = self.test_run([scenario_id], repeat=2)
        if not runs:
            raise WorkspaceError("the test did not run")
        result = promote(str(self.root), runs[0], designs=self.config["designs"].rstrip("/"))
        return {"moved": result.moved, "message": result.message, "destination": result.destination}

    def test_delete(self, scenario_id: str) -> None:
        found, path = self._scenario(scenario_id)
        if found["level"] == "compiler":
            raise WorkspaceError("a compiler test is part of the design: remove it by editing the design")
        self._drop(path, found["name"])

    def _drop(self, path: Path, name: str) -> None:
        from espalier.agents.promote import _without
        text = path.read_text()
        sc = next(s for s in parse_feature(text) if s.name == name)
        rest = _without(text, sc.line)
        if parse_feature(rest):
            path.write_text(rest)
        else:
            path.unlink()

    def test_resolve(self, scenario_id: str, action: str) -> dict[str, Any]:
        """Settle behavior an exploration found that nobody decided.

        ``keep``: what happens now is what you want. The test is rewritten with Then steps that pin it
        down, and kept. ``question``: make it an open question on the box, for a plan to settle."""
        found, path = self._scenario(scenario_id)
        last = found.get("last") or {}
        if not last.get("undecided"):
            raise WorkspaceError("run the test first: only an exploration that found undecided behavior can be resolved")
        if action == "keep":
            steps = [s for s in found["steps"] if s["text"].lower().strip() != EXPLORE]
            body = [f"    {s['keyword']} {s['text']}" for s in steps] + [f"    Then {t}" for t in observed_then_steps(last)]
            tags = [t for t in found["tags"] if t != "what-if"] + ["stated"]
            text = " ".join("@" + t for t in tags) + f"\nScenario: {found['name']}\n" + _regroup("\n".join(body)) + "\n"
            new_file = self.test_save(text, level="kept", name=found["name"])
            self._drop(path, found["name"])
            return {"file": new_file, "message": "Kept: the behavior is now stated by you and verified whenever the test runs."}
        if action == "question":
            box = (last["undecided"].get("boxes") or [None])[-1]
            design, step = self._design_of(box) if box else (self.flows()[0], None)
            decided = self.record_decision(design, f"when {found['name']}", "?", step=step, origin="open",
                                           options=[f"keep what it does now: {last['undecided']['end']}", "something else"])
            return {"message": f"Asked on the box: {decided['text']}", "decision": decided}
        raise WorkspaceError("action must be 'keep' or 'question'")

    def _design_of(self, node_id: str) -> tuple[str, str | None]:
        names = sorted((n for n in self.designs() if node_id.startswith(n + ".")), key=len, reverse=True)
        if names:
            return names[0], node_id[len(names[0]) + 1:]
        return node_id, None

    def test_draft(self, description: str, flow: str | None = None, box: str | None = None) -> str:
        """Write Gherkin from what you want tested (a model drafts it; you review it before saving)."""
        flow = flow or self.flows()[0]
        designs = "\n\n".join(f"```mermaid\n{self.draft_text(n).strip()}\n```" for n in [flow, *self.layers(flow)])
        steps_file = self.root / self.config["steps"]
        known = re.findall(r"""@(given|when|then)\(\s*["'](.+?)["']\s*\)""", steps_file.read_text()) if steps_file.exists() else []
        prompt = _DRAFT_TESTS.format(designs=designs, builtin="\n".join(f"- Then {p}" for p in BUILTIN_PHRASES),
                                     known="\n".join(f"- {k.title()} {p}" for k, p in known) or "(none yet)",
                                     box=f"The test is about the box '{box}' (tag it @box:{box})." if box else "",
                                     description=description)
        reply = self._llm(prompt)
        match = re.search(r"```(?:gherkin|feature)?\s*\n(.*?)```", reply, re.S)
        text = (match.group(1) if match else reply).strip() + "\n"
        if not parse_feature(text):
            raise WorkspaceError(f"the model did not return a scenario. It said: {reply.strip()[:300]}")
        return text

    def test_brief(self) -> Path:
        """The brief for writing step definitions: which steps the tests use that nothing defines yet."""
        undefined: dict[str, list[str]] = {}
        for t in self.tests():
            for st in (t.get("last") or {}).get("steps", []):
                if st["status"] == "undefined":
                    undefined.setdefault(f"{st['keyword']} {st['text']}", []).append(t["name"])
        path = self.state / "tests" / "brief.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        listed = "\n".join(f"- `{s}` (used by: {', '.join(sorted(set(n)))})" for s, n in undefined.items()) or "- (run the tests first to find them)"
        path.write_text(_STEPS_BRIEF.format(steps=self.config["steps"], undefined=listed,
                                            builtin="\n".join(f"- `Then {p}`" for p in BUILTIN_PHRASES)))
        return path

    def test_steps(self, agent: str | None = None) -> dict[str, Any]:
        """Have an agent write the missing step definitions (or hand the brief to your own)."""
        agent = agent or self.config["agent"]
        brief = self.test_brief()
        run = self._run_agent(brief.read_text(), "build", agent)
        if agent == "handoff":
            return {"status": "waiting_for_agent", "message": f"Ask your agent to follow {brief.relative_to(self.root)}, then run the tests."}
        return {"status": "done", "message": run.tail[-300:]}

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
            trailer = (f"Espalier-Version: {number}\nApproved-by: {approved_by}\nApproved-via: {via}"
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
        """Commits after version ``number`` that Espalier did not make (a rollback undoes them too)."""
        target = next((v for v in self.versions() if v.number == number), None)
        if target is None or not target.commit:
            return []
        log = self._git("log", "--format=%h %s%x00%b%x01", f"{target.commit}..HEAD")
        out = []
        for entry in filter(None, (e.strip() for e in log.split("\x01"))):
            head, _, body = entry.partition("\x00")
            if "Espalier-Version:" not in body:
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
                    f"version {number}'s code ({', '.join(failing)}: "
                    + "; ".join((results[f].get("problems") or [results[f].get("error", "")])[0] for f in failing)
                    + ") does not compile any more. That can be the old code or the test setup. Nothing was changed. "
                    "Use `esp rollback --force` (or force in the studio) to roll back anyway.")
            files = self._changed_files()
        except Exception:
            self._git("read-tree", "-u", "--reset", head)  # put everything back as it was
            raise
        summary = [f"Rolled back to version {number} (commit {target.commit[:8]})"]
        if foreign:
            summary.append(f"This also undid {len(foreign)} commit(s) made outside Espalier: " + "; ".join(foreign[:5]))
        version = self.record_version(summary, results, files=files, approved_by=approver or self._git_user(),
                                      note="rollback" + (" (forced, did not compile)" if failing else ""), rollback_of=number)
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
        self._reload_config()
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
            "tests": self._safe(self.tests, []), "builtin_steps": BUILTIN_PHRASES,
            "lifecycle": self._safe(self.lifecycle, None), "agent_status": self.agent_status(),
            "design_problems": self._safe(self.design_format_problems, []),
            "studio": self.studio_data(), "sync": self._safe(self.sync, {}),
            "unsaved": self._unsaved(),  # code, design, scenarios or checks differ from the last saved version
            "design_changes": {"mode": self.design_change_mode(), "request": self.design_request()},
            "talked": (self.state / "chat" / "design-prompt.md").exists(),  # a conversation was started here before
        }

    @staticmethod
    def _safe(fn: Any, default: Any) -> Any:
        try:
            return fn()
        except (DesignError, WorkspaceError):
            return default

    def code_markers(self) -> set[str]:
        """Every step id some function in the code is marked with (@node("flow.step")): which steps have code."""
        from espalier.checks import _annotations_in
        code = self.root / self.config["code"]
        found: set[str] = set()
        for path in (sorted(code.rglob("*.py")) if code.is_dir() else []):
            if any(part.startswith(".") or part in {"__pycache__", "node_modules"} for part in path.parts):
                continue
            found.update(node_id for node_id, _ in _annotations_in(path))
        return found

    def _design_entry(self, name: str, check: dict[str, Any] | None, markers: set[str] | None = None) -> dict[str, Any]:
        """What the studio shows for one design: a flow, or the inner layer of a box."""
        try:
            draft = self.draft(name)
            markers = self.code_markers() if markers is None else markers
            return {
                "name": name, "file": str(self.design_path(name).relative_to(self.root)), "layer": draft.is_layer,
                "box": self._box_label(name) if draft.is_layer else None,
                "summary": describe_origins(draft), "text": self.draft_text(name), "built": self.baseline_text(name) is not None,
                "built_text": self.baseline_text(name) or "",
                "changes": self.changes_since_built(name), "diagram": diff_mermaid(self._baseline(name), draft),
                "steps": [
                    {"id": n, "label": draft.labels[n], "rules": draft.rules_for(draft.qualify(n)),
                     "has_code": draft.qualify(n) in markers,
                     "next": sorted(b for a, b in draft.edges if a == n), "prev": sorted(a for a, b in draft.edges if b == n),
                     "nondeterministic": n in draft.directive_list("nondeterministic"),
                     "decision": draft.shapes.get(n) == "{", "origin": draft.step_origin(n),
                     "decisions": [_decision_json(name, d) for d in draft.decisions_for(n)],
                     "labels": {b: draft.edge_labels[(a, b)] for a, b in draft.edges if a == n and (a, b) in draft.edge_labels}}
                    for n in draft.labels
                ],
                "flow_rules": draft.rules_for(draft.flow),
                "feature": (self.design_path(name).with_suffix(".feature").read_text()
                            if not draft.is_layer and self.design_path(name).with_suffix(".feature").exists() else ""),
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
                        notes.append(f"added as a new branch from '{design.labels[x]}' ({why}); label the arrow with `esp label`")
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


def _regroup(body: str) -> str:
    """Repeated keywords read as And: "Then a / Then b" becomes "Then a / And b"."""
    out, last = [], None
    for line in body.splitlines():
        word, _, rest = line.strip().partition(" ")
        out.append(f"    {'And' if word == last else word} {rest}")
        last = word
    return "\n".join(out)


_DRAFT_TESTS = """You write behavior tests in Gherkin for Espalier, a design-first programming system.

The design (Mermaid flowcharts; boxes are steps, labels in [] or {{}}):
{designs}

Then steps that are built in (they verify the recorded runs; use the box labels exactly, in quotes):
{builtin}

Step definitions the project already has (reuse their wording when they fit):
{known}

{box}
What the user wants to test: {description}

Write one to three scenarios. Rules:
- Given steps set up the situation, When steps run the flow, Then steps say what must have happened.
- Prefer the built-in Then steps for anything about the design (which arrow, which box ran, timing).
- If the user asks "what if" or wants to explore, end with "Then show what happens" and tag it @what-if.
- Tag a scenario @box:<step id> when it is about one box; tag @real if it needs real services.
- Reply with only the Gherkin in a ```gherkin block (no Feature line needed).
"""

_STEPS_BRIEF = """# Step definitions brief from Espalier

Write the missing step definitions in `{steps}`. Do not change any `.feature` file or the design:
the scenarios are the user's words, and the steps only connect them to the code.

```python
from espalier.scenarios import given, when, then

@given("the gateway declines cart {{cart}}")
def declines(ctx, cart):
    ctx.gateway = FakeGateway(declines={{cart}})   # set up fakes on ctx

@when("the customer checks out cart {{cart}}")
def checkout(ctx, cart):
    return Checkout(ctx.store, ctx.gateway).run(cart)   # the return value becomes ctx.result
```

- `{{name}}` in a pattern matches one word or a quoted string, and is passed in as an argument
  (numbers are converted).
- A When step that raises does not fail the test: the error goes in `ctx.error`, so a Then can verify
  it. Given and Then steps fail the test when they raise or `assert` fails.
- These Then steps are built in and need no definition:
{builtin}
- Every run is recorded, so `ctx.runs_of("Charge card")` gives the recorded runs of a box.

## Steps the tests use that nothing defines yet

{undefined}
"""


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


_AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex", "handoff": "your agent"}
def _read_json(path: Path) -> dict[str, Any]:
    """A JSON object from ``path``, or {} when it is missing, half-written or not an object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_atomic(path: Path, text: str) -> None:
    """Write so a reader (the guard hook, the studio) never sees a half-written file."""
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


AGENT_FILES = ("CLAUDE.md", "AGENTS.md", ".mcp.json", ".claude/settings.json")


_VERIFY_BRIEF = """# Verify: write the checks from the design, without the code

You are the **verifier**. Another agent wrote the code; you write what it is checked against. You will not see
the code: reading `{code}` is blocked, and so are shell commands. Work only from:

- the design below (its rules say what must hold), and
- the interface of the code, `{interface}`: the names, signatures, `@node` markers and docstrings, no bodies.

Write:

1. **`{rules}`**: one `@rule("<flow>.<box>", "<the rule's exact words>")` per rule in the design. Each
   gets a `ctx` with `ctx.inputs` (the box's arguments), `ctx.output` (what it returned), `ctx.failed`, and
   returns `None` when the rule holds, a short reason when it doesn't, or `NOT_APPLICABLE`. Judge what the
   **rule says**, all of it: if it says a record is kept, check the record, not just the return value.
2. **`{harness}`**: `def run(cases, seed)` that drives the flow through every arrow of the design, with a
   seeded `random.Random(seed)`, including the edge cases the rules name (boundaries: equal to the limit, one
   over, one under).

If the design has `%% writes <box>: ...` lines, the compiler itself checks that each box changes nothing in
the watched state except those paths, and that nothing changes between boxes; do not write rules for them.
Call `watch(lambda: <the state>)` once at the start of `run` (`from espalier import watch`); then every rule
gets `ctx.before` and `ctx.after` (that state when the box started and finished) and `ctx.changes()`.

`ctx.inputs`, `ctx.output`, `ctx.before` and `ctx.after` are copies taken at the moment the box ran (so later
steps can't rewrite them): compare them by value (`==`), never by identity (`is`).

Take every number and condition from the design, never guess one from a name. If the design does not say
enough to write a rule, write the strictest reading and say so in your final message. Do not change the code
or the design.

## The design

{designs}
"""


def _mutant_key(m: dict[str, Any]) -> str:
    """A planted bug by where and what, without line numbers, so unrelated edits don't un-accept it."""
    return f"{m['box']}|{m['kind']}|{m['change']}"


def agent_status(agent: str) -> dict[str, Any]:
    """Whether an agent can run here, how it is connected, and how to connect it if not."""
    from espalier.credentials import PROVIDERS
    names = {"claude": "Claude Code", "codex": "Codex", "handoff": "your own agent"}
    out: dict[str, Any] = {"agent": agent, "name": names.get(agent, agent)}
    if agent == "handoff":
        return out | {"ok": None, "how": "you give the brief to your own agent"}
    binary = shutil.which(agent)
    key_env = {"claude": PROVIDERS["anthropic"]["env"], "codex": PROVIDERS["openai"]["env"]}.get(agent, "")
    if binary is None:
        return out | {"ok": False, "why": f"{names.get(agent, agent)} isn't installed on this computer",
                      "fix": "install", "install": {"claude": "https://claude.com/claude-code",
                                                   "codex": "https://github.com/openai/codex"}.get(agent, "")}
    if key_env and os.environ.get(key_env):
        return out | {"ok": True, "how": "API key"}
    try:
        if agent == "claude":
            done = subprocess.run([binary, "auth", "status", "--json"], capture_output=True, text=True, timeout=10)
            ok = bool(json.loads(done.stdout or "{}").get("loggedIn"))
        else:
            done = subprocess.run([binary, "login", "status"], capture_output=True, text=True, timeout=10)
            ok = done.returncode == 0 and "not" not in (done.stdout + done.stderr).lower()
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return out | {"ok": None}
    login = {"claude": "claude auth login", "codex": "codex login"}.get(agent, "")
    return out | ({"ok": True, "how": "signed in"} if ok else
                  {"ok": False, "why": f"{names.get(agent, agent)} isn't signed in", "fix": "login", "login": login})


def _agent_failure(agent: str | int, output: str) -> str:
    name = _AGENT_NAMES.get(str(agent), "The model") if isinstance(agent, str) else "Claude Code"
    lowered = output.lower()
    if "authenticate" in lowered or "login" in lowered or "log in" in lowered:
        return (f"{name} isn't signed in. Sign in: press Sign in (or run `claude auth login` in a terminal), then "
                "try again. Or go on without it: add the steps yourself, and write the code from `esp scaffold`'s stubs.")
    if isinstance(agent, int):
        return f"Claude Code exited with code {agent}: {output.strip()[-400:]}"
    return f"{output.strip()[-600:]}"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


_DESIGN_TALK = """You are designing a software project together with the user, in an Espalier project at {root}.

Espalier is a behavior compiler: the design is the source of truth (Mermaid flows with rules), code is written
against it with @node markers, and compiling verifies the code does what the design says. Right now you are in
the DESIGN conversation. Work the way you normally would: research freely (read files, search the web, run
commands, try small prototypes in a scratch folder), ask the user questions, push back, suggest options.

What the user said they want: {words}

Your job in this conversation:
- Keep the design artifact current as you and the user agree on things: {flows}. Update it whenever a decision is
  made, so the user sees the design take shape on their canvas. Small, frequent edits beat one big one at the end.
- Format: first line `%% flow: <name>`, where <name> is the design file's own name (design/<name>.mmd; don't rename
  a flow inside its file); then `flowchart LR`; steps are boxes `id[Label]`, decisions `id{{Label?}}`,
  arrows `a --> b` or `a -->|yes| b`; ids are lower_snake_case and stable. Behavior rules are lines
  `%% rule <step_id>: <a verifiable fact about inputs and outputs>` (or `%% rule: ...` for the whole flow).
  What a step may change: `%% writes <step_id>: <paths>`; effects: `%% does <step_id>: network, files, ...`;
  checkable rules: `%% check <step_id>: <python expression over inputs, output, before, after>`.
- Tests are part of the design: write them as BDD scenarios in design/<flow>.feature (Gherkin):
  `Feature: <flow>`, then `Scenario: <what>` with `Given ... / When ... / Then ...` lines in plain words.
  Built-in checks you can use in Then lines: "<box>" ran, "<box>" did not run, "<box>" takes "<arrow>",
  it succeeds, it fails with "<message>". The compiler runs these scenarios; Python tests don't count as evidence.
  Write scenarios at the level the user described, not finer. Tag every scenario on the line above it: `@stated` if it
  follows from something the user said, `@assumed` if you extrapolated it (extra cases, invented detail). The studio
  shows them differently and the user decides which guesses to keep. Never tag your own guess `@stated`.
- A step can have its own inner flow, to say how it works inside: design/<flow>/<step_id>.mmd, with the first line
  `%% flow: <flow>.<step_id>` (and deeper ones as design/<flow>/<step_id>/<inner_id>.mmd). Draft these as you and the
  user work out what a step really does; the user opens them from the step. The compiler later checks the code inside
  that step against it.
- Choices the user didn't make go in as decisions: `%% decision <step>: <topic> = <choice> (filled|assumed|open)`.
  Only the user states things; ask when it changes behavior.
- Keep research findings in {notes}/ (markdown), so they outlast this conversation.
- Work freely: research, run things, prototype in a scratch folder, whatever helps. The real code ({code}/) is written
  at build time, against the finished design: Espalier writes the code skeleton from the design then, and you fill it
  in. So while designing, put what you learn into the design and notes, not into {code}/.
- When the design looks complete and the user agrees, say so and tell them to press Build in the studio
  (or run `esp build`).
"""

_BUILD_TALK = """You are building a software project with the user watching, in an Espalier project at {root}.

The design is done: {flows}, with its scenarios in the matching .feature files. Follow the build brief, {brief}:
it says which @node marker goes on which function and which rules need definitions.
Stay inside the design. Every function that does a step carries that step's @node marker; don't add behavior
the design doesn't have (the compiler fails code that runs outside every box, steps the design doesn't have, and
effects it doesn't list). If the design is missing something you need, or can't be built as written, call
esp_request_design_change (flow, why, and the change you need). If the project auto-accepts design changes it says so
and you edit the design yourself, telling the user what changed; otherwise wait: the user decides, and once they
allow it you may edit the design and carry on. Never work around the design silently.
Espalier has already written the code skeleton from the design ({code}/): every step's function with its @node
marker, every decision's choose(...) call, and each step's rules in its docstring. Fill in the bodies. Don't add,
remove or rename @node markers or choose(...) calls; helper functions are fine, but each step's work happens in
its marked function. The compiler checks every marker against the design.
Tests are the design's scenarios: write step definitions for them in checks/steps.py so they run on every compile
(Python tests don't count as evidence). Talk to the user about anything the design doesn't settle. Don't change the
design itself while building except through esp_request_design_change, as above.
Compile with the espalier tools or `esp compile` and fix what it reports; a hook compiles before you stop.
When it compiles, tell the user to record a version (Record a version in the studio, or `esp approve`).
"""


_EDIT_PROMPT = """You edit software designs written as Mermaid flowcharts for Espalier.

Rules for the format:
- Keep the first line exactly: %% flow: {flow}
- Steps are boxes: id[Label] (or id{{Label}} for a decision). ids are lower_snake_case and stable:
  never rename an existing id, only its label.
- Arrows: a --> b, with optional labels a -->|yes| b.
- Behavior rules are comment lines: `%% rule <step_id>: <plain sentence>` for one step,
  `%% rule: <sentence>` for the whole flow. Write rules as verifiable facts about inputs and outputs.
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


_HARNESS_STUB = '''"""Drives the flows ({flows}) with generated cases. Espalier records every annotated step."""
import random

from espalier import watch


def run(cases: int, seed: int):
    rng = random.Random(seed)
    world = None  # build fake external services and test data here, using rng only
    watch(lambda: world)  # every step records this state before and after: ctx.before, ctx.after, ctx.changes()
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


_PLAN_BRIEF = """# Plan brief from Espalier (mode: {mode}, the agent {mode_text})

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
   verifiable facts about the inner steps, `%% nondeterministic: <steps>` for inner steps that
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
When you are done, Espalier compiles the plan and shows the user what you filled in.
"""


_BRIEF = """# Build brief from Espalier

The design below is the source of truth. Make the code match it. Do not edit the design
files under `{designs}/`; if the design looks wrong or impossible, say so in your final
message instead.
{problems}
## How code maps to the design

- Code lives under `{code}/`.
- Each flow has one entry point decorated `@node("<flow>")`. Each step `x` is implemented by
  exactly one function decorated `@node("<flow>.x")`, or a `with node("<flow>.x"):` block.
  `from espalier import node`. The entry point calls the steps in the order of the arrows.
- All I/O (database, network, LLM, files) happens inside a step, never in the code between steps.
- Clock, randomness and IDs are only used inside steps the design marks `%% nondeterministic`,
  or are passed in (inject a clock or ID source).
- A decision (a step with labeled arrows) calls `choose("<label>")` (`from espalier import choose`)
  with the label of the arrow it takes. The compiler fails runs that go down another arrow.
- A `with node("<flow>.x", amount=amount) as step:` block records its keyword arguments as inputs;
  call `step.output(value)` to record what it produced.
- If a step handles a separate request (it runs at a different time from the rest), it belongs in
  its own flow with its own entry point.
- Every `%% rule` line needs exactly one `@rule` definition in `{rules}`. A rule on a step is `@rule("<flow>.<step>", ...)`;
  a rule on the whole flow (`%% rule: ...`) is `@rule("<flow>", ...)` and sees the entry point's run.
  `esp scaffold` writes failing stubs with the exact text:

  ```python
  from espalier import NOT_APPLICABLE, rule

  @rule("<flow>.<step>", "<the rule text, exactly as written in the design>")
  def name(ctx):
      # ctx.inputs (the step's arguments), ctx.output (its return value), ctx.failed (it raised;
      # ctx.span.error says why), ctx.root (the whole flow run), ctx.world (what the harness returned)
      if <this run is not a case the rule is about>:
          return NOT_APPLICABLE
      return None if <rule holds> else "<counterexample in plain words>"
  ```

  Rules also run on runs where the step raised. Write each definition from the rule's text, not from
  your implementation: it must be able to fail. The compiler alters outputs to confirm that it can,
  and fails rules that never apply.
- **Inner layers.** A box with an inner layer (`### Inner layer` below) is built from it: each inner step
  `y` of box `<flow>.<box>` is a function decorated `@node("<flow>.<box>.y")`, called by the box's own
  function in the order of the inner arrows. Every inner layer is compiled exactly like the flow: I/O
  inside the box must happen inside one of its inner steps, and its rules need definitions too.
- Prefer decorated functions over `with node(...)` blocks for any step that does I/O or varies, so tests
  can replace it: `with override("<flow>.<box>.y", raises=SomeError()):` or `returns=...` (from
  `espalier import override`). Use overrides in the harness to reach failure paths (declines,
  timeouts, bad replies) instead of hoping random inputs get there.
- Follow the decisions listed with each design. If you must make a new lower-level choice (a library,
  a table layout, a retry policy), add it to that box's inner layer as
  `%% decision <step>: <topic> = <choice> (filled)`, or `(assumed)` if it changes behavior the user
  would notice. Using a database, network, payment, LLM or messaging library without a decision that
  names it doesn't compile.
- `{harness}` defines `run(cases, seed)`: build a small test world (fake external services,
  seeded randomness), call each flow's entry point `cases` times with varied generated inputs
  that reach every arrow and every rule's case (including failures, limits and edge cases),
  and return the world. Same seed, same runs. An arrow or step no case reaches doesn't compile.
- **Scenarios.** Each `{designs}/<flow>.feature` holds Given/When/Then examples the compiler runs. Their Given and
  When lines (and any Then line the compiler doesn't know) need definitions in `{steps}`; `esp scaffold` writes
  a starter file with one stub per line. A pattern like `a bill of {{amount}}` matches one word or a quoted string
  and passes it in; a When step's return value becomes `ctx.result`, and a When that raises puts the error in
  `ctx.error`. To expect a failure, use a Then line that starts "it fails", "it is rejected", "it raises <Error>"
  or "it is reported as …". Don't edit the `.feature` files: they are the user's words.

## The design

{flows}
When you are done, Espalier compiles the code against the design. You do not need to run it.
"""
