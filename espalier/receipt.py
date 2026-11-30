"""Turn the compiler's results into a receipt: per-step verdicts, drawn on the user's own diagram.

A receipt must never pass on nothing. A step that never ran, a rule that never applied, an
arrow no run took, or a decision that doesn't say which way it went all fail. Weaker evidence
(a step with no rules, a rule that never failed even on altered outputs) is shown as such.
"""
from __future__ import annotations

import functools
import html
import json
import random
import types
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, datetime
from typing import Any

from espalier.annotate import Span
from espalier.boundaries import Boundaries
from espalier.checks import Conformance, Coverage, Replay, RuleResult
from espalier.design import Design, edge_label_set

# Verdicts, strongest evidence first.
FAILED = "failed"
TESTED = "verified"  # ran, and every rule on it held on the runs it applied to
UNCHECKED = "no rule"  # ran in the right order, but no rule says what it must do
NOT_RUN = "not run"
NOT_ANNOTATED = "not annotated"  # in the design, no code says it implements it
UNDECLARED = "undeclared"  # in the code or the runs, not in the design

MEANING = {
    TESTED: "ran, and its rules held on every run they applied to",
    UNCHECKED: "ran in the right order, but no rule says what it must do",
    FAILED: "a rule broke, the flow was wrong, or the compiler found a problem",
    NOT_RUN: "no generated case reached it, so there is no evidence about it",
    NOT_ANNOTATED: "no code is marked as implementing this step",
    UNDECLARED: "code runs as a step that is not in the design",
}
STYLE = {
    FAILED: "fill:#fde2e1,stroke:#c0392b,stroke-width:2px,color:#000",
    TESTED: "fill:#dff5e3,stroke:#1e8449,stroke-width:2px,color:#000",
    UNCHECKED: "fill:#f1f1ef,stroke:#8a8a85,color:#000",
    NOT_RUN: "fill:#fff4d6,stroke:#b9770e,stroke-dasharray:4 3,color:#000",
    NOT_ANNOTATED: "fill:#fff4d6,stroke:#b9770e,stroke-dasharray:4 3,color:#000",
    UNDECLARED: "fill:#fde2e1,stroke:#c0392b,stroke-dasharray:4 3,color:#000",
}
FAILING = {FAILED, NOT_RUN, NOT_ANNOTATED, UNDECLARED}


@dataclass
class NodeReport:
    node_id: str
    label: str
    verdict: str
    location: list[str] = field(default_factory=list)
    runs: int = 0
    rules: list[RuleResult] = field(default_factory=list)  # checks matching a rule in the design
    orphan_rules: list[RuleResult] = field(default_factory=list)  # checks with no rule in the design
    rules_not_implemented: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # each one fails the receipt
    warnings: list[str] = field(default_factory=list)  # weaker evidence, shown but not failing
    notes: list[str] = field(default_factory=list)  # context that is neither a problem nor a warning
    inner: str | None = None  # the flow id of this box's inner layer, if it has one


@dataclass
class Receipt:
    design: Design
    nodes: list[NodeReport]
    flow_runs: int
    cases: int
    seed: int
    created_at: str
    boundaries: Boundaries | None = None
    replay: Replay | None = None
    unexercised: list[tuple[str, str]] = field(default_factory=list)
    harness_ran: bool = False
    inner: list[Receipt] = field(default_factory=list)  # receipts of the inner layers of this design's boxes
    scenarios: list[dict[str, Any]] = field(default_factory=list)  # scenarios in the compiler, and how they ran

    def inner_steps(self) -> list[NodeReport]:
        out: list[NodeReport] = []
        for r in self.inner:
            out += [n for n in r.steps if n.verdict != UNDECLARED] + r.inner_steps()
        return out

    @property
    def passed(self) -> bool:
        return not any(n.verdict in FAILING for n in self.nodes)

    @property
    def steps(self) -> list[NodeReport]:
        return [n for n in self.nodes if n.node_id != self.design.flow]

    def headline(self) -> str:
        steps = [n for n in self.steps if n.verdict != UNDECLARED]
        if not self.passed:
            count = sum(len(n.problems) for n in self.nodes)
            first = next((n for n in self.nodes if n.problems), None)
            lead = ""
            if first is not None:
                name = _whole(self.design) if first.node_id == self.design.flow else first.label
                text = first.problems[0]
                lead = f" · {name}: {text if len(text) <= 140 else text[:137] + '…'}"
            more = f" (+{count - 1} more)" if count > 1 else ""
            return f"DOESN'T COMPILE{lead}{more}"
        tested = sum(n.verdict == TESTED for n in steps)
        unchecked = sum(n.verdict == UNCHECKED for n in steps)
        warn = sum(bool(n.warnings) for n in self.nodes)
        text = f"COMPILES · {tested} of {len(steps)} steps verified by rules"
        only = sum(n.verdict == TESTED and frame_only(n) for n in steps)
        if only:
            text += f" ({only} only by what they may change)"
        if unchecked:
            text += f", {unchecked} ran with no rule"
        inner = self.inner_steps()
        if inner:
            layers = len(self.inner) + sum(len(r.inner) for r in self.inner)
            text += (f" · inside {layers} box{'es' if layers > 1 else ''}: "
                     f"{sum(n.verdict == TESTED for n in inner)} of {len(inner)} inner steps verified by rules")
        if warn:
            text += f" · {warn} with warnings"
        return text


def build_receipt(
    design: Design,
    coverage: Coverage,
    conformance: Conformance,
    rule_results: list[RuleResult],
    cases: int,
    seed: int,
    boundaries: Boundaries | None = None,
    replay: Replay | None = None,
    unexercised: list[tuple[str, str]] | None = None,
    harness_ran: bool = True,
) -> Receipt:
    ids = [design.flow, *design.node_ids]
    extra = sorted(set(coverage.undeclared) | {n for n in conformance.node_runs if n not in design.node_ids})
    nodes = [_node(design, n, n in extra, coverage, conformance, rule_results) for n in [*ids, *extra]]
    by_id = {n.node_id: n for n in nodes}
    root = by_id[design.flow]

    for finding in boundaries.findings if boundaries else []:
        target = by_id.get(finding.box or design.flow) or root
        func = finding.path[-1] if finding.path else "?"
        if finding.kind == "io":
            target.problems.append(
                f"I/O outside any step: `{finding.call}` in `{func}` at {finding.location}. "
                "Move it into a step, or add a step for it to the design."
            )
        elif finding.kind == "nondeterminism":
            where = f"in step '{target.label}'" if finding.box else f"in `{func}`, between steps"
            target.problems.append(
                f"Nondeterministic call `{finding.call}` {where} at {finding.location}. Pass it in "
                "(a clock or ID source), or mark the step as nondeterministic."
            )
    for node_id, count in (replay.differing_nodes.items() if replay else []):
        target = by_id.get(node_id) or root
        detail = next((d for d in replay.differences if f"'{target.label}'" in d), "")
        target.problems.append(f"gave a different result when replayed with the same seed ({count} runs){': ' + detail if detail else ''}")
    for a, b in unexercised or []:
        target = by_id.get(b) or root
        label = design.edge_labels.get((design.local(a), design.local(b)))
        arrow = f"the '{label}' arrow from '{design.label(a)}'" if label else f"the arrow from '{design.label(a)}'"
        target.problems.append(f"{arrow} was never taken: no generated case reached this path. Extend the harness.")
    if harness_ran and conformance.flow_runs == 0 and design.is_layer:
        root.problems.append("this box never ran, so nothing in its inner layer was verified")
    elif harness_ran and conformance.flow_runs == 0:
        root.problems.append("the harness ran but never called the flow's entry point, so nothing was verified")
    if not harness_ran:
        root.problems.append("no harness, so nothing ran: only the static part of the compiler ran")

    for n in nodes:
        _verdict(n, design, conformance, harness_ran)
    return Receipt(
        design, nodes, conformance.flow_runs, cases, seed, datetime.now(UTC).isoformat(timespec="seconds"),
        boundaries=boundaries, replay=replay, unexercised=unexercised or [], harness_ran=harness_ran,
    )


def apply_decisions(receipts: dict[str, Receipt], findings: Any) -> None:
    """Put decision findings on the step they are about, in whichever layer it sits."""
    def report(node_id: str) -> NodeReport | None:
        for r in reversed(list(receipts.values())):  # innermost first: a layer's own root, so it rolls up
            for n in r.nodes:
                if n.node_id == node_id:
                    return n
        return None

    top = next(iter(receipts.values()))
    for node_id, problems in findings.undeclared.items():
        target = report(node_id) or top.nodes[0]
        target.problems += problems
    for node_id, questions in findings.open_.items():
        target = report(node_id) or top.nodes[0]
        for q in questions:
            target.problems.append(f"open question: {q.topic}?" + (f" (options: {'; '.join(q.options)})" if q.options else "")
                                   + " Answer it (`esp questions`, or in the studio) before building.")
    for node_id, assumed in findings.assumed.items():
        target = report(node_id) or top.nodes[0]
        target.warnings += [f"the agent assumed this (you never said it): {d.text()}. Keep it or change it." for d in assumed]
    for r in receipts.values():
        for n in r.nodes:
            _verdict_again(n)


def roll_up(outer: Receipt, inner: Receipt, varies_because: list[str] | None = None) -> None:
    """A box passes only if its inner layer passes; its notes say what is inside."""
    from espalier.layers import describe_origins  # local import: layers imports boundaries only

    box = next((n for n in outer.nodes if n.node_id == inner.design.flow), None)
    if box is None:
        return
    box.inner = inner.design.flow
    outer.inner.append(inner)
    box.notes.append(f"inner layer ({describe_origins(inner.design)}): {inner.headline()}")
    if varies_because:
        box.notes.append(f"may vary for the same input, because inner steps may: {', '.join(varies_because)}")
    if not inner.passed:
        count = sum(len(n.problems) for n in inner.nodes)
        first = next(n for n in inner.nodes if n.problems)
        name = "the layer as a whole" if first.node_id == inner.design.flow else f"'{first.label}'"
        box.problems.append(f"inside, {count} problem{'s' if count > 1 else ''} in its inner layer; first, in {name}: {first.problems[0]}")
    warned = [n for n in inner.nodes if n.warnings]
    if warned:
        box.warnings.append(f"inside, {sum(len(n.warnings) for n in warned)} warning(s) in its inner layer "
                            f"(e.g. {warned[0].label}: {warned[0].warnings[0]})")
    _verdict_again(box)


def _verdict_again(n: NodeReport) -> None:
    if n.problems and n.verdict not in (UNDECLARED, NOT_ANNOTATED, NOT_RUN):
        n.verdict = FAILED


def _node(design: Design, node_id: str, undeclared: bool, coverage: Coverage, conformance: Conformance,
          rule_results: list[RuleResult]) -> NodeReport:
    written = {_norm(t): t for t in design.rules_for(node_id)} if not undeclared else {}
    mine = [r for r in rule_results if r.rule.node_id == node_id]
    report = NodeReport(
        node_id=node_id,
        label=design.label(node_id) if not undeclared else node_id.removeprefix(design.flow + "."),
        verdict=UNDECLARED if undeclared else NOT_RUN,
        location=coverage.locations.get(node_id, []),
        runs=conformance.flow_runs if node_id == design.flow else conformance.node_runs.get(node_id, 0),
        rules=[r for r in mine if _norm(r.rule.description) in written or not design.rules],
        orphan_rules=[r for r in mine if design.rules and _norm(r.rule.description) not in written],
    )
    implemented = {_norm(r.rule.description) for r in mine}
    report.rules_not_implemented = [t for k, t in written.items() if k not in implemented]
    if undeclared:
        report.problems.append("runs in the code as a step, but it is not in the design. Add it to the design or remove it from the code.")
    if node_id in coverage.missing:
        report.problems.append(f'no code is annotated @node("{node_id}")')
    if node_id in coverage.duplicated:
        report.problems.append(f"annotated in more than one place: {', '.join(report.location)}")
    count = conformance.violation_counts.get(node_id, 0)
    for i, msg in enumerate(conformance.violations.get(node_id, [])):
        last = i == len(conformance.violations[node_id]) - 1
        more = f" (and {count - i - 1} more runs like this)" if last and count > i + 1 else ""
        report.problems.append(f"flow: {msg}{more}")
    unlabeled = conformance.unlabeled_decisions.get(node_id)
    if unlabeled:
        names = ", ".join(f"'{design.label(design.qualify(b))}'" for b in unlabeled)
        report.problems.append(
            f"is a decision, but its arrows to {names} have no labels, so the code cannot say which one it takes. "
            f"Label its arrows first (`esp label {design.local(node_id)} TO LABEL`), then call choose(...) with the label."
        )
    unreported = conformance.unreported_decisions.get(node_id, 0)
    if unreported:
        labels = sorted({x for (a, _), l in design.edge_labels.items() if design.qualify(a) == node_id for x in edge_label_set(l)})
        report.problems.append(
            f"is a decision but never says which arrow it took ({unreported} runs), so routing is unchecked. "
            f"Call choose(...) with one of: {', '.join(repr(l) for l in labels)}."
        )
    report.problems += [f"rule not implemented yet: “{t}” (no @rule definition for it)" for t in report.rules_not_implemented]
    for r in report.rules:
        stats = _rule_stats(r)
        if r.failed:
            examples = "; ".join(r.examples)
            report.problems.append(f"rule “{r.rule.description}” broke in {r.failed} of {r.checked} runs ({stats}). e.g. {examples}")
        elif r.checked == 0 and report.runs:
            report.problems.append(
                f"rule “{r.rule.description}” never applied: none of the {report.runs} runs were a case it is about. "
                "Extend the harness so it reaches this case."
            )
        elif r.sensitivity == "insensitive" and not r.probes:
            report.warnings.append(
                f"rule “{r.rule.description}” never looks at the run (its inputs, output, the flow or the test world), "
                "so it cannot fail as written."
            )
        elif r.sensitivity == "insensitive":
            what = " and ".join(x for x in ("inputs", "outputs") if x.rstrip("s") in {y.rstrip("s") for y in r.reads}) or "outputs"
            report.warnings.append(
                f"rule “{r.rule.description}” never failed, even when its runs were given {r.probes} wrong {what} "
                "(taken from other runs, or slightly changed). Either the generated cases never get near what it "
                "guards (e.g. a limit is never approached), or it cannot fail as written."
            )
        elif r.sensitivity == "world-only":
            report.notes.append(
                f"rule “{r.rule.description}” checks the test world or the whole run rather than this step's data, "
                "so the wrong-output probe does not apply to it. Make sure the harness reaches the case it guards."
            )
    for r in report.orphan_rules:
        report.warnings.append(f"check “{r.rule.description}” is not a rule in the design, so it is not counted as evidence")
    return report


def _verdict(n: NodeReport, design: Design, conformance: Conformance, harness_ran: bool) -> None:
    if n.verdict == UNDECLARED:
        return
    if any(p.startswith("no code is annotated") for p in n.problems):
        n.verdict = NOT_ANNOTATED
    elif n.problems:
        n.verdict = FAILED
    elif n.runs == 0:
        n.verdict = NOT_RUN
        if harness_ran and conformance.flow_runs:
            n.problems.append(f"never ran in {conformance.flow_runs} flow runs: no generated case reached this step")
    elif any(r.checked for r in n.rules):
        n.verdict = TESTED
    else:
        n.verdict = UNCHECKED


def _rule_stats(r: RuleResult) -> str:
    parts = [f"held in {r.checked - r.failed} of {r.checked} runs"]
    if r.not_applicable:
        parts.append(f"{r.not_applicable} not applicable")
    if r.failed_runs_checked:
        parts.append(f"incl. {r.failed_runs_checked} where the step raised")
    return ", ".join(parts)


def _norm(text: str) -> str:
    return " ".join(text.lower().split()).rstrip(".")


# --- Rendering ----------------------------------------------------------------------


def status_diagram(receipt: Receipt) -> str:
    """The user's flowchart, recolored by verdict, with undeclared steps added."""
    lines = [line for line in receipt.design.source.splitlines()
             if not line.strip().startswith(("classDef", "class ", "%%"))]
    flow = receipt.design.flow
    for report in receipt.nodes:
        if report.verdict == UNDECLARED:
            lines.append(f'    {_local(report.node_id, flow)}["⚠ {report.label} (not in design)"]')
    for verdict, style in STYLE.items():
        lines.append(f"    classDef {_cls(verdict)} {style}")
    for report in receipt.steps:
        lines.append(f"    class {_local(report.node_id, flow)} {_cls(report.verdict)}")
    return "\n".join(lines)


def _cls(verdict: str) -> str:
    return verdict.replace(" ", "_")


def _local(node_id: str, flow: str) -> str:
    return node_id.removeprefix(flow + ".").replace(".", "_")


def render_markdown(receipt: Receipt) -> str:
    out = [
        f"# {'Inner layer' if receipt.design.is_layer else 'Receipt'}: `{receipt.design.flow}`",
        "",
        f"**{receipt.headline()}** · {receipt.flow_runs} flow runs from {receipt.cases} generated cases "
        f"(seed {receipt.seed}) · {receipt.created_at}",
        "",
        "```mermaid",
        status_diagram(receipt),
        "```",
        "",
        "| Step | Verdict | Runs | Evidence | Code |",
        "|---|---|---|---|---|",
    ]
    for n in receipt.nodes:
        name = f"({_whole(receipt.design).lower()})" if n.node_id == receipt.design.flow else n.label
        out.append(f"| {name} | {n.verdict} | {n.runs} | {_evidence(n)} | {', '.join(n.location) or '—'} |")
    out += ["", "Verdicts: " + "; ".join(f"*{v}*: {m}" for v, m in MEANING.items()) + "."]
    flagged = [n for n in receipt.nodes if n.problems or n.warnings or n.notes]
    if flagged:
        out += ["", "## Problems and warnings", ""]
        for n in flagged:
            name = _whole(receipt.design) if n.node_id == receipt.design.flow else n.label
            out.append(f"### {name} — {n.verdict}")
            out += [f"- ✗ {p}" for p in n.problems]
            out += [f"- ⚠ {w}" for w in n.warnings]
            out += [f"- ℹ {x}" for x in n.notes]
            out.append("")
    if receipt.scenarios:
        out += ["", "## Scenarios in the compiler", ""] + [
            f"- {'✓' if r['status'] == 'passed' else '✗'} {r['name']} ({r['status']}{': ' + r['message'] if r['message'] else ''})"
            for r in receipt.scenarios]
    out += ["", "## Coverage of the design", ""] + coverage_lines(receipt)
    out += ["", "## What this receipt does not cover", ""] + [f"- {line}" for line in LIMITS]
    return "\n".join(out) + "\n"


LIMITS = [
    "The compiler verifies only what a rule states. A step with *no rule* ran in the right order, but nothing says what it must do.",
    "Runs come from generated cases with fake external services, not production traffic.",
    "*Verified* means no counterexample was found in these runs. It is evidence, not proof: a case the harness "
    "never generates is never covered.",
    "The static part of the compiler follows calls it can resolve by name; anything listed as unresolved is not covered.",
]


def coverage_lines(receipt: Receipt) -> list[str]:
    out = []
    if receipt.boundaries is not None:
        b = receipt.boundaries
        out.append(f"- **Boundaries** (static, from {', '.join(b.entry) or 'no flow entry found'}): "
                   f"{b.functions_walked} functions walked; {len(b.of_kind('io'))} I/O calls outside a step, "
                   f"{len(b.of_kind('nondeterminism'))} nondeterministic calls outside a marked step.")
        unresolved = b.of_kind("unresolved")
        if unresolved:
            out.append(f"- **Calls the compiler could not follow** ({len(unresolved)}); what they do is not covered:")
            out += [f"  - `{f.call}` at {f.location}" for f in unresolved[:6]]
            if len(unresolved) > 6:
                out.append(f"  - … {len(unresolved) - 6} more")
    if receipt.replay is not None:
        r = receipt.replay
        verdict = "same results" if r.passed else "DIFFERENT results"
        out.append(f"- **Replay**: {r.runs_compared} of {r.runs_compared + r.not_compared} runs re-run in a separate process with seed "
                   f"{receipt.seed}: {verdict}." + (f" Outputs not compared for steps marked nondeterministic: "
                   f"{', '.join(receipt.design.label(n) for n in r.skipped_nodes)}." if r.skipped_nodes else ""))
        out += [f"  - {d}" for d in r.differences]
        if r.diverged_at:
            out.append(f"  - A step marked nondeterministic gave a different result at {r.diverged_at}; the "
                       f"{r.not_compared} runs after it could not be compared. To compare more, make that step "
                       "deterministic (pass in its clock, IDs or randomness).")
    if receipt.flow_runs == 0:
        out.append("- **Arrows**: nothing ran, so no arrow was exercised.")
    elif receipt.unexercised:
        out.append(f"- **Arrows no run took** ({len(receipt.unexercised)}): designed but untested paths.")
        out += [f"  - {receipt.design.label(a)} → {receipt.design.label(b)}" for a, b in receipt.unexercised]
    else:
        out.append("- **Arrows**: every arrow in the design was taken by at least one run.")
    return out


def _evidence(n: NodeReport) -> str:
    if not n.rules:
        return "no rules: order only" if n.runs else "—"
    return "<br>".join(f"{'✗' if r.failed else '✓'} {r.rule.description} ({_rule_stats(r)})" for r in n.rules)


def frame_only(n: NodeReport) -> bool:
    """Verified only by its `%% writes` line: what it may change, not the values it writes."""
    from espalier.design import FRAME_PREFIX
    return bool(n.rules) and all(r.rule.description.startswith(FRAME_PREFIX) for r in n.rules)


def gate_unchecked_writes(receipt: Receipt, writes: dict[str, list[str]], skip: set[str]) -> None:
    """A box that changes state (through a parameter, self, or module state) must have a rule saying what
    must hold after it. Otherwise "it compiles" would pass a box whose effects nobody checks.
    ``skip``: boxes with an inner layer (their rules live there) and boxes the design marks unchecked."""
    for n in receipt.nodes:
        if n.node_id in skip or n.node_id == receipt.design.flow:
            continue
        changed = writes.get(n.node_id)
        if not changed:
            continue
        if n.verdict == TESTED and frame_only(n):
            n.problems.append(
                f"changes {', '.join(sorted({w.split('  ', 1)[-1] for w in changed}))} and only its %% writes line checks "
                "it: that says where it may write, not what. Add a rule saying what values it must write, and when.")
            n.verdict = FAILED
            continue
        if n.verdict != UNCHECKED:
            continue
        what = ", ".join(sorted({w.split("  ", 1)[-1] for w in changed}))
        local = receipt.design.local(n.node_id)
        n.problems.append(
            f"changes {what} but no rule says what must hold after it. Add a rule to this box (what it must write, "
            f"and when), or accept it unchecked on purpose with `%% unchecked: {local}` in the design.")
        n.verdict = FAILED


def apply_scenarios(receipts: dict[str, Receipt], results: list[dict[str, Any]]) -> None:
    """Scenarios in the compiler: each one counts against the box it is about (its @box tag, else the
    first box of the flow it ran through). A scenario that doesn't pass fails that box, so the build fails."""
    flow_receipt = next(r for r in receipts.values() if not r.design.is_layer)
    flow_receipt.scenarios = results
    for result in results:
        target = None
        for tag in result.get("tags", []):
            if tag.startswith("box:"):
                ref = tag.split(":", 1)[1]
                for r in receipts.values():
                    target = next((n for n in r.nodes if n.node_id in (ref, f"{r.design.flow}.{ref}")), None) or target
        target = target or next(n for n in flow_receipt.nodes if n.node_id == flow_receipt.design.flow)
        if result["status"] == "passed":
            target.notes.append(f"scenario “{result['name']}” passed")
        else:
            target.problems.append(f"scenario “{result['name']}” {result['status']}: {result['message']}")
            target.verdict = FAILED


def render_json(receipt: Receipt) -> dict[str, Any]:
    """A machine-readable summary: each step's verdict and every problem as one line."""
    counts: dict[str, int] = {}
    for n in receipt.steps:
        counts[n.verdict] = counts.get(n.verdict, 0) + 1
    design = receipt.design
    return {
        "layer": design.is_layer,
        "origins": {n: design.step_origin(n) for n in design.labels},
        "decisions": [{"step": d.step, "topic": d.topic, "choice": d.choice, "origin": d.origin, "options": d.options}
                      for d in design.decisions],
        "flow": receipt.design.flow, "passed": receipt.passed, "counts": counts, "created_at": receipt.created_at,
        "summary": receipt.headline(), "flow_runs": receipt.flow_runs,
        "nodes": [_node_json(n) for n in receipt.nodes],
        "problems": [f"{_name(receipt, n)}: {p}" for n in receipt.nodes for p in n.problems],
        "warnings": [f"{_name(receipt, n)}: {w}" for n in receipt.nodes for w in n.warnings],
        "unexercised": [[a, b] for a, b in receipt.unexercised],
        "scenarios": [{k: r[k] for k in ("id", "name", "status", "message", "touched", "ms")} for r in receipt.scenarios],
        "coverage": coverage_lines(receipt),
        "replay": None if receipt.replay is None else {
            "compared": receipt.replay.runs_compared, "not_compared": receipt.replay.not_compared,
            "diverged_at": receipt.replay.diverged_at, "differences": receipt.replay.differences,
        },
        "boundaries": None if receipt.boundaries is None else {
            "entry": receipt.boundaries.entry,
            "unresolved": [f"{f.call} at {f.location}" for f in receipt.boundaries.of_kind("unresolved")],
        },
    }


def _name(receipt: Receipt, n: NodeReport) -> str:
    return _whole(receipt.design) if n.node_id == receipt.design.flow else f"{n.label} ({n.node_id})"


def _whole(design: Design) -> str:
    return "Whole box" if design.is_layer else "Whole flow"


def _node_json(n: NodeReport) -> dict[str, Any]:
    return {
        "id": n.node_id, "label": n.label, "verdict": n.verdict, "meaning": MEANING.get(n.verdict, ""),
        "runs": n.runs, "location": n.location, "problems": n.problems, "warnings": n.warnings, "notes": n.notes,
        "rules": [
            {"text": r.rule.description, "checked": r.checked, "failed": r.failed, "examples": r.examples,
             "example_spans": r.example_spans, "not_applicable": r.not_applicable,
             "failed_runs_checked": r.failed_runs_checked, "sensitivity": r.sensitivity, "reads": r.reads,
             "stats": _rule_stats(r)}
            for r in n.rules
        ],
        "rules_not_implemented": n.rules_not_implemented, "inner": n.inner,
    }


def render_html(receipt: Receipt, spans: list[Span], parent: str | None = None,
                children: dict[str, str] | None = None) -> str:
    """A single-page viewer: the status diagram, and each step's evidence and runs on click.

    ``parent`` links back to the outer layer's page; ``children`` maps a box to its inner layer's page."""
    hide = set(receipt.design.directive_list("hide"))
    flow = receipt.design.flow
    nodes = {}
    for n in receipt.nodes:
        key = "__flow__" if n.node_id == flow else _local(n.node_id, flow)
        entry = _node_json(n)
        flagged = [sid for r in n.rules for sid in r.example_spans]
        entry["samples"] = _samples(spans, n.node_id, flagged, hide)
        local = receipt.design.local(n.node_id)
        entry["origin"] = receipt.design.step_origin(local) if local in receipt.design.labels else ""
        entry["decisions"] = [{"topic": d.topic, "choice": d.choice, "origin": d.origin}
                              for d in receipt.design.decisions_for(None if n.node_id == flow else local)]
        entry["inner_href"] = (children or {}).get(local)
        nodes[key] = entry
    data = {
        "nodes": nodes, "passed": receipt.passed, "flow": flow, "headline": receipt.headline(),
        "summary": f"{receipt.flow_runs} flow runs · {receipt.cases} generated cases · seed {receipt.seed} · {receipt.created_at}",
        "meaning": MEANING, "coverage": coverage_lines(receipt), "limits": LIMITS,
        "parent": parent, "layer": receipt.design.is_layer,
    }
    return _HTML.replace("__DIAGRAM__", html.escape(status_diagram(receipt))).replace(
        "__DATA__", json.dumps(data, default=str).replace("</", "<\\/")
    )


def _samples(spans: list[Span], node_id: str, flagged: list[int], hide: set[str], limit: int = 5) -> list[dict[str, Any]]:
    """Recorded runs of a step: every counterexample run first, then the first few others."""
    mine = [s for s in spans if s.node_id == node_id]
    picked = [s for s in mine if s.span_id in flagged] + [s for s in mine if s.span_id not in flagged][:limit]
    return [
        {
            "span": s.span_id, "flagged": s.span_id in flagged, "duration_ms": round(s.duration_s * 1000, 2),
            "inputs": {k: compact(v, hide=hide) for k, v in s.inputs.items()},
            "output": compact(s.output, hide=hide), "error": s.error, "branch": s.branch,
        }
        for s in picked
    ]


def _opaque(value: Any) -> bool:
    """Values that say nothing about behavior: random generators, functions, modules, classes."""
    return isinstance(value, (random.Random, types.ModuleType, type)) or (
        callable(value) and isinstance(value, (types.FunctionType, types.BuiltinFunctionType, types.MethodType, functools.partial))
    )


def compact(value: Any, depth: int = 0, full: bool = False, hide: set[str] | frozenset[str] = frozenset()) -> Any:
    """A JSON-friendly view of a recorded value for people to read.

    Nothing is dropped except fields the design lists in ``%% hide:``. Long lists and strings
    are shortened unless ``full=True`` (used to compare recordings).
    """
    if _opaque(value):
        return f"<{type(value).__name__}>"
    if hasattr(value, "model_dump"):
        try:
            value = value.model_dump(mode="json")
        except Exception:  # noqa: BLE001 — odd models fall back to repr
            return repr(value) if full else repr(value)[:200]
    elif is_dataclass(value) and not isinstance(value, type):
        value = {f.name: getattr(value, f.name) for f in fields(value)}
    elif hasattr(value, "__dict__") and not callable(value) and not isinstance(value, type):
        value = {k: v for k, v in vars(value).items() if not k.startswith("_")} | {"__type__": type(value).__name__}
    if depth > 6 and not full:
        return "…"
    if isinstance(value, dict):
        return {str(k): compact(v, depth + 1, full, hide) for k, v in value.items()
                if full or (k not in hide and not _opaque(v))}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=repr) if isinstance(value, (set, frozenset)) else list(value)
        if full:
            return [compact(v, depth + 1, full, hide) for v in items]
        shown = [compact(v, depth + 1, full, hide) for v in items[:20]]
        return shown + [f"… {len(items) - 20} more"] if len(items) > 20 else shown
    if isinstance(value, str):
        return value if full or len(value) <= 300 else value[:300] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return repr(value) if full else repr(value)[:200]


_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Espalier receipt</title>
<style>
:root{--bg:#fafafa;--fg:#1a1a1a;--muted:#666;--card:#fff;--line:#ddd;--bad:#c0392b;--good:#1e8449;--warn:#b9770e}
@media (prefers-color-scheme:dark){:root{--bg:#161616;--fg:#eee;--muted:#aaa;--card:#202020;--line:#333}}
body{margin:0;font:14px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{padding:14px 20px;border-bottom:1px solid var(--line)}
h1{font-size:18px;margin:0} h2{font-size:16px} h3{font-size:14px;margin:14px 0 4px} .muted{color:var(--muted)} .pass{color:var(--good)} .fail{color:var(--bad)}
main{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:16px;padding:16px 20px}
@media (max-width:900px){main{grid-template-columns:1fr;padding:12px 16px}}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;overflow:auto;margin-bottom:16px}
.mermaid svg{max-width:100%} .node{cursor:pointer}
pre{white-space:pre-wrap;word-break:break-word;background:var(--bg);padding:8px;border-radius:6px;font-size:12px;margin:4px 0}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;border:1px solid var(--line);font-size:12px}
ul{padding-left:18px;margin:4px 0} .bad{color:var(--bad)} .warn{color:var(--warn)} details{margin:4px 0}
details.flag>summary{color:var(--bad);font-weight:600} dl{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:13px;margin:0} dt{font-weight:600}
</style></head><body>
<header><div id="up" class="small"></div><h1><span id="kind">Receipt</span>: <code id="flow"></code></h1><div id="headline" style="font-weight:600;margin-top:2px"></div><div class="muted" id="summary"></div></header>
<main>
<div>
<section class="card"><div class="muted">Click a step for its evidence and recorded runs.</div><pre class="mermaid" style="background:none">__DIAGRAM__</pre></section>
<section class="card"><h2 style="margin-top:0">What the verdicts mean</h2><dl id="legend"></dl>
<h2>Coverage of the design</h2><ul id="coverage"></ul><h2>What this receipt does not cover</h2><ul id="limits"></ul></section>
</div>
<section class="card" id="detail"><div class="muted">No step selected.</div></section>
</main>
<script>const DATA = __DATA__;</script>
<script src="https://cdn.jsdelivr.net/npm/mermaid@10.9.1/dist/mermaid.min.js"></script>
<script>
const esc = s => String(s ?? "").replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
const md = s => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>");
document.getElementById("flow").textContent = DATA.flow;
if(DATA.layer) document.getElementById("kind").textContent = "Inner layer";
if(DATA.parent) document.getElementById("up").innerHTML = `<a href="${esc(DATA.parent)}">↑ outer layer</a>`;
const ORIGIN = {stated:"stated by you", filled:"filled by the agent", assumed:"assumed by the agent (a guess about behavior)", open:"open question"};
const h = document.getElementById("headline"); h.textContent = DATA.headline; h.className = DATA.passed ? "pass" : "fail";
document.getElementById("summary").textContent = DATA.summary;
document.getElementById("legend").innerHTML = Object.entries(DATA.meaning).map(([k,v])=>`<dt>${esc(k)}</dt><dd style="margin:0">${esc(v)}</dd>`).join("");
document.getElementById("coverage").innerHTML = DATA.coverage.map(l=>`<li>${md(l.replace(/^\\s*- /,"")).replace(/\\*\\*(.+?)\\*\\*/g,"<b>$1</b>")}</li>`).join("");
document.getElementById("limits").innerHTML = DATA.limits.map(l=>`<li>${md(l).replace(/\\*(.+?)\\*/g,"<i>$1</i>")}</li>`).join("");
function run(s){ return `<details id="span-${s.span}" class="${s.flagged?"flag":""}" ${s.flagged?"open":""}><summary>${s.flagged?"counterexample · ":""}run ${s.span} · ${s.duration_ms} ms${s.branch?` · chose “${esc(s.branch)}”`:""}${s.error?" · raised":""}</summary>
  <b>inputs</b><pre>${esc(JSON.stringify(s.inputs,null,1))}</pre><b>output</b><pre>${esc(JSON.stringify(s.output,null,1))}</pre>${s.error?`<b>error</b><pre>${esc(s.error)}</pre>`:""}</details>`; }
function show(key){
  const n = DATA.nodes[key]; if(!n) return;
  let h = `<h2 style="margin-top:0">${esc(key==="__flow__"?"Whole flow":n.label)} <span class="badge">${esc(n.verdict)}</span></h2>
  <div class="muted">${esc(n.meaning)}</div><div class="muted small"><code>${esc(n.id)}</code> · ${n.runs} runs · ${esc(n.location.join(", ") || "no code annotated")}${n.origin?` · ${esc(ORIGIN[n.origin]||n.origin)}`:""}</div>`;
  if(n.inner_href) h += `<p><a href="${esc(n.inner_href)}"><b>Open its inner layer ↓</b></a> <span class="muted">how the agent filled in this box</span></p>`;
  if(n.decisions.length) h += `<h3>Decisions</h3><ul>${n.decisions.map(d=>`<li>${esc(d.topic)} = <b>${esc(d.choice||"?")}</b> <span class="muted">(${esc(ORIGIN[d.origin]||d.origin)})</span></li>`).join("")}</ul>`;
  if(n.problems.length) h += `<h3 class="bad">Problems</h3><ul class="bad">${n.problems.map(p=>`<li>${md(p)}</li>`).join("")}</ul>`;
  if(n.warnings.length) h += `<h3 class="warn">Warnings</h3><ul class="warn">${n.warnings.map(p=>`<li>${md(p)}</li>`).join("")}</ul>`;
  if(n.notes.length) h += `<h3>Notes</h3><ul class="muted">${n.notes.map(p=>`<li>${md(p)}</li>`).join("")}</ul>`;
  h += `<h3>Rules</h3>` + (n.rules.length ? `<ul>${n.rules.map(r=>`<li>${r.failed?"✗":"✓"} ${esc(r.text)} <span class="muted">(${esc(r.stats)})</span>${r.example_spans.length?` · <a href="#span-${r.example_spans[0]}">see failing run</a>`:""}</li>`).join("")}</ul>`
       : `<p class="muted">No rules: only the order of steps is checked here.</p>`);
  if(n.samples.length) h += `<h3>Recorded runs</h3>` + n.samples.map(run).join("");
  document.getElementById("detail").innerHTML = h;
}
function openFromHash(){
  const byNode = location.hash.match(/^#node-(.+)$/);  // the studio links a box straight to its evidence
  if(byNode){ const id = decodeURIComponent(byNode[1]); const key = Object.keys(DATA.nodes).find(k => k === id || k.endsWith("." + id) || DATA.nodes[k].id === id);
    if(key){ show(key); return true; } }
  const m = location.hash.match(/^#span-(\\d+)$/); if(!m) return false;
  const span = Number(m[1]);
  const key = Object.keys(DATA.nodes).find(k => DATA.nodes[k].samples.some(s => s.span === span));
  if(!key) return false;
  show(key);
  const el = document.getElementById(`span-${span}`);
  if(el){ el.open = true; el.scrollIntoView({block:"center"}); el.style.outline = "2px solid var(--bad)"; }
  return true;
}
window.addEventListener("hashchange", openFromHash);
if(!openFromHash()) show("__flow__");
if(window.mermaid){  // the evidence above works even if the diagram library could not load
mermaid.initialize({startOnLoad:false, securityLevel:"strict", theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "default"});
mermaid.run().then(()=>{
  document.querySelectorAll(".mermaid .node").forEach(el=>{
    const m = el.id.match(/flowchart-(.+)-\\d+$/); if(!m) return;
    el.addEventListener("click", ()=>show(m[1]));
  });
});
}
</script></body></html>
"""
