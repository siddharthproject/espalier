"""Command line: ``python -m espalier compile`` (the behavior compiler, on one design).

Runs a harness that drives the annotated code with generated cases, then checks
annotation coverage, flow conformance and behavior rules, and writes a receipt.
Exits non-zero when the receipt fails, so it can gate an agent (e.g. a Stop hook).
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from espalier import annotate
from espalier.boundaries import check_boundaries
from espalier.checks import check_conformance, check_coverage, check_replay, check_rules, unexercised_edges
from espalier.design import Design, load_design
from espalier.layers import check_decisions, discover_layers, owned, parent_of, propagate_nondeterminism
from espalier.receipt import (
    Receipt, apply_decisions, apply_scenarios, build_receipt, gate_unchecked_writes, render_html, render_json, render_markdown, roll_up,
)
from espalier.rules import Rule, take_registered


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "scenarios":
        return _run_scenarios(args)
    if args.command == "record":
        harness = _load_module(args.harness, "esp_harness")
        _, spans = _record(harness, args.cases, args.seed)
        args.out.write_text(json.dumps(_portable(spans), default=str))
        return 0
    if args.command not in ("compile", "check"):
        return 2
    try:
        design = load_design(args.design)
        layers = discover_layers(design, args.design)
    except Exception as exc:  # noqa: BLE001 - a design that doesn't parse is a message, not a traceback
        print(f"The design can't be read: {exc}", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    for stale in ("receipt.md", "receipt.html", "receipt.json", "trace.jsonl", *[p.name for p in args.out.glob("layer-*.html")]):
        (args.out / stale).unlink(missing_ok=True)  # never leave an old receipt to be mistaken for this run's
    why_varies = propagate_nondeterminism(design, layers)
    designs = [design, *layers]

    take_registered()
    if args.rules:
        _load_module(args.rules, "esp_rules")
    rules = take_registered()
    from espalier.rules import frame_rule
    rules += [frame_rule(d.qualify(r.step), r.text, r.writes) for d in designs for r in d.rules
              if r.writes is not None and r.step is not None]
    from espalier.rules import check_rule
    rules += [check_rule(d.qualify(r.step) if r.step else d.flow, r.text, r.check) for d in designs for r in d.rules
              if r.check is not None]

    world: Any = None
    spans: list[annotate.Span] = []
    again: list[annotate.Span] | None = None
    if args.harness:
        harness = _load_module(args.harness, "esp_harness")
        try:
            world, spans = _record(harness, args.cases, args.seed)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - the harness is the user's code: say what it did, not a traceback
            where = _last_frame_in(exc, args.harness)
            what = "called sys.exit()" if isinstance(exc, SystemExit) else f"raised {type(exc).__name__}: {exc}"
            print(f"Espalier: your harness ({args.harness}) {what}{where}. Its run(cases, seed) has to return normally; "
                  "fix it or the code it calls, then compile again.", file=sys.stderr)
            return 2
        if not args.no_replay:
            again = _record_elsewhere(args)  # a second recording, in a fresh process with another hash seed
    from espalier.rules import outside_rule
    rules += [outside_rule(d.flow, r.text, spans) for d in designs for r in d.rules if r.writes is not None and r.step is None]

    receipts: dict[str, Receipt] = {}
    for d in designs:  # every layer is checked the same way, whoever designed it
        mine = owned(d, layers)
        conformance = check_conformance(d, spans, mine)
        boundaries = check_boundaries(d, args.code)
        receipts[d.flow] = build_receipt(
            d, check_coverage(d, args.code, mine), conformance, check_rules(_rules_for(d, designs, rules), spans, d, world),
            args.cases, args.seed, boundaries=boundaries,
            replay=check_replay(d, _from_portable(_portable(spans)), again) if again is not None else None,
            unexercised=unexercised_edges(d, conformance) if spans else [], harness_ran=bool(args.harness),
        )
        if args.harness and again is None and not args.no_replay and _REPLAY.get("error"):
            whole = next((n for n in receipts[d.flow].nodes if n.node_id == d.flow), None)
            if whole is not None:  # determinism is the point: never let a skipped replay pass silently
                whole.warnings.append("the replay in a separate process could not run, so the two runs were not compared "
                                      f"(determinism not verified): {_REPLAY['error']}")
        if d is design and args.rules and Path(args.rules).is_file():
            whole = next((n for n in receipts[d.flow].nodes if n.node_id == d.flow), None)
            for line in _identity_lint(Path(args.rules)):
                if whole is not None:
                    whole.warnings.append(line)
        from espalier.exhaustive import check_exhaustive
        from espalier.receipt import FAILED
        for node_id, found in check_exhaustive(d, Path(args.code)).items():
            node = next((n for n in receipts[d.flow].nodes if n.node_id == node_id), None)
            if node is not None:
                node.problems += found
                node.verdict = FAILED
        stray: dict[str, set[str]] = {}
        for s in spans:
            if s.unwatched and (s.node_id in d.node_ids):
                stray.setdefault(s.node_id, set()).update(s.unwatched)
        for node_id, paths in stray.items():
            node = next((n for n in receipts[d.flow].nodes if n.node_id == node_id), None)
            if node is not None:
                node.problems.append(f"changes {', '.join(sorted(paths)[:4])}, which the harness's watch(...) doesn't cover, so "
                                     "no rule or %% writes line can see it. Watch it too, or keep that state out of the box.")
                node.verdict = FAILED
        if d.does:  # once a design names effects, a box may only have the ones it names
            for node in receipts[d.flow].nodes:
                if node.node_id == d.flow:
                    continue
                allowed = set(d.does.get(d.local(node.node_id), []))
                for kind, where in sorted(boundaries.effects.get(node.node_id, {}).items()):
                    if kind not in allowed:
                        node.problems.append(f"has a {kind} effect ({where}), but the design doesn't say this box does {kind}. "
                                             f"Add it: `%% does {d.local(node.node_id)}: {', '.join(sorted(allowed | {kind}))}`, "
                                             "or take the effect out of the box.")
                        node.verdict = FAILED
        _edge_coverage(d, receipts[d.flow], spans, world)
        from espalier.rules import unused_writes
        for r in d.rules:
            if r.writes is not None and r.step is not None and not r.implicit:
                node = next((n for n in receipts[d.flow].nodes if n.node_id == d.qualify(r.step)), None)
                mine_runs = [s for s in spans if s.node_id == d.qualify(r.step) and not s.overridden]
                unused = unused_writes(r.writes, mine_runs)
                if node is not None and unused:
                    node.warnings.append(f"its %% writes line allows {', '.join(unused)}, but no run changed "
                                         f"{'it' if len(unused) == 1 else 'them'}: narrow the line, or add a case that reaches that write")
        gate_unchecked_writes(receipts[d.flow], boundaries.writes,
                              skip={d.qualify(x) for x in d.directive_list("unchecked")} | set(mine))
    receipt = receipts[design.flow]
    if args.scenarios and args.scenarios.exists():  # scenarios in the compiler: they run on every check
        results = scenario_results([args.scenarios], args.steps, {d.flow: d for d in designs}, rules,
                                   root=args.design.resolve().parent.parent)  # ids relative to the project, like on-demand runs
        apply_scenarios(receipts, results)
    apply_decisions(receipts, check_decisions(design, layers, receipt.boundaries))
    for layer in sorted(layers, key=lambda x: x.flow.count("."), reverse=True):  # deepest first, so it rolls all the way up
        roll_up(receipts[parent_of(layer)], receipts[layer.flow], why_varies.get(layer.flow))

    from espalier.codes import tag
    for r in receipts.values():
        for n in r.nodes:
            n.problems = [tag(p) for p in n.problems]
            n.warnings = [tag(w) for w in n.warnings]
    (args.out / "receipt.md").write_text("\n\n---\n\n".join(render_markdown(receipts[d.flow]) for d in designs))
    layer_links = {d.flow: f"layer-{d.flow}.html" for d in layers}
    for d in designs:
        name = "receipt.html" if d is design else layer_links[d.flow]
        up = None if d is design else ("receipt.html" if parent_of(d) == design.flow else layer_links[parent_of(d)])
        children = {x.flow.rsplit(".", 1)[1]: layer_links[x.flow] for x in layers if parent_of(x) == d.flow}
        (args.out / name).write_text(render_html(receipts[d.flow], spans, parent=up, children=children))
    summary = render_json(receipt)
    summary["layers"] = {d.flow: render_json(receipts[d.flow]) for d in layers}
    for d in layers:  # the inner problems travel with the flow, so a build brief or hook sees them
        summary["problems"] += [f"[inner layer {d.flow}] {p}" for p in summary["layers"][d.flow]["problems"]]
        summary["warnings"] += [f"[inner layer {d.flow}] {w}" for w in summary["layers"][d.flow]["warnings"]]
    summary["inputs"] = _input_hashes(args, designs)
    # when it ran is not part of what it says: keep the wall clock beside the receipt, not in it, so the same
    # inputs give a byte-identical receipt.json
    created = summary.pop("created_at", None)
    for layer in summary.get("layers", {}).values():
        layer.pop("created_at", None)
    (args.out / "receipt.meta.json").write_text(json.dumps({"created_at": created, "id": summary["inputs"]["id"]}, indent=2))
    with (args.out / "receipt.md").open("a") as fh:
        fh.write(f"\n\nCompiled from inputs `{summary['inputs']['id']}` ({len(summary['inputs']['files'])} files by content, "
                 f"{args.cases} cases, seed {args.seed}); the same id means identical design, code and checks.\n")
    # an object's address (0x7f3a…) differs on every run; it must not make two identical compiles produce different receipts
    (args.out / "receipt.json").write_text(re.sub(r"0x[0-9a-fA-F]{6,}", "0x…", json.dumps(summary, indent=2, default=str)))
    _write_trace(args.out / "trace.jsonl", spans)

    print("\n\n".join(render_markdown(receipts[d.flow]) for d in designs) if args.verbose else _one_line(receipt, args.out))
    return 0 if receipt.passed else 1


def _edge_coverage(design: Design, receipt: Any, spans: list[annotate.Span], world: Any) -> None:
    """Every comparison with a whole number in a `%% check` names an edge; some run must sit on each side of it.
    The compiler works the cases out from the design, so no one has to remember the boundaries."""
    from espalier.expressions import edges, env, evaluate, parse
    from espalier.receipt import FAILED
    from espalier.rules import RunContext
    by_id = {s.span_id: s for s in spans}
    for r in design.rules:
        if r.check is None:
            continue
        node_id = design.qualify(r.step) if r.step else design.flow
        mine = [s for s in spans if s.node_id == node_id and not s.overridden]
        node = next((n for n in receipt.nodes if n.node_id == node_id), None)
        if node is None or not mine:
            continue
        for edge in edges(parse(r.check)):
            side = parse(edge.side)
            seen: set[Any] = set()
            for s in mine:
                root = s
                while root.parent_id is not None and root.parent_id in by_id and root.node_id != design.flow:
                    root = by_id[root.parent_id]
                try:
                    seen.add(evaluate(side, env(RunContext(span=s, root=root, world=world))))
                except Exception:  # noqa: BLE001
                    continue
            missing = [v for v in edge.need if v not in seen]
            if missing:
                node.problems.append(
                    f"no run puts `{edge.side}` at {' or '.join(str(m) for m in missing)}, the edge of "
                    f"`{edge.side} {edge.op} {edge.limit}` in “{r.check}”. Add a case at {edge.need[0]} and one at {edge.need[1]}.")
                node.verdict = FAILED


def _identity_lint(path: Path) -> list[str]:
    """`is` on a recorded value never holds: inputs, outputs and before/after are copies. Flag each one."""
    import ast
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError:
        return []
    singletons = {"None", "True", "False", "NOT_APPLICABLE", "Ellipsis"}

    def plain(e: ast.expr) -> bool:
        return (isinstance(e, ast.Constant) and e.value in (None, True, False, ...)) or (
            isinstance(e, ast.Name) and e.id in singletons)

    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare) and any(isinstance(op, (ast.Is, ast.IsNot)) for op in n.ops):
            if not any(plain(x) for x in [n.left, *n.comparators]):
                out.append(f"{path.name}:{n.lineno}: `{ast.unparse(n)}` compares by identity, but recorded values "
                           "(inputs, output, before, after) are copies, so it never holds as meant. Use == instead.")
    return out


def _input_hashes(args: argparse.Namespace, designs: list[Design]) -> dict[str, Any]:
    """What this receipt was compiled from, by content: the same hashes, cases and seed give the same receipt.
    ``id`` hashes them all together, so two receipts with the same id came from identical inputs."""
    import hashlib
    sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
    files: dict[str, str] = {}
    for label, path in (("design", args.design), ("rules", args.rules), ("harness", args.harness),
                        ("steps", getattr(args, "steps", None))):
        if path and Path(path).is_file():
            files[f"{label}:{Path(path).name}"] = sha(Path(path).read_bytes())
    for d in designs[1:]:
        files[f"layer:{d.flow}"] = sha(d.source.encode())
    code = Path(args.code)
    for f in sorted(code.rglob("*.py") if code.is_dir() else [code]):
        if "__pycache__" not in f.parts and f.is_file():
            files[f"code:{f.relative_to(code if code.is_dir() else code.parent).as_posix()}"] = sha(f.read_bytes())
    import platform
    out = {"files": files, "cases": args.cases, "seed": args.seed,
           "python": platform.python_version(), "espalier": sha(b"".join(f.read_bytes() for f in sorted(Path(__file__).parent.glob("*.py"))))[:12]}
    out["id"] = sha(json.dumps(out, sort_keys=True).encode())[:16]
    return out


def _rules_for(design: Design, designs: list[Design], rules: list[Rule]) -> list[Rule]:
    """The checks that belong to this layer. A check on a box that has an inner layer belongs to the
    inner layer when its text is one of that layer's whole-layer rules, and to the outer design otherwise."""
    norm = lambda t: " ".join(t.lower().split()).rstrip(".")  # noqa: E731
    layer_rules = {d.flow: {norm(t) for t in d.rules_for(d.flow)} for d in designs if d.is_layer}
    out = []
    for r in rules:
        if r.node_id in design.node_ids:
            if norm(r.description) not in layer_rules.get(r.node_id, set()):
                out.append(r)
        elif r.node_id == design.flow and (not design.is_layer or norm(r.description) in layer_rules[design.flow]):
            out.append(r)
    return out


def _last_frame_in(exc: BaseException, path: Any) -> str:
    """" (file.py line N)" for the innermost frame of the traceback that is in the user's project, if any."""
    import traceback
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if "/espalier/" not in f.filename.replace("\\", "/")]
    return f" ({Path(frames[-1].filename).name} line {frames[-1].lineno})" if frames else ""


def _record(harness: ModuleType, cases: int, seed: int) -> tuple[Any, list[annotate.Span]]:
    recorder = annotate.start_recording()
    try:
        with _hermetic(seed):
            world = _call(harness.run, cases=cases, seed=seed)
    finally:
        annotate.stop_recording()
    return world, recorder.spans


class _hermetic:  # noqa: N801
    """While the harness runs, the usual sources of run-to-run difference come from the seed instead:
    the global ``random`` generator, ``time.time()`` (starts at a fixed instant, one millisecond per call)
    and ``uuid.uuid4()``. ``datetime.now()`` can't be replaced from outside; the boundary scan reports it."""

    def __init__(self, seed: int) -> None:
        self.seed = seed

    def __enter__(self) -> "_hermetic":
        import random
        import time
        import uuid
        self._saved = (random.getstate(), time.time, uuid.uuid4)
        random.seed(self.seed)
        ids = random.Random(f"uuid-{self.seed}")
        clock = iter(range(10**12))
        time.time = lambda: 1_700_000_000.0 + next(clock) / 1000  # type: ignore[assignment]
        uuid.uuid4 = lambda: uuid.UUID(int=ids.getrandbits(128), version=4)  # type: ignore[assignment]
        import datetime as _dt
        real = _dt.datetime

        class Frozen(real):  # type: ignore[misc, valid-type]
            @classmethod
            def now(cls, tz=None):  # noqa: ANN001, ANN206
                return real.fromtimestamp(time.time(), tz)

            @classmethod
            def utcnow(cls):  # noqa: ANN206
                return real.fromtimestamp(time.time(), _dt.timezone.utc).replace(tzinfo=None)

            @classmethod
            def today(cls):  # noqa: ANN206
                return real.fromtimestamp(time.time())

        self._real_datetime = real
        _dt.datetime = Frozen  # type: ignore[misc]
        return self

    def __exit__(self, *exc: Any) -> None:
        import random
        import time
        import uuid
        import datetime as _dt
        state, time.time, uuid.uuid4 = self._saved  # type: ignore[assignment]
        _dt.datetime = self._real_datetime  # type: ignore[misc]
        random.setstate(state)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="espalier")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("compile", aliases=["check"], help="compile code against a design and write a receipt")
    check.add_argument("--design", type=Path, required=True, help="Mermaid flowchart (.mmd)")
    check.add_argument("--code", type=Path, required=True, help="root of the annotated code")
    check.add_argument("--rules", type=Path, help="Python file of @rule definitions")
    check.add_argument("--harness", type=Path, help="Python file with run(cases, seed)")
    check.add_argument("--cases", type=int, default=200)
    check.add_argument("--seed", type=int, default=1)
    check.add_argument("--out", type=Path, default=Path("esp-out"))
    check.add_argument("--no-replay", action="store_true", help="skip re-running the seed to verify determinism")
    check.add_argument("-v", "--verbose", action="store_true", help="print the full receipt")
    check.add_argument("--scenarios", type=Path, help="Gherkin scenarios that are part of the compiler (design/<flow>.feature)")
    check.add_argument("--steps", type=Path, help="Python file of @given/@when/@then step definitions")
    rec = sub.add_parser("record", help=argparse.SUPPRESS)  # the replay's second recording, in its own process
    rec.add_argument("--harness", type=Path, required=True)
    rec.add_argument("--cases", type=int, default=100)
    rec.add_argument("--seed", type=int, default=1)
    rec.add_argument("--out", type=Path, required=True)
    sc = sub.add_parser("scenarios", help="run Gherkin scenarios with recording on and write the results as JSON")
    sc.add_argument("--designs", type=Path, required=True, help="the designs folder")
    sc.add_argument("--file", type=Path, action="append", default=[], help="a .feature file (repeatable)")
    sc.add_argument("--only", action="append", default=[], help="run only scenarios with this id (repeatable)")
    sc.add_argument("--steps", type=Path)
    sc.add_argument("--rules", type=Path)
    sc.add_argument("--repeat", type=int, default=1, help="run each scenario this many times (to see if it is deterministic)")
    sc.add_argument("--root", type=Path, default=Path("."), help="paths in the results are relative to this")
    sc.add_argument("--out", type=Path, required=True)
    return parser.parse_args(argv)


def all_designs(folder: Path) -> dict[str, Design]:
    """Every flow in a designs folder, with its inner layers."""
    out: dict[str, Design] = {}
    for path in sorted(folder.glob("*.mmd")):
        top = load_design(path)
        out[top.flow] = top
        out.update({layer.flow: layer for layer in discover_layers(top, path)})
    return out


def scenario_results(files: list[Path], steps_path: Path | None, designs: dict[str, Design], rules: list[Rule],
                     only: list[str] | None = None, repeat: int = 1, root: Path | None = None) -> list[dict[str, Any]]:
    from espalier.scenarios import parse_feature, run_scenario, take_steps
    take_steps()
    if steps_path and steps_path.exists():
        _load_module(steps_path, "esp_steps")
    steps = take_steps()
    results = []
    for file in files:
        name = str(file.resolve().relative_to(root.resolve())) if root else str(file)
        try:
            found = parse_feature(file.read_text(), name)
        except ValueError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return 2
        for scenario in found:
            if only and scenario.id not in only:
                continue
            runs = [run_scenario(scenario, steps, designs, rules) for _ in range(max(1, repeat))]
            result = runs[0]
            result["deterministic"] = len({r["signature"] for r in runs}) == 1
            result["slowest_ms"] = max(r["ms"] for r in runs)
            results.append(result)
    return results


def _run_scenarios(args: argparse.Namespace) -> int:
    designs = all_designs(args.designs)
    take_registered()
    if args.rules and args.rules.exists():
        _load_module(args.rules, "esp_rules")
    rules = take_registered()
    results = scenario_results(args.file, args.steps, designs, rules, args.only, args.repeat, args.root)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2, default=str))
    return 0 if all(r["status"] == "passed" for r in results) else 1


def _load_module(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 — a check file that won't load is a compile error, not a crash
        what = {"esp_harness": "the harness", "esp_rules": "the rule definitions"}.get(name, str(path))
        where = next((f" (line {f.lineno})" for f in reversed(__import__("traceback").extract_tb(exc.__traceback__))
                      if Path(f.filename).resolve() == Path(path).resolve()), "")
        print(f"DOESN'T COMPILE · {what} ({path}) could not be loaded{where}: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    return module


def _portable(spans: list[annotate.Span]) -> list[dict[str, Any]]:
    """What the replay compares, as plain JSON: the run structure and each step's output (or error)."""
    from espalier.receipt import compact
    return [{"node_id": s.node_id, "span_id": s.span_id, "parent_id": s.parent_id, "start_seq": s.start_seq,
             "end_seq": s.end_seq, "branch": s.branch, "error": s.error,
             "output": json.loads(json.dumps(compact(s.output, full=True), default=str))} for s in spans]


def _from_portable(rows: list[dict[str, Any]]) -> list[annotate.Span]:
    return [annotate.Span(node_id=r["node_id"], span_id=r["span_id"], parent_id=r["parent_id"], start_seq=r["start_seq"],
                          end_seq=r["end_seq"], output=r["output"], error=r["error"], branch=r["branch"]) for r in rows]


_REPLAY: dict[str, str] = {}  # why the fresh-process replay could not run, if it couldn't


def _record_elsewhere(args: argparse.Namespace) -> list[annotate.Span] | None:
    """Record again in a separate Python process with a different hash seed, so state left behind in this
    process (caches, module globals, set and dict order) can't make the two recordings agree by accident."""
    import os
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory(prefix="esp-replay-") as tmp:
        out = Path(tmp) / "spans.json"
        env = {**os.environ, "PYTHONHASHSEED": str((args.seed * 7919 + 1) % 4294967295)}
        try:
            done = subprocess.run([sys.executable, "-m", "espalier.cli", "record", "--harness", str(args.harness),
                                   "--cases", str(args.cases), "--seed", str(args.seed), "--out", str(out)],
                                  capture_output=True, text=True, env=env, cwd=os.getcwd(), timeout=600, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            _REPLAY["error"] = "the replay ran longer than 10 minutes"
            print(f"Espalier: {_REPLAY['error']} and was stopped", file=sys.stderr)
            return None
        if done.returncode != 0 or not out.exists():
            _REPLAY["error"] = (done.stderr.strip().splitlines() or ["?"])[-1]
            print(f"Espalier: the replay could not run in a separate process: {_REPLAY['error']}", file=sys.stderr)
            return None
        return _from_portable(json.loads(out.read_text()))


def _call(fn: Any, **kwargs: Any) -> Any:
    result = fn(**kwargs)
    return asyncio.run(result) if inspect.isawaitable(result) else result


def _write_trace(path: Path, spans: list[annotate.Span]) -> None:
    with path.open("w") as fh:
        for s in spans:
            fh.write(json.dumps({
                "node": s.node_id, "span": s.span_id, "parent": s.parent_id,
                "start": s.start_seq, "end": s.end_seq, "ms": round(s.duration_s * 1000, 3), "error": s.error,
            }) + "\n")


def _one_line(receipt: Any, out: Path) -> str:
    return f"{receipt.headline()}. Receipt: {out / 'receipt.md'}"


if __name__ == "__main__":
    raise SystemExit(main())
