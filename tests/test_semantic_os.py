"""Tests for the checker itself, on a toy flow: A -> (B, C) -> D."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from semantic_os import annotate, node
from semantic_os.checks import check_conformance, check_coverage, check_rules
from semantic_os.design import DesignError, load_design
from semantic_os.rules import Rule

DESIGN = """%% flow: toy
flowchart LR
    a[Start] --> b[Left] & c([Right])
    b & c -->|join| d{End}
"""


@pytest.fixture
def design(tmp_path: Path):
    path = tmp_path / "toy.mmd"
    path.write_text(DESIGN)
    return load_design(path)


def record(fn):
    annotate.start_recording()
    try:
        result = fn()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    finally:
        recorder = annotate.stop_recording()
    return recorder.spans


# --- design parsing ---------------------------------------------------------------


def test_parses_nodes_labels_and_fan_out_edges(design):
    assert design.flow == "toy"
    assert design.labels == {"a": "Start", "b": "Left", "c": "Right", "d": "End"}
    assert design.edges == {("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")}
    assert design.predecessors("toy.d") == {"toy.b", "toy.c"}


def test_missing_flow_directive_is_an_error(tmp_path: Path):
    path = tmp_path / "bad.mmd"
    path.write_text("flowchart LR\n  a --> b\n")
    with pytest.raises(DesignError):
        load_design(path)


# --- annotations and recording ----------------------------------------------------


@node("toy.b")
async def left(x: int) -> int:
    return x + 1


@node("toy.c")
async def right(x: int) -> int:
    return x * 2


@node("toy")
async def good_flow(x: int) -> int:
    with node("toy.a"):
        pass
    y, z = await asyncio.gather(left(x), right(x))
    with node("toy.d"):
        return y + z


def test_annotation_is_transparent_when_not_recording():
    assert asyncio.run(good_flow(3)) == 10


def test_records_nested_spans_with_inputs_and_outputs():
    spans = record(lambda: good_flow(3))
    by_node = {s.node_id: s for s in spans}
    assert set(by_node) == {"toy", "toy.a", "toy.b", "toy.c", "toy.d"}
    root = by_node["toy"]
    assert all(by_node[n].parent_id == root.span_id for n in ["toy.a", "toy.b", "toy.c", "toy.d"])
    assert by_node["toy.b"].inputs == {"x": 3} and by_node["toy.b"].output == 4
    assert root.output == 10


def test_records_errors():
    @node("toy")
    def boom() -> None:
        raise RuntimeError("no")

    annotate.start_recording()
    with pytest.raises(RuntimeError):
        boom()
    spans = annotate.stop_recording().spans
    assert spans[0].error and "no" in spans[0].error


# --- conformance ------------------------------------------------------------------


def test_conforming_run_has_no_violations(design):
    result = check_conformance(design, record(lambda: good_flow(1)))
    assert result.flow_runs == 1
    assert dict(result.violation_counts) == {}
    assert ("toy.a", "toy.b") in result.edges_seen and ("toy.c", "toy.d") in result.edges_seen


def test_detects_step_that_skips_its_predecessors(design):
    @node("toy")
    async def skips_start() -> None:
        await left(1)

    result = check_conformance(design, record(skips_start))
    assert result.violation_counts["toy.b"] == 1
    assert "without any step before it" in result.violations["toy.b"][0]


def test_detects_wrong_order(design):
    @node("toy")
    async def end_too_early() -> None:
        with node("toy.a"):
            pass
        with node("toy.d"):
            pass
        await left(1)

    result = check_conformance(design, record(end_too_early))
    assert result.violation_counts["toy.d"] == 1
    assert "started before 'Left' finished" in result.violations["toy.d"][0]


def test_detects_step_running_inside_another_step(design):
    @node("toy")
    async def nested() -> None:
        with node("toy.a"):
            await left(1)

    result = check_conformance(design, record(nested))
    # Left ran nested under Start, so it is not a step of the flow run at all
    assert result.node_runs.get("toy.b", 0) == 0


def test_detects_undeclared_step_and_step_outside_flow(design):
    @node("toy")
    async def extra() -> None:
        with node("toy.a"):
            pass
        with node("toy.surprise"):
            pass

    spans = record(extra) + record(lambda: left(1))
    result = check_conformance(design, spans)
    assert "not in the design" in result.violations["toy.surprise"][0]
    assert "outside the 'toy' flow" in result.violations["toy.b"][0]


# --- coverage ---------------------------------------------------------------------


def test_coverage_finds_missing_duplicate_and_undeclared(design, tmp_path: Path):
    code = tmp_path / "code"
    code.mkdir()
    (code / "impl.py").write_text(
        'from semantic_os import node\n'
        '@node("toy")\ndef f(): ...\n'
        '@node("toy.a")\ndef g(): ...\n'
        'with node("toy.a"): pass\n'
        'with node("toy.extra"): pass\n'
    )
    coverage = check_coverage(design, code)
    assert coverage.missing == ["toy.b", "toy.c", "toy.d"]
    assert coverage.duplicated == ["toy.a"]
    assert coverage.undeclared == ["toy.extra"]
    assert coverage.locations["toy"] == ["impl.py:2"]


# --- rules ------------------------------------------------------------------------


def test_rules_report_counterexamples(design):
    async def two_runs() -> None:
        await asyncio.gather(good_flow(1), good_flow(2))

    spans = record(two_runs)
    rules = [Rule("toy.b", "output is even", lambda ctx: None if ctx.span.output % 2 == 0 else f"got {ctx.span.output}")]
    (result,) = check_rules(rules, spans, design, world=None)
    assert result.checked == 2 and result.failed == 1
    assert result.examples == ["got 3"]


def test_rule_sees_its_flow_run(design):
    spans = record(lambda: good_flow(5))
    rules = [Rule("toy.d", "root input visible", lambda ctx: None if ctx.root.inputs == {"x": 5} else "no root")]
    (result,) = check_rules(rules, spans, design, world=None)
    assert result.failed == 0


# --- boundaries (static) ------------------------------------------------------------

from semantic_os.boundaries import check_boundaries  # noqa: E402
from semantic_os.checks import check_replay  # noqa: E402
from semantic_os.design import parse_design  # noqa: E402


def _code(tmp_path: Path, source: str) -> Path:
    code = tmp_path / "code"
    code.mkdir()
    (code / "app.py").write_text(source)
    return code


def test_io_between_steps_is_reported_with_its_path(tmp_path: Path):
    design = parse_design("%% flow: toy\n%% io: db.*\nflowchart LR\n a --> b\n")
    code = _code(tmp_path, (
        "from semantic_os import node\n"
        "import random\n"
        "class Service:\n"
        "    @node('toy')\n"
        "    def run(self):\n"
        "        self.a()\n"
        "        self.helper()\n"
        "        with node('toy.b'):\n"
        "            self._db.save(1)\n"
        "    @node('toy.a')\n"
        "    def a(self):\n"
        "        return random.random()\n"
        "    def helper(self):\n"
        "        self._db.save(2)\n"
    ))
    result = check_boundaries(design, code)
    io = result.of_kind("io")
    assert [(f.call, f.location) for f in io] == [("db.save", "app.py:14")]
    assert io[0].path == ["Service.run", "Service.helper"]
    nondet = result.of_kind("nondeterminism")
    assert [(f.call, f.box) for f in nondet] == [("random.random", "toy.a")]
    assert not result.passed


def test_marked_nondeterministic_step_is_allowed(tmp_path: Path):
    design = parse_design("%% flow: toy\n%% nondeterministic: a\nflowchart LR\n a --> b\n")
    code = _code(tmp_path, (
        "from semantic_os import node\nfrom datetime import datetime\n"
        "@node('toy')\ndef run():\n    stamp()\n"
        "@node('toy.a')\ndef stamp():\n    return datetime.now()\n"
    ))
    assert check_boundaries(design, code).passed


def test_calling_a_parameter_is_unresolved(tmp_path: Path):
    design = parse_design("%% flow: toy\nflowchart LR\n a --> b\n")
    code = _code(tmp_path, "from semantic_os import node\n@node('toy')\ndef run(callback):\n    callback()\n")
    unresolved = check_boundaries(design, code).of_kind("unresolved")
    assert [f.call for f in unresolved] == ["callback"]


# --- replay -------------------------------------------------------------------------


def test_replay_flags_changed_output_and_stops_after_declared_divergence(design):
    same = record(lambda: good_flow(1))
    assert check_replay(design, same, record(lambda: good_flow(1))).passed

    @node("toy")
    async def drifting(x: int) -> int:
        with node("toy.a"):
            pass
        y, z = await asyncio.gather(left(x), right(x + drifting.calls))
        drifting.calls += 1
        with node("toy.d"):
            return y + z

    drifting.calls = 0
    first, second = record(lambda: drifting(1)), record(lambda: drifting(1))
    replay = check_replay(design, first, second)
    assert not replay.passed and "toy.c" in replay.differing_nodes

    marked = parse_design(DESIGN.replace("flowchart LR", "%% nondeterministic: c\nflowchart LR"))
    replay = check_replay(marked, first, second)
    assert replay.passed and replay.diverged_at and "Right" in replay.diverged_at


def test_shared_state_writes_print_and_dynamic_calls(tmp_path: Path):
    design = parse_design("%% flow: toy\nflowchart LR\n a --> b\n")
    code = _code(tmp_path, (
        "from semantic_os import node\nimport os\nDB = {}\nOUTBOX = []\n"
        "@node('toy')\ndef run(order):\n"
        "    step_a(order)\n"
        "    DB[order] = 'paid'\n"
        "    OUTBOX.append(order)\n"
        "    print('mail sent')\n"
        "    os.system('true')\n"
        "    hook = getattr(order, 'side')\n"
        "    hook()\n"
        "    local = {}\n"
        "    local['x'] = 1\n"
        "@node('toy.a')\ndef step_a(order):\n    DB[order] = 'new'\n"
    ))
    result = check_boundaries(design, code)
    io = sorted(f.call for f in result.of_kind("io"))
    assert io == ["changes shared state OUTBOX.append", "os.system", "print", "writes shared state DB[order]"]
    assert [f.call for f in result.of_kind("unresolved")] == ["hook"]


# --- no empty passes ----------------------------------------------------------------

from semantic_os import NOT_APPLICABLE, choose  # noqa: E402
from semantic_os.checks import check_coverage as _coverage, unexercised_edges  # noqa: E402
from semantic_os.receipt import build_receipt  # noqa: E402

DECISION = """%% flow: gate
%% rule check: big orders are refused
flowchart LR
    check{Check} -->|ok| ship[Ship]
    check -->|refuse| stop[Stop]
"""


def _gate(route_wrong: bool = False, report: bool = True):
    @node("gate.check")
    def check(amount: int) -> bool:
        if amount > 100:
            raise ValueError("too big")
        ok = amount < 50
        if report:
            choose("ok" if ok else "refuse")
        return ok

    @node("gate")
    def gate(amount: int) -> str:
        try:
            ok = check(amount)
        except ValueError:
            with node("gate.stop"):
                return "stopped"
        if ok or route_wrong:
            with node("gate.ship"):
                return "shipped"
        with node("gate.stop"):
            return "stopped"

    return check, gate


def _receipt(design, spans, rules, tmp_path):
    conformance = check_conformance(design, spans)
    results = check_rules(rules, spans, design, world=None)
    coverage = _coverage(design, tmp_path)  # empty code dir: annotations are not the point here
    coverage.missing = []
    return build_receipt(design, coverage, conformance, results, 0, 1, unexercised=unexercised_edges(design, conformance))


def test_rules_see_failed_runs_and_count_not_applicable(tmp_path: Path):
    design = parse_design(DECISION)
    _, gate = _gate()
    spans = record(lambda: [gate(a) for a in (10, 60, 200)])

    def refuses_big(ctx):
        if ctx.inputs["amount"] <= 100:
            return NOT_APPLICABLE
        return None if ctx.failed else f"{ctx.inputs['amount']} was not refused"

    (result,) = check_rules([Rule("gate.check", "big orders are refused", refuses_big)], spans, design, world=None)
    assert (result.checked, result.not_applicable, result.failed_runs_checked, result.failed) == (1, 2, 1, 0)


def test_rule_that_never_applies_fails_the_receipt(tmp_path: Path):
    design = parse_design(DECISION)
    _, gate = _gate()
    spans = record(lambda: [gate(a) for a in (10, 60)])
    rules = [Rule("gate.check", "big orders are refused", lambda ctx: NOT_APPLICABLE)]
    receipt = _receipt(design, spans, rules, tmp_path)
    assert not receipt.passed
    check = next(n for n in receipt.nodes if n.node_id == "gate.check")
    assert any("never applied" in p for p in check.problems)


def test_wrong_branch_and_unreported_decision_fail(tmp_path: Path):
    design = parse_design(DECISION.replace("%% rule check: big orders are refused\n", ""))
    _, gate = _gate(route_wrong=True)
    receipt = _receipt(design, record(lambda: [gate(a) for a in (10, 60)]), [], tmp_path)
    ship = next(n for n in receipt.nodes if n.node_id == "gate.ship")
    assert any("took the 'ok' arrow after 'Check' chose 'refuse'" in p for p in ship.problems)

    _, gate = _gate(report=False)
    receipt = _receipt(design, record(lambda: [gate(a) for a in (10, 60)]), [], tmp_path)
    check = next(n for n in receipt.nodes if n.node_id == "gate.check")
    assert any("never says which arrow it took" in p for p in check.problems)


def test_unreached_step_and_arrow_fail_instead_of_passing(tmp_path: Path):
    design = parse_design(DECISION.replace("%% rule check: big orders are refused\n", ""))
    _, gate = _gate()
    receipt = _receipt(design, record(lambda: [gate(10)]), [], tmp_path)  # never refuses
    stop = next(n for n in receipt.nodes if n.node_id == "gate.stop")
    assert not receipt.passed and stop.verdict == "failed"
    assert any("'refuse' arrow from 'Check' was never taken" in p for p in stop.problems)


def test_rule_that_cannot_fail_is_flagged(tmp_path: Path):
    design = parse_design(DECISION.replace("big orders are refused", "always true"))
    _, gate = _gate()
    spans = record(lambda: [gate(a) for a in (10, 60, 20, 70)])
    rules = [Rule("gate.check", "always true", lambda ctx: None)]
    honest = [Rule("gate.check", "always true", lambda ctx: None if ctx.output == (ctx.inputs["amount"] < 50) else "wrong")]
    (vacuous,) = check_rules(rules, spans, design, world=None)
    (real,) = check_rules(honest, spans, design, world=None)
    assert vacuous.sensitivity == "insensitive" and real.sensitivity == "sensitive"


def test_default_args_class_state_and_dynamic_imports(tmp_path: Path):
    design = parse_design("%% flow: toy\nflowchart LR\n a --> b\n")
    code = _code(tmp_path, (
        "from semantic_os import node\nimport importlib\nfrom datetime import datetime\nfrom uuid import uuid4\n"
        "class Service:\n"
        "    seen = []\n"
        "    def __init__(self):\n        self.local_list = []\n"
        "    @node('toy')\n"
        "    def run(self, order, clock=datetime.now, new_id=lambda: uuid4()):\n"
        "        stamp = clock()\n"
        "        ident = new_id()\n"
        "        Service.seen.append(order)\n"
        "        self.seen.append(order)\n"
        "        self.local_list.append(order)\n"
        "        mod = importlib.import_module('os')\n"
        "        self.a(order)\n"
        "    @node('toy.a')\n"
        "    def a(self, order):\n        return order\n"
    ))
    result = check_boundaries(design, code)
    nondet = sorted(f.call for f in result.of_kind("nondeterminism"))
    assert nondet == ["datetime.datetime.now", "uuid.uuid4"]
    io = sorted(f.call for f in result.of_kind("io"))
    assert io == ["changes shared state Service.seen.append", "changes shared state self.seen.append"]
    assert [f.call for f in result.of_kind("unresolved")] == ["importlib.import_module"]
