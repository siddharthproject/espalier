"""Command line: ``python -m semantic_os check``.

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

from semantic_os import annotate
from semantic_os.boundaries import check_boundaries
from semantic_os.checks import check_conformance, check_coverage, check_replay, check_rules, unexercised_edges
from semantic_os.design import Design, load_design
from semantic_os.layers import check_decisions, discover_layers, owned, parent_of, propagate_nondeterminism
from semantic_os.receipt import (
    Receipt, apply_decisions, build_receipt, render_html, render_json, render_markdown, roll_up,
)
from semantic_os.rules import Rule, take_registered


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command != "check":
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
        _load_module(args.rules, "sos_rules")
    rules = take_registered()

    world: Any = None
    spans: list[annotate.Span] = []
    again: list[annotate.Span] | None = None
    if args.harness:
        harness = _load_module(args.harness, "sos_harness")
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
    parser = argparse.ArgumentParser(prog="semantic_os")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="check code against a design and write a receipt")
    check.add_argument("--design", type=Path, required=True, help="Mermaid flowchart (.mmd)")
    check.add_argument("--code", type=Path, required=True, help="root of the annotated code")
    check.add_argument("--rules", type=Path, help="Python file of @rule definitions")
    check.add_argument("--harness", type=Path, help="Python file with run(cases, seed)")
    check.add_argument("--cases", type=int, default=200)
    check.add_argument("--seed", type=int, default=1)
    check.add_argument("--out", type=Path, default=Path("sos-out"))
    check.add_argument("--no-replay", action="store_true", help="skip re-running the seed to check determinism")
    check.add_argument("-v", "--verbose", action="store_true", help="print the full receipt")
    return parser.parse_args(argv)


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
