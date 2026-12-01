"""Scenarios: behavior examples in Gherkin, run against the instrumented code and verified on its recorded runs.

Rules say what is always true of a box. Scenarios are examples: given this, when that, then this
happens. They live in three places, which decide how long they are kept:

    design/<flow>.feature        in the compiler: run on every check, a failure fails the build
    scenarios/**/*.feature       kept, on demand: committed, run when you ask
    .espalier/scratch/*.feature  run once: not committed

Given and When steps are project-specific: an agent writes them in ``checks/steps.py`` with
``@given``/``@when``/``@then``. Then steps about the design come built in, because every run is
recorded: which arrow a decision took, which boxes ran, how long a box took. A scenario that only
says ``Then show what happens`` is an exploration: it reports what the system did, and whether any
rule or decision covers it, so behavior nobody decided becomes visible.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from espalier import annotate
from espalier.design import Design

KEYWORDS = ("Given", "When", "Then", "And", "But")
LEVELS = ("compiler", "kept", "scratch")
EXPLORE = "show what happens"


# --- parsing ---------------------------------------------------------------------------------

@dataclass
class Step:
    keyword: str  # Given | When | Then (And/But take the keyword before them)
    text: str
    line: int


@dataclass
class Scenario:
    name: str
    file: str
    line: int
    tags: list[str] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    feature: str = ""

    @property
    def id(self) -> str:
        return f"{self.file}::{self.name}"

    @property
    def boxes(self) -> list[str]:
        """Boxes named by @box:<flow.step> (or @box:<step>) tags."""
        return [t.split(":", 1)[1] for t in self.tags if t.startswith("box:")]

    @property
    def exploration(self) -> bool:
        return "what-if" in self.tags or any(s.keyword == "Then" and s.text.lower().strip() == EXPLORE for s in self.steps)


def parse_feature(text: str, file: str = "") -> list[Scenario]:
    """Scenarios in a Gherkin feature file (Feature, Background, Scenario, tags, And/But)."""
    scenarios: list[Scenario] = []
    feature, background, pending_tags = "", [], []
    current: Scenario | None = None
    target: list[Step] | None = None
    last_keyword = "Given"
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@"):
            pending_tags += [t.lstrip("@") for t in line.split() if t.startswith("@")]
            continue
        head, _, rest = line.partition(":")
        if head == "Feature":
            feature, pending_tags = rest.strip(), []
            continue
        if head == "Background":
            current, target, pending_tags = None, background, []
            continue
        if head in ("Scenario Outline", "Scenario Template"):
            raise ValueError(f"line {number}: 'Scenario Outline' isn't supported yet (it would be skipped, and a skipped "
                             "scenario is a scenario that never ran). Write each example as its own Scenario.")
        if head in ("Scenario", "Example"):
            current = Scenario(name=rest.strip(), file=file, line=number, tags=pending_tags, feature=feature,
                               steps=[Step(s.keyword, s.text, s.line) for s in background])
            scenarios.append(current)
            target, pending_tags, last_keyword = current.steps, [], "Given"
            continue
        word = line.split(" ", 1)[0]
        if word in KEYWORDS and target is not None:
            keyword = last_keyword if word in ("And", "But") else word
            last_keyword = keyword
            target.append(Step(keyword, line[len(word):].strip(), number))
    return scenarios


def scenario_text(s: Scenario) -> str:
    tags = (" ".join("@" + t for t in s.tags) + "\n") if s.tags else ""
    body = "\n".join(f"  {st.keyword if i == 0 or s.steps[i - 1].keyword != st.keyword else 'And'} {st.text}"
                     for i, st in enumerate(s.steps))
    return f"{tags}Scenario: {s.name}\n{body}\n"


# --- step definitions ------------------------------------------------------------------------

@dataclass
class StepDef:
    keyword: str
    pattern: str
    fn: Callable[..., Any]
    regex: re.Pattern[str] = field(init=False)
    builtin: bool = False

    def __post_init__(self) -> None:
        parts = re.split(r"(\{\w+\})", self.pattern)
        def hole(p: str) -> str:  # a placeholder is one word or a quoted string; {rest} takes everything that is left
            return "(?P<rest>.+)" if p == "{rest}" else (
                f'(?P<{p[1:-1]}>"(?:[^"\\\\]|\\\\.)*"|\'(?:[^\'\\\\]|\\\\.)*\'|\\S+)')  # quoted values may hold \\" or \\n
        expr = "".join(hole(p) if re.fullmatch(r"\{\w+\}", p) else re.escape(p) for p in parts)
        self.regex = re.compile(f"^{expr}$", re.I)

    def match(self, text: str) -> dict[str, Any] | None:
        m = self.regex.match(text.strip())
        return {k: _value(v) for k, v in m.groupdict().items()} if m else None


_registry: list[StepDef] = []


def _register(keyword: str, pattern: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def add(fn: Callable[..., Any]) -> Callable[..., Any]:
        _registry.append(StepDef(keyword, pattern, fn))
        return fn
    return add


def given(pattern: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """``@given("the gateway declines cart {cart}")``: the function gets (ctx, cart=...)."""
    return _register("Given", pattern)


def when(pattern: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return _register("When", pattern)


def then(pattern: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    return _register("Then", pattern)


def take_steps() -> list[StepDef]:
    steps = list(_registry)
    _registry.clear()
    return steps


def _value(raw: str) -> Any:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), raw[1:-1])
    for kind in (int, float):
        try:
            return kind(raw)
        except ValueError:
            pass
    return raw


class StepFailed(AssertionError):
    pass


@dataclass
class TestContext:
    """What steps share. Steps may set any attribute (ctx.cart = ...). ``result`` and ``error`` hold
    what the last When step returned or raised; ``spans`` are the runs recorded so far."""
    designs: dict[str, Design]
    spans: list[annotate.Span] = field(default_factory=list)
    result: Any = None
    error: BaseException | None = None
    world: Any = None

    def node(self, ref: str) -> str:
        """The node id for a step label or id ("Allowed?", "allowed", "guard.allowed")."""
        return find_node(self.designs, ref)

    def runs_of(self, ref: str) -> list[annotate.Span]:
        node_id = self.node(ref)
        return [s for s in self.spans if s.node_id == node_id]


def find_node(designs: dict[str, Design], ref: str) -> str:
    ref_l = ref.strip().lower()
    hits = []
    for d in designs.values():
        for local, label in d.labels.items():
            if ref_l in (label.lower(), local.lower(), d.qualify(local).lower()):
                hits.append(d.qualify(local))
        if ref_l == d.flow.lower():
            hits.append(d.flow)
    if not hits:
        raise StepFailed(f"no box called “{ref}” in the design")
    if len(set(hits)) > 1:
        raise StepFailed(f"“{ref}” is ambiguous: {', '.join(sorted(set(hits)))}; use the box id")
    return hits[0]


def _builtin_steps() -> list[StepDef]:
    """Then steps about the design, verified on the recorded runs. No project code needed."""
    out: list[StepDef] = []

    def add(pattern: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            out.append(StepDef("Then", pattern, fn, builtin=True))
            return fn
        return deco

    @add("{box} takes {arrow}")
    def takes(ctx: TestContext, box: str, arrow: str) -> None:
        runs = ctx.runs_of(box)
        if not runs:
            raise StepFailed(f"“{box}” never ran")
        chose = [s.branch for s in runs]
        if str(arrow) not in chose:
            raise StepFailed(f"“{box}” took {', '.join(repr(c) for c in chose)}, not '{arrow}'")

    @add("{box} ran")
    def ran(ctx: TestContext, box: str) -> None:
        if not ctx.runs_of(box):
            raise StepFailed(f"“{box}” never ran")

    @add("{box} did not run")
    def did_not_run(ctx: TestContext, box: str) -> None:
        if runs := ctx.runs_of(box):
            raise StepFailed(f"“{box}” ran {len(runs)} time(s)")

    @add("{box} ran {count} times")
    def ran_times(ctx: TestContext, box: str, count: int) -> None:
        if len(ctx.runs_of(box)) != int(count):
            raise StepFailed(f"“{box}” ran {len(ctx.runs_of(box))} time(s), not {count}")

    def _within(ctx: TestContext, box: str, ms: float, pct: float) -> None:
        runs = ctx.runs_of(box)
        if not runs:
            raise StepFailed(f"“{box}” never ran")
        times = sorted(s.duration_s * 1000 for s in runs)
        idx = max(0, min(len(times) - 1, int(round(len(times) * pct / 100)) - 1))
        if times[idx] > float(ms):
            raise StepFailed(f"“{box}” took {times[idx]:.1f} ms at the {pct:g}th percentile of {len(times)} run(s), over {ms} ms")

    @add("{box} answers within {ms} ms")
    def within(ctx: TestContext, box: str, ms: float) -> None:
        _within(ctx, box, ms, 100)

    @add("{box} answers within {ms} ms for {pct}% of runs")
    def within_pct(ctx: TestContext, box: str, ms: float, pct: float) -> None:
        _within(ctx, box, ms, float(pct))

    @add("it fails")
    def fails(ctx: TestContext) -> None:
        if ctx.error is None:
            raise StepFailed("it did not fail")

    @add("it fails with {message}")
    def fails_with(ctx: TestContext, message: str) -> None:
        if ctx.error is None or str(message).lower() not in str(ctx.error).lower():
            raise StepFailed(f"expected a failure mentioning '{message}', got {ctx.error!r}")

    @add("it is rejected")
    def rejected(ctx: TestContext) -> None:
        if ctx.error is None:
            raise StepFailed("it was not rejected (it did not fail)")

    @add("it is rejected with {message}")
    def rejected_with(ctx: TestContext, message: str) -> None:
        fails_with(ctx, message)

    @add("it raises {message}")
    def raises(ctx: TestContext, message: str) -> None:
        err = ctx.error  # the failure's type name or its message mentions it, e.g. ValueError
        said = f"{type(err).__name__} {err}" if isinstance(err, BaseException) else str(err)
        if err is None or str(message).lower() not in said.lower():
            raise StepFailed(f"expected a failure mentioning '{message}', got {err!r}")

    @add("it is reported as {rest}")
    def reported_as(ctx: TestContext, rest: str) -> None:
        if ctx.error is None:
            raise StepFailed(f"nothing was reported (expected a failure described as '{rest}')")

    @add("it succeeds")
    def succeeds(ctx: TestContext) -> None:
        if ctx.error is not None:
            raise StepFailed(f"it failed: {ctx.error!r}")

    @add(EXPLORE)
    def explore(ctx: TestContext) -> None:
        return None

    return out


BUILTIN_PHRASES = [
    '"<box>" takes "<arrow>"', '"<box>" ran', '"<box>" did not run', '"<box>" ran <n> times',
    '"<box>" answers within <ms> ms', '"<box>" answers within <ms> ms for <pct>% of runs',
    "it fails", 'it fails with "<message>"', "it is rejected", 'it is rejected with "<message>"', 'it raises "<error>"',
    'it is reported as "<description>"', "it succeeds", EXPLORE,
]
# a Then line that starts like this says the scenario is expected to fail, so a raised error is not a surprise
FAILURE_WORDS = ("it fails", "it is rejected", "it raises", "it is reported as")


# --- running ---------------------------------------------------------------------------------

def run_scenario(s: Scenario, steps: list[StepDef], designs: dict[str, Design], rules: list[Any] | None = None) -> dict[str, Any]:
    """Run one scenario with recording on. Returns what happened, step by step, and on the recorded runs."""
    builtin = _builtin_steps()
    ctx = TestContext(designs=designs)
    results: list[dict[str, Any]] = []
    status, message = "passed", ""
    recorder = annotate.start_recording()
    started = time.perf_counter()
    try:
        for st in s.steps:
            ctx.spans = recorder.spans
            match = _find(st, steps, builtin)
            if match is None:
                results.append({"keyword": st.keyword, "text": st.text, "status": "undefined"})
                if status == "passed":
                    status, message = "undefined", f"no step definition for: {st.keyword} {st.text}"
                continue
            if status != "passed":
                results.append({"keyword": st.keyword, "text": st.text, "status": "skipped"})
                continue
            definition, args = match
            try:
                outcome = definition.fn(ctx, **args)
                if st.keyword == "When":
                    ctx.result, ctx.error = outcome, None
                results.append({"keyword": st.keyword, "text": st.text, "status": "passed", "builtin": definition.builtin})
            except StepFailed as exc:
                status, message = "failed", f"{st.keyword} {st.text}: {exc}"
                results.append({"keyword": st.keyword, "text": st.text, "status": "failed", "message": str(exc)})
            except AssertionError as exc:
                status, message = "failed", f"{st.keyword} {st.text}: {exc or 'assertion failed'}"
                results.append({"keyword": st.keyword, "text": st.text, "status": "failed", "message": str(exc) or "assertion failed"})
            except Exception as exc:  # noqa: BLE001
                if st.keyword == "When":  # the system's failure is behavior to look at, not a broken test
                    ctx.error, ctx.result = exc, None
                    results.append({"keyword": st.keyword, "text": st.text, "status": "passed", "raised": repr(exc)})
                else:
                    status, message = "error", f"{st.keyword} {st.text} raised {exc!r}"
                    results.append({"keyword": st.keyword, "text": st.text, "status": "error", "message": repr(exc)})
    finally:
        annotate.stop_recording()
    elapsed = time.perf_counter() - started
    spans = recorder.spans
    checked_failure = any(r["status"] == "passed" and r["text"].lower().startswith(FAILURE_WORDS) for r in results)
    if status == "passed" and ctx.error is not None and not checked_failure and not s.exploration:
        status, message = "failed", f"the system raised {ctx.error!r} and no step expected it (add a Then line such as “it fails”, “it is rejected” or “it raises ValueError”)"
    covered = _rules_on(spans, rules or [], ctx.world)
    broke = [c for c in covered if c["outcome"] == "broke"]
    if status == "passed" and broke:
        status, message = "failed", f"rule “{broke[0]['rule']}” broke on this run: {broke[0]['message']}"
    path = _path(spans, designs)
    result = {
        "id": s.id, "name": s.name, "file": s.file, "tags": s.tags, "status": status, "message": message,
        "steps": results, "path": path, "flows": sorted({p["flow"] for p in path if p.get("root")}),
        "touched": sorted({p["node"] for p in path}), "ms": round(elapsed * 1000, 2),
        "rules": covered, "exploration": s.exploration,
        "raised": repr(ctx.error) if ctx.error is not None else None,
        "signature": _signature(spans, status),
        "hashes": {n: box_hash(designs, n) for n in sorted({p["node"] for p in path})},
    }
    result["undecided"] = _undecided(result) if s.exploration else None
    return result


def _find(st: Step, steps: list[StepDef], builtin: list[StepDef]) -> tuple[StepDef, dict[str, Any]] | None:
    for pool in (steps, builtin):
        for d in pool:
            if d.keyword == st.keyword or (d.builtin and st.keyword == "Then"):
                args = d.match(st.text)
                if args is not None:
                    return d, args
    return None


def _path(spans: list[annotate.Span], designs: dict[str, Design]) -> list[dict[str, Any]]:
    labels = {d.qualify(n): label for d in designs.values() for n, label in d.labels.items()}
    flows = {d.flow for d in designs.values() if not d.is_layer}
    by_id = {s.span_id: s for s in spans}
    out = []
    for s in sorted(spans, key=lambda x: x.start_seq):
        root = s.parent_id is None or s.parent_id not in by_id
        flow = s.node_id.split(".")[0]
        out.append({"node": s.node_id, "label": labels.get(s.node_id, s.node_id), "branch": s.branch,
                    "error": s.error, "ms": round(s.duration_s * 1000, 3), "root": root, "flow": flow,
                    "known": s.node_id in labels or s.node_id in flows,
                    "output": _short(s.output) if root else None})
    return out


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 160 else text[:157] + "…"


def _signature(spans: list[annotate.Span], status: str) -> str:
    """What happened, without timings: the same scenario run twice should give the same signature."""
    path = [(s.node_id, s.branch, bool(s.error)) for s in sorted(spans, key=lambda x: x.start_seq)]
    return hashlib.sha256(json.dumps([status, path]).encode()).hexdigest()[:16]


def _rules_on(spans: list[annotate.Span], rules: list[Any], world: Any) -> list[dict[str, Any]]:
    """Which of the design's rules applied to this scenario's runs, and whether they held."""
    from espalier.checks import _evaluate, _RuleCrash
    from espalier.rules import NOT_APPLICABLE, RunContext
    by_id = {s.span_id: s for s in spans}
    out: list[dict[str, Any]] = []
    for item in rules:
        for span in (s for s in spans if s.node_id == item.node_id):
            root = span
            while root.parent_id is not None and root.parent_id in by_id:
                root = by_id[root.parent_id]
            outcome = _evaluate(item, RunContext(span=span, root=root, world=world, spans=spans))
            if outcome == NOT_APPLICABLE or isinstance(outcome, _RuleCrash):
                continue  # a rule that needs the harness's world can't judge a scenario's run
            out.append({"rule": item.description, "node": item.node_id,
                        "outcome": "broke" if outcome else "held", "message": str(outcome or "")})
    return out


def trails(path: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """Each flow run as "A → B (yes) → C", with identical runs collapsed into a count."""
    runs: list[list[dict[str, Any]]] = []
    for p in path:
        if p["root"]:
            runs.append([])
        elif runs:
            runs[-1].append(p)
    out: list[tuple[str, int]] = []
    for run in runs:
        text = " → ".join(p["label"] + (f" ({p['branch']})" if p["branch"] else "") for p in run) or "(no steps)"
        if out and out[-1][0] == text:
            out[-1] = (text, out[-1][1] + 1)
        else:
            out.append((text, 1))
    return out


def _undecided(result: dict[str, Any]) -> dict[str, Any] | None:
    """An exploration nobody decided: no rule applied to any of its runs."""
    if result["rules"]:
        return None
    path = result["path"]
    if not path:
        return {"summary": "nothing in the design ran: the steps never reached an annotated box"}
    trail = "; ".join(t + (f" (×{n})" if n > 1 else "") for t, n in trails(path)) or path[0]["label"]
    end = (f"raised {result['raised']}" if result["raised"] else
           f"returned {next((p['output'] for p in path if p['root']), '')}")
    return {"summary": f"{trail}; it {end}", "trail": trail, "end": end,
            "boxes": [p["node"] for p in path if not p["root"]] or [path[0]["node"]]}


def box_hash(designs: dict[str, Design], node_id: str) -> str:
    """A fingerprint of what the design says about a box, so a test can tell when the box changed."""
    for d in designs.values():
        local = d.local(node_id) if node_id.startswith(d.flow + ".") else None
        if local and local in d.labels:
            spec = {"label": d.labels[local], "rules": sorted(d.rules_for(node_id)),
                    "next": sorted(f"{b}|{d.edge_labels.get((a, b), '')}" for a, b in d.edges if a == local),
                    "decisions": sorted(x.text() for x in d.decisions_for(local))}
            return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]
        if node_id == d.flow:
            spec = {"rules": sorted(d.rules_for(d.flow)), "steps": sorted(d.labels)}
            return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]
    return ""


def observed_then_steps(result: dict[str, Any]) -> list[str]:
    """Then steps that pin down what an exploration observed, for when you keep it as the intended behavior."""
    out = []
    for p in result["path"]:
        if p["root"] or not p["known"]:
            continue
        if p["branch"]:
            out.append(f'"{p["label"]}" takes "{p["branch"]}"')
    ran = [p for p in result["path"] if not p["root"] and p["known"]]
    if ran:
        out.append(f'"{ran[-1]["label"]}" ran')
    out.append(f'it fails with "{_error_word(result["raised"])}"' if result["raised"] else "it succeeds")
    return out


def _error_word(raised: str) -> str:
    m = re.match(r"(\w+)\(", raised or "")
    return m.group(1) if m else (raised or "")[:40]
