"""Layered designs: a box's inner layer is checked exactly like the outer design, then rolled up.

Your design is the first layer. When the agent fills in how a box works, it writes that box's
inner layer, ``design/<flow>/<box>.mmd`` with ``%% flow: <flow>.<box>``, and may go deeper
(``design/<flow>/<box>/<inner>.mmd``). Each layer is annotated, recorded and checked the same
way, whoever designed it: coverage, arrows, rules, replay, boundaries. Results roll up: a box
passes only if its inner layer passes.

Decisions (``%% decision``) record lower-level choices with who made them. Once a flow records
decisions or has inner layers, using a library that is itself a decision (a database, a payment
provider, an LLM SDK) with no decision naming it is a problem: an undeclared decision.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from semantic_os.boundaries import DECISION_LIBRARIES, Boundaries
from semantic_os.design import Decision, Design, DesignError, load_design


def layer_files(design_path: Path, flow: str) -> list[Path]:
    folder = design_path.parent / flow
    return sorted(folder.rglob("*.mmd"), key=lambda p: (len(p.parts), str(p))) if folder.is_dir() else []


def layer_flow_for(design_path: Path, flow: str, file: Path) -> str:
    """The flow name a layer file must declare, from where it sits: design/checkout/charge_card.mmd →
    checkout.charge_card."""
    rel = file.relative_to(design_path.parent / flow).with_suffix("")
    return ".".join([flow, *rel.parts])


def discover_layers(design: Design, design_path: Path) -> list[Design]:
    """Every inner layer under a flow, outermost first. Raises DesignError for a misplaced layer."""
    designs = {design.flow: design}
    out: list[Design] = []
    for file in layer_files(design_path, design.flow):
        expected = layer_flow_for(design_path, design.flow, file)
        layer = load_design(file)
        if layer.flow != expected:
            raise DesignError(f"{file}: says '%% flow: {layer.flow}', but its place in the folder makes it "
                              f"'{expected}'. Keep '%% flow: {expected}'.")
        parent_id, box = expected.rsplit(".", 1)
        parent = designs.get(parent_id)
        if parent is None or box not in parent.labels:
            where = f"flow '{parent_id}'" if parent else f"'{parent_id}', which has no design"
            raise DesignError(f"{file}: details the box '{box}', but there is no such box in {where}.")
        designs[expected] = layer
        out.append(layer)
    return out


def parent_of(layer: Design) -> str:
    return layer.flow.rsplit(".", 1)[0]


def owned(design: Design, layers: list[Design]) -> tuple[str, ...]:
    """Boxes of ``design`` that have an inner layer."""
    return tuple(layer.flow for layer in layers if parent_of(layer) == design.flow)


def propagate_nondeterminism(design: Design, layers: list[Design]) -> dict[str, list[str]]:
    """A box whose inner layer has a step that may vary may vary too. Mark it (in memory) in the
    outer design, deepest layers first, and return why each box was marked."""
    by_flow = {d.flow: d for d in [design, *layers]}
    why: dict[str, list[str]] = {}
    for layer in sorted(layers, key=lambda d: d.flow.count("."), reverse=True):
        varying = layer.directive_list("nondeterministic")
        if not varying:
            continue
        parent = by_flow[parent_of(layer)]
        box = layer.flow.rsplit(".", 1)[1]
        current = parent.directive_list("nondeterministic")
        if box not in current:
            parent.directives["nondeterministic"] = [*current, box]
            why[layer.flow] = [layer.label(layer.qualify(v)) for v in varying]
    return why


@dataclass
class DecisionFindings:
    undeclared: dict[str, list[str]] = field(default_factory=dict)  # box id -> problems
    open_: dict[str, list[Decision]] = field(default_factory=dict)  # node id -> open questions
    assumed: dict[str, list[Decision]] = field(default_factory=dict)  # node id -> assumptions


def check_decisions(design: Design, layers: list[Design], boundaries: Boundaries | None) -> DecisionFindings:
    """Open questions, agent assumptions, and libraries used with no decision about them."""
    result = DecisionFindings()
    every = [design, *layers]
    for d in every:
        for decision in d.decisions:
            node = d.qualify(decision.step) if decision.step else d.flow
            if decision.origin == "open":
                result.open_.setdefault(node, []).append(decision)
            elif decision.origin == "assumed":
                result.assumed.setdefault(node, []).append(decision)
    opted_in = bool(layers) or any(d.decisions for d in every)
    if not opted_in or boundaries is None:
        return result
    for box, libraries in boundaries.libraries.items():
        visible = _decisions_covering(box, design, layers)
        text = " ".join(f"{x.topic} {x.choice}".lower() for x in visible)
        for library, location in sorted(libraries.items()):
            category = DECISION_LIBRARIES[library]
            if library.lower() in text:  # the decision must name it: "storage = in-memory dict" doesn't cover sqlite3
                continue
            step = "" if box == design.flow else f" {design.local(box)}"
            result.undeclared.setdefault(box, []).append(
                f"uses `{library}` ({category}, at {location}) but no decision says so: an undeclared decision. "
                f"Record it, e.g. `%% decision{step}: {category} = {library} …` (the agent writes it in the box's "
                "inner layer as filled; you can state it on the box)."
            )
    return result


def _decisions_covering(box: str, design: Design, layers: list[Design]) -> list[Decision]:
    """Decisions that speak for a box: the box's own, the flow's, and every decision inside its layers."""
    out = list(design.decisions_for(None))
    if box != design.flow:
        out += design.decisions_for(design.local(box))
    for layer in layers:
        if box == design.flow or layer.flow == box or layer.flow.startswith(box + "."):
            out += layer.decisions
    return out


def describe_origins(layer: Design) -> str:
    """'3 steps: 2 filled, 1 assumed' — who designed what in a layer."""
    counts: dict[str, int] = {}
    for n in layer.labels:
        origin = layer.step_origin(n)
        counts[origin] = counts.get(origin, 0) + 1
    parts = [f"{v} {k}" for k, v in counts.items()]
    return f"{len(layer.labels)} steps" + (f": {', '.join(parts)}" if parts else "")
