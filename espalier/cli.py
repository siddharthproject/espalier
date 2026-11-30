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
    Receipt, apply_decisions, apply_scenarios, build_receipt, render_html, render_json, render_markdown, roll_up,
)
from espalier.rules import Rule, take_registered


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "scenarios":
        return _run_scenarios(args)
    if args.command not in ("compile", "check"):
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    for stale in ("receipt.md", "receipt.html", "receipt.json", "trace.jsonl", *[p.name for p in args.out.glob("layer-*.html")]):
        (args.out / stale).unlink(missing_ok=True)  # never leave an old receipt to be mistaken for this run's
    design = load_design(args.design)
    layers = discover_layers(design, args.design)
    why_varies = propagate_nondeterminism(design, layers)
    designs = [design, *layers]

    take_registered()
    if args.rules:
        _load_module(args.rules, "esp_rules")
    rules = take_registered()

    world: Any = None
    spans: list[annotate.Span] = []
    again: list[annotate.Span] | None = None
    if args.harness:
        harness = _load_module(args.harness, "esp_harness")
        world, spans = _record(harness, args.cases, args.seed)
        if not args.no_replay:
            _, again = _record(harness, args.cases, args.seed)

    receipts: dict[str, Receipt] = {}
    for d in designs:  # every layer is checked the same way, whoever designed it
        mine = owned(d, layers)
        conformance = check_conformance(d, spans, mine)
        boundaries = check_boundaries(d, args.code)
        receipts[d.flow] = build_receipt(
            d, check_coverage(d, args.code, mine), conformance, check_rules(_rules_for(d, designs, rules), spans, d, world),
            args.cases, args.seed, boundaries=boundaries,
            replay=check_replay(d, spans, again) if again is not None else None,
            unexercised=unexercised_edges(d, conformance) if spans else [], harness_ran=bool(args.harness),
        )
    receipt = receipts[design.flow]
    if args.scenarios and args.scenarios.exists():  # scenarios in the compiler: they run on every check
        results = scenario_results([args.scenarios], args.steps, {d.flow: d for d in designs}, rules,
                                   root=args.design.resolve().parent.parent)  # ids relative to the project, like on-demand runs
        apply_scenarios(receipts, results)
    apply_decisions(receipts, check_decisions(design, layers, receipt.boundaries))
    for layer in sorted(layers, key=lambda x: x.flow.count("."), reverse=True):  # deepest first, so it rolls all the way up
        roll_up(receipts[parent_of(layer)], receipts[layer.flow], why_varies.get(layer.flow))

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
    (args.out / "receipt.json").write_text(json.dumps(summary, indent=2, default=str))
    _write_trace(args.out / "trace.jsonl", spans)

    print("\n\n".join(render_markdown(receipts[d.flow]) for d in designs) if args.verbose else _one_line(receipt, args.out))
    return 0 if receipt.passed else 1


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


def _record(harness: ModuleType, cases: int, seed: int) -> tuple[Any, list[annotate.Span]]:
    recorder = annotate.start_recording()
    try:
        world = _call(harness.run, cases=cases, seed=seed)
    finally:
        annotate.stop_recording()
    return world, recorder.spans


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
        for scenario in parse_feature(file.read_text(), name):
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
    spec.loader.exec_module(module)
    return module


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
