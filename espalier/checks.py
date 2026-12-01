"""The three checks: annotation coverage, flow conformance, and behavior rules."""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any

from espalier.annotate import Span
from espalier.design import Design, edge_label_set
from espalier.rules import NOT_APPLICABLE, Rule, RunContext

MAX_EXAMPLES = 3


# --- Coverage: is every design node annotated exactly once in the code? -------------


@dataclass
class Coverage:
    locations: dict[str, list[str]] = field(default_factory=dict)  # node_id -> ["file:line"]
    missing: list[str] = field(default_factory=list)
    duplicated: list[str] = field(default_factory=list)
    undeclared: list[str] = field(default_factory=list)  # annotated in code, absent in design


def check_coverage(design: Design, code_root: Path, owned: tuple[str, ...] = ()) -> Coverage:
    """Scan Python files for ``node("...")`` annotations and compare with the design.

    ``owned`` lists boxes that have an inner layer: annotations under them belong to that layer."""
    found: dict[str, list[str]] = defaultdict(list)
    for path in sorted(code_root.rglob("*.py")):
        if any(part.startswith(".") or part in {"__pycache__", "node_modules"} for part in path.parts):
            continue
        for node_id, line in _annotations_in(path):
            found[node_id].append(f"{path.relative_to(code_root)}:{line}")

    declared = set([design.flow, *design.node_ids])
    in_flow = {n for n in found if (n == design.flow or n.startswith(design.flow + "."))
               and not any(n.startswith(o + ".") for o in owned)}
    return Coverage(
        locations={n: found[n] for n in declared | in_flow if n in found},
        missing=sorted(declared - set(found)),
        duplicated=sorted(n for n in declared if len(found.get(n, [])) > 1),
        undeclared=sorted(in_flow - declared),
    )


def _annotations_in(path: Path) -> list[tuple[str, int]]:
    try:
        tree = ast.parse(path.read_text(), filename=str(path))
    except SyntaxError:
        return []
    results: list[tuple[str, int]] = []
    for item in ast.walk(tree):
        if not isinstance(item, ast.Call) or not item.args:
            continue
        func = item.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        first = item.args[0]
        if name == "node" and isinstance(first, ast.Constant) and isinstance(first.value, str):
            results.append((first.value, item.lineno))
    return results


# --- Conformance: does every recorded run follow the arrows in the design? -----------


@dataclass
class Conformance:
    flow_runs: int = 0
    node_runs: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    edges_seen: set[tuple[str, str]] = field(default_factory=set)
    violations: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    violation_counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    unreported_decisions: dict[str, int] = field(default_factory=lambda: defaultdict(int))  # decision ran, no choose()
    chosen: set[tuple[str, str]] = field(default_factory=set)  # (decision node id, label) chosen at least once
    unfinished_runs: int = 0  # runs that returned without reaching an ending step
    unlabeled_decisions: dict[str, list[str]] = field(default_factory=dict)  # decision -> arrows without labels

    def add(self, node_id: str, message: str) -> None:
        self.violation_counts[node_id] += 1
        if len(self.violations[node_id]) < MAX_EXAMPLES:
            self.violations[node_id].append(message)


def check_conformance(design: Design, spans: list[Span], owned: tuple[str, ...] = ()) -> Conformance:
    """Compare each recorded flow run with the design's arrows.

    For an inner layer, a "run" is one run of the box it details, and its steps are that box's children.
    ``owned`` lists boxes with an inner layer: their inner steps are checked by that layer, not here."""
    result = Conformance()
    by_id = {s.span_id: s for s in spans}
    children: dict[int, list[Span]] = defaultdict(list)
    for span in spans:
        if span.parent_id is not None:
            children[span.parent_id].append(span)

    declared = set(design.node_ids)
    for span in spans:
        if span.node_id == design.flow:
            continue
        if span.node_id in declared and _flow_root(span, by_id, design.flow) is None:
            result.add(span.node_id, f"ran outside the '{design.flow}' flow (span {span.span_id})")

    endings = {design.qualify(n) for n in design.labels if not any(a == n for a, _ in design.edges)}
    for root in (s for s in spans if s.node_id == design.flow):
        result.flow_runs += 1
        steps = [s for s in children[root.span_id] if not any(s.node_id.startswith(o + ".") for o in owned)]
        _check_run(design, root, steps, declared, result)
        may_stop = set(design.directive_list("can-stop-after"))  # e.g. "start": it may return before any step
        last = design.local(steps[-1].node_id) if steps else "start"
        if endings and root.error is None and not any(s.node_id in endings for s in steps) and last not in may_stop:
            result.unfinished_runs += 1
            names = ", ".join(sorted(design.label(n) for n in endings))
            result.add(design.flow, f"run {root.span_id}: returned without reaching an ending step ({names}); "
                                    f"it stopped after {', '.join(design.label(s.node_id) for s in steps[-2:]) or 'no steps'}")
    return result


def _flow_root(span: Span, by_id: dict[int, Span], flow: str) -> Span | None:
    current: Span | None = span
    while current is not None:
        if current.node_id == flow:
            return current
        current = by_id.get(current.parent_id) if current.parent_id is not None else None
    return None


def _check_run(design: Design, root: Span, steps: list[Span], declared: set[str], result: Conformance) -> None:
    ran: dict[str, list[Span]] = defaultdict(list)
    for step in steps:
        ran[step.node_id].append(step)
        result.node_runs[step.node_id] += 1
        if step.node_id not in declared:
            result.add(step.node_id, f"run {root.span_id}: step is not in the design")

    for step in steps:
        if step.node_id not in declared:
            continue
        _check_choice(design, root, step, result)
        preds = design.predecessors(step.node_id)
        if not preds:
            continue
        ran_preds = [p for p in preds if p in ran]
        if not ran_preds:
            names = ", ".join(sorted(design.label(p) for p in preds))
            result.add(step.node_id, f"run {root.span_id}: ran without any step before it ({names})")
            continue
        # The run reached this step along one arrow: the one from the predecessor that finished most recently
        # before it started. Only that arrow is judged, so a box several decisions lead into (a merge) is not
        # blamed on decisions that ran earlier and chose to go on.
        before = [(pred, s) for pred in ran_preds for s in ran[pred] if s.end_seq is not None and s.end_seq < step.start_seq]
        if not before:
            result.add(step.node_id, f"run {root.span_id}: started before '{design.label(ran_preds[0])}' finished")
            continue
        pred, came = max(before, key=lambda ps: ps[1].end_seq)
        result.edges_seen.add((pred, step.node_id))
        labels = edge_label_set(design.edge_labels.get((design.local(pred), design.local(step.node_id))))
        if labels and came.branch is not None and came.branch not in labels:
            result.add(step.node_id, f"run {root.span_id}: took the '{' or '.join(sorted(labels))}' arrow after "
                                     f"'{design.label(pred)}' chose '{came.branch}'")


def _check_choice(design: Design, root: Span, step: Span, result: Conformance) -> None:
    """A decision with labeled arrows must say which one it takes, and it must be one of them."""
    local = design.local(step.node_id)
    labels = {x for e in design.edges if e[0] == local for x in edge_label_set(design.edge_labels.get(e))}
    is_decision = design.shapes.get(local) == "{" or len(labels) >= 2
    if not is_decision or step.error is not None:
        return
    unlabeled = [b for a, b in design.edges if a == local and (a, b) not in design.edge_labels]
    if unlabeled:
        result.unlabeled_decisions[step.node_id] = sorted(unlabeled)
    if step.branch is None:
        if labels:
            result.unreported_decisions[step.node_id] += 1
        return
    result.chosen.add((step.node_id, step.branch))
    if step.branch not in labels:
        result.add(step.node_id, f"run {root.span_id}: chose '{step.branch}', which is not one of its arrows "
                                 f"({', '.join(sorted(labels)) or 'none are labeled'})")


# --- Rules: does every recorded run of a node satisfy its behavior rules? ------------


@dataclass
class RuleResult:
    rule: Rule
    checked: int = 0  # runs the rule applied to
    failed: int = 0
    examples: list[str] = field(default_factory=list)
    example_spans: list[int] = field(default_factory=list)  # span id of each example
    errors: int = 0  # the rule itself raised
    not_applicable: int = 0  # runs the rule said were not its case
    failed_runs_checked: int = 0  # how many applied runs were runs where the step raised
    sensitivity: str = ""  # "" not probed, "sensitive", "insensitive", or "world-only"
    probes: int = 0
    reads: list[str] = field(default_factory=list)  # which parts of the run the rule looked at


def check_rules(rules: list[Rule], spans: list[Span], design: Design, world: Any) -> list[RuleResult]:
    """Evaluate every rule against every recorded run of its node, including runs that raised."""
    by_id = {s.span_id: s for s in spans}
    results: list[RuleResult] = []
    for item in rules:
        result = RuleResult(rule=item)
        passing: list[RunContext] = []
        failures: list[tuple[int, int, str, int]] = []
        reads: set[str] = set()
        for span in (s for s in spans if s.node_id == item.node_id and not s.overridden):
            root = _flow_root(span, by_id, design.flow)
            context = _WatchedContext(span=_Watched(span, reads), root=root, world=world, spans=spans)
            context._reads = reads
            outcome = _evaluate(item, context)
            context = RunContext(span=span, root=root, world=world, spans=spans)
            if outcome == NOT_APPLICABLE:
                result.not_applicable += 1
                continue
            result.checked += 1
            if span.error is not None:
                result.failed_runs_checked += 1
            if isinstance(outcome, _RuleCrash):
                result.errors += 1
            if outcome:
                result.failed += 1
                failures.append((_size(span.inputs), span.start_seq, str(outcome), span.span_id))
            elif span.error is None:
                passing.append(context)
        for _size_key, _seq, message, span_id in sorted(failures)[:MAX_EXAMPLES]:  # simplest failing runs first
            result.examples.append(message)
            result.example_spans.append(span_id)
        result.reads = sorted(reads)
        if result.checked and not result.failed:
            if reads & {"output", "inputs", "before", "after"}:
                pool = [s.output for s in spans if s.node_id == item.node_id and s.error is None and s.output is not None][:200]
                _probe_sensitivity(item, passing, result, reads, pool=pool)
            elif reads & {"world", "root"}:
                result.sensitivity = "world-only"  # reads only the test world or the flow run: altering the step can't test it
            else:
                result.sensitivity = "insensitive"  # looks at nothing about the run, so it cannot fail
        results.append(result)
    return results


def _size(value: Any) -> int:
    """How big a run's inputs are, so the simplest counterexample is shown first (the idea behind shrinking in
    QuickCheck and Hypothesis: a small failing case is the one a person can read and fix)."""
    from espalier.receipt import compact
    try:
        text = json.dumps(compact(value, full=True), sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        text = repr(value)
    digits = sum(len(x.lstrip("-0") or "0") for x in re.findall(r"-?\d+", text))
    return len(text) * 4 + digits


class _RuleCrash(str):
    pass


def _evaluate(item: Rule, context: RunContext) -> Any:
    try:
        outcome = item.fn(context)
        if inspect.isawaitable(outcome):
            outcome = asyncio.run(outcome)
        return outcome
    except Exception as exc:  # noqa: BLE001 — a broken rule is reported, not fatal
        where = "on a run where the step raised " if context.span.error else ""
        return _RuleCrash(f"rule crashed {where}with {exc!r}")


class _WatchedContext(RunContext):
    """A rule context that notes whether the rule looked at the test world or the flow run."""

    def __getattribute__(self, name: str) -> Any:
        if name in ("world", "root"):
            object.__getattribute__(self, "_reads").add(name)
        return super().__getattribute__(name)


class _Watched:
    """A span that notes which of its parts a rule reads (inputs, output, error)."""

    def __init__(self, span: Span, reads: set[str]) -> None:
        self._span, self._reads = span, reads

    def __getattr__(self, name: str) -> Any:
        if name in ("inputs", "output", "error", "branch", "before", "after"):
            self._reads.add(name)
        return getattr(self._span, name)


def _probe_sensitivity(item: Rule, passing: list[RunContext], result: RuleResult, reads: set[str] | None = None,
                       limit: int = 40, pool: list[Any] | None = None) -> None:
    """Can this rule fail at all? Re-run it on recorded runs whose output was deliberately altered.

    If no altered output ever makes it fail, the rule may be vacuous (or it only looks at
    inputs or the world, which this probe does not alter). Reported as a warning, not a failure.
    """
    outputs = [c.span.output for c in passing if c.span.output is not None]
    if pool:  # also borrow outputs from the step's runs the rule did not apply to (e.g. a "no reply" rule)
        outputs = outputs + [o for o in pool if all(o is not x for x in outputs)][:40]
    stride = max(1, len(passing) // limit)  # spread the probes over all runs, not just the first few
    for i, context in list(enumerate(passing))[::stride][:limit]:
        others = ([o for o in outputs[i + 1:i + 40] if o is not context.span.output][:6]
                  or [o for o in outputs if o is not context.span.output][:6])
        variants: list[Span] = []
        if reads is None or "output" in reads:
            variants += [replace(context.span, output=v) for v in _cross_variants(context.span.output, others) + _variants(context.span.output)]
        if reads is not None and "after" in reads:  # what the step left behind, swapped for another run's
            other_after = [c.span.after for c in passing[i + 1:i + 40] if c.span.after is not None][:6]
            variants += [replace(context.span, after=v) for v in _cross_variants(context.span.after, other_after)]
        if reads is not None and "before" in reads and "after" not in reads:
            other_before = [c.span.before for c in passing[i + 1:i + 40] if c.span.before is not None][:6]
            variants += [replace(context.span, before=v) for v in _cross_variants(context.span.before, other_before)]
        if reads is not None and "inputs" in reads:
            other_inputs = [c.span.inputs for c in passing[i + 1:i + 40]][:6]
            variants += [replace(context.span, inputs=v) for v in _cross_variants(context.span.inputs, other_inputs) + _variants(context.span.inputs)]
        for variant_span in variants:
            result.probes += 1
            altered = RunContext(span=variant_span, root=context.root, world=context.world, spans=context.spans)
            outcome = _evaluate(item, altered)
            if outcome and outcome != NOT_APPLICABLE and not isinstance(outcome, _RuleCrash):
                result.sensitivity = "sensitive"
                return
    if result.probes:
        result.sensitivity = "insensitive"


def _cross_variants(value: Any, others: list[Any]) -> list[Any]:
    """Wrong outputs built from other runs' real outputs: the whole thing, or one part of it mixed in.

    This is how real bugs look (another user's record, a stale result), which synthetic
    changes like "add one" rarely reproduce.
    """
    if value is None:  # "nothing" was right (no reply, no record): any real output is wrong
        return [o for o in others if o is not None][:3]
    out: list[Any] = []
    for other in others:
        if type(other) is not type(value) or other == value:
            continue
        out.append(other)
        if isinstance(value, list):
            out.append(value + [x for x in other if x not in value][:3])
        elif isinstance(value, dict):
            for key in value:
                if key in other and other[key] != value[key]:
                    out.append({**value, key: _merge(value[key], other[key])})
        elif is_dataclass(value) and not isinstance(value, type):
            for f in fields(value):
                a, b = getattr(value, f.name), getattr(other, f.name)
                if a != b:
                    try:
                        out.append(replace(value, **{f.name: _merge(a, b)}))
                    except Exception:  # noqa: BLE001
                        pass
        elif hasattr(value, "model_copy") and hasattr(value, "model_fields"):
            for name in value.model_fields:
                a, b = getattr(value, name), getattr(other, name)
                if a != b:
                    out.append(value.model_copy(update={name: _merge(a, b)}))
    return out


def _merge(mine: Any, theirs: Any) -> Any:
    if isinstance(mine, list) and isinstance(theirs, list):
        return mine + [x for x in theirs if x not in mine][:3]
    return theirs


def _variants(value: Any, depth: int = 0) -> list[Any]:
    """Plausible wrong outputs: numbers off, flags flipped, collections emptied or duplicated."""
    if depth > 2 or value is None:
        return []
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, (int, float)):
        return [value + 1, value - 1, value * 2 + 1, -value - 1, 0 if value else 1]
    if isinstance(value, str):
        return ["", value + "?", value[::-1]] if value else ["x"]
    if isinstance(value, list):
        out: list[Any] = [[]] if value else []
        if value:
            out += [value + value[:1], value[:-1], list(reversed(value))]
            out += [[v, *value[1:]] for v in _variants(value[0], depth + 1)[:3]]
        return out
    if isinstance(value, tuple):
        return [tuple(v) for v in _variants(list(value), depth)]
    if isinstance(value, dict):
        out = []
        for key, inner in list(value.items())[:8]:
            out += [{**value, key: v} for v in _variants(inner, depth + 1)[:3]]
        return out
    if is_dataclass(value) and not isinstance(value, type):
        out = []
        for f in fields(value)[:10]:
            for v in _variants(getattr(value, f.name), depth + 1)[:3]:
                try:
                    out.append(replace(value, **{f.name: v}))
                except Exception:  # noqa: BLE001 — frozen/validated types may refuse
                    pass
        return out
    if hasattr(value, "model_copy") and hasattr(value, "model_fields"):
        out = []
        for name in list(value.model_fields)[:10]:
            for v in _variants(getattr(value, name), depth + 1)[:3]:
                out.append(value.model_copy(update={name: v}))
        return out
    return []


# --- Replay: does the same seed give the same runs? ----------------------------------

_VOLATILE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"  # UUIDs
    r"|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)?"  # timestamps
    r"|0x[0-9a-f]{6,}"  # object addresses in reprs
)


@dataclass
class Replay:
    runs_compared: int = 0
    differences: list[str] = field(default_factory=list)  # first few, most specific first
    differing_nodes: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    skipped_nodes: list[str] = field(default_factory=list)  # marked nondeterministic, outputs not compared
    diverged_at: str | None = None  # where a declared-nondeterministic step first differed
    not_compared: int = 0  # runs after that point

    @property
    def passed(self) -> bool:
        return not self.differing_nodes


def check_replay(design: Design, first: list[Span], second: list[Span]) -> Replay:
    """Compare two recordings of the same seed, run by run and step by step.

    Steps the design marks ``%% nondeterministic`` may differ. Once one of them does,
    everything after it (the rest of that run, and later runs, which may share state) is
    no longer comparable, so it is counted as *not compared* rather than blamed.
    IDs, timestamps and object addresses are masked and floats rounded.
    """
    allowed = {design.qualify(b) for b in design.directive_list("nondeterministic")}
    unordered = {design.qualify(b) for b in design.directive_list("unordered")}
    result = Replay(skipped_nodes=sorted(allowed))
    runs_a, runs_b = _flow_runs(design, first, unordered), _flow_runs(design, second, unordered)
    if len(runs_a) != len(runs_b):
        result.differing_nodes[design.flow] += 1
        result.differences.append(f"first recording has {len(runs_a)} flow runs, the replay has {len(runs_b)}")
    for index, (a, b) in enumerate(zip(runs_a, runs_b)):
        if result.diverged_at is not None:
            result.not_compared += 1
            continue
        result.runs_compared += 1
        for (node_a, out_a), (node_b, out_b) in zip(a, b):
            if node_a != node_b:
                result.differing_nodes[node_a] += 1
                _note(result, f"run {index + 1}: step order differs ('{design.label(node_a)}' vs '{design.label(node_b)}')")
                break
            if out_a == out_b:
                continue
            if node_a in allowed:
                result.diverged_at = f"run {index + 1}, '{design.label(node_a)}'"
                break
            result.differing_nodes[node_a] += 1
            same_items = _digest_unordered(out_a) == _digest_unordered(out_b)
            where = _first_difference(json.loads(out_a), json.loads(out_b))
            kind = ("the same items in a different order (mark it `%% unordered` if order doesn't matter)"
                    if same_items else f"a different output at `{where or 'the top level'}`")
            _note(result, f"run {index + 1}: '{design.label(node_a)}' gave {kind}")
            break
        else:
            if len(a) != len(b):
                result.differing_nodes[design.flow] += 1
                _note(result, f"run {index + 1}: {len(a)} steps first, {len(b)} on replay")
    return result


def _first_difference(a: Any, b: Any, path: str = "") -> str:
    """The path of the first value that differs, e.g. ``order.charge_id``."""
    if type(a) is not type(b):
        return path
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b)):
            if a.get(key) != b.get(key):
                return _first_difference(a.get(key), b.get(key), f"{path}.{key}" if path else str(key))
        return path
    if isinstance(a, list):
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                return _first_difference(x, y, f"{path}[{i}]")
        return f"{path} (length {len(a)} vs {len(b)})" if len(a) != len(b) else path
    return path


def _note(result: Replay, message: str) -> None:
    if len(result.differences) < MAX_EXAMPLES:
        result.differences.append(message)


def _flow_runs(design: Design, spans: list[Span], unordered: set[str] = frozenset()) -> list[list[tuple[str, str]]]:
    children: dict[int, list[Span]] = defaultdict(list)
    for span in spans:
        if span.parent_id is not None:
            children[span.parent_id].append(span)
    runs = []
    for root in sorted((s for s in spans if s.node_id == design.flow), key=lambda s: s.start_seq):
        steps = sorted(children[root.span_id], key=lambda s: (s.start_seq, s.node_id))
        runs.append([
            (s.node_id, _digest(s.output if s.error is None else s.error, sort=s.node_id in unordered))
            for s in [*steps, root]
        ])
    return runs


def _digest(value: Any, sort: bool = False) -> str:
    from espalier.receipt import compact  # local import: receipt imports this module

    return _VOLATILE.sub("·", json.dumps(_normalize(compact(value, full=True), sort), sort_keys=True, default=str))


def _digest_unordered(digest: str) -> str:
    return json.dumps(_normalize(json.loads(digest), True), sort_keys=True)


def _normalize(value: Any, sort: bool) -> Any:
    """Round floats and mask volatile strings; with ``sort``, compare every list as a multiset."""
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, str):
        return _VOLATILE.sub("·", value)
    if isinstance(value, dict):
        return {k: _normalize(v, sort) for k, v in value.items()}
    if isinstance(value, list):
        items = [_normalize(v, sort) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True, default=str)) if sort else items
    return value


def unexercised_edges(design: Design, conformance: Conformance) -> list[tuple[str, str]]:
    """Arrows in the design that no recorded run took, and no decision ever chose.

    An arrow a decision chose but the code then ignored is a routing failure (reported by
    conformance), not a gap in the harness."""
    out = []
    for a, b in design.edges:
        edge = (design.qualify(a), design.qualify(b))
        labels = edge_label_set(design.edge_labels.get((a, b)))
        if edge not in conformance.edges_seen and not any((edge[0], x) in conformance.chosen for x in labels):
            out.append(edge)
    return sorted(out)
