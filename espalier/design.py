"""The design model: a flow of steps, the arrows between them, and rules about them.

Stored as a Mermaid flowchart with a few ``%%`` lines Mermaid ignores::

    %% flow: refunds
    %% rule approve: never approves more than the original charge
    %% rule: every request gets exactly one decision
    %% nondeterministic: fraud_check
    %% io: db.*, stripe.*
    flowchart LR
        receive[Receive request] --> fraud_check{Fraud check}
        fraud_check -->|ok| approve[Approve] --> notify[Notify customer]
        fraud_check -->|suspicious| review[Manual review]

Supported Mermaid subset: ``flowchart``/``graph`` headers, node shapes ``id[Label]``,
``id([Label])``, ``id{Label}``, arrows ``-->``, ``-.->``, ``==>``, arrow labels
``-->|text|``, chains ``A --> B --> C`` and fan-out ``A & B --> C``.

Step IDs are qualified by the flow name: step ``approve`` in flow ``refunds`` is
``refunds.approve``; the flow itself is the root ``refunds``.

**Layers.** A box can have an inner layer: a design of its own, whose flow name is the
box's full id (``%% flow: refunds.approve``, stored as ``design/refunds/approve.mmd``). The
inner layer is annotated, recorded and checked exactly like the outer one. Who decided
something is a label, not a different mechanism:

    %% origin: filled                        every step and decision here was filled by the agent
    %% assumed: ask_bank                     ...except this step, a guess about behavior
    %% decision: storage = sqlite file shop.db (filled)
    %% decision ask_bank: retries = none, a decline is final (assumed)
    %% decision: partial orders = ? (open) options: fail the whole order | ship what is in stock

Origins: *stated* (you said it), *filled* (an implementation detail the agent chose),
*assumed* (the agent guessed something about behavior), *open* (a question waiting for you).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_ARROW = re.compile(r"\s*(?:-->|-\.->|==>)(?:\|[^|]*\|)?\s*")
_NODE = re.compile(r"^\s*([A-Za-z_][\w-]*)\s*(?:([\[\(\{]+)(.*?)[\]\)\}]+)?\s*$")
_FLOW = re.compile(r"^%%\s*flow:\s*([\w.-]+)\s*$")
_CHECK = re.compile(r"^%%\s*check(?:\s+([A-Za-z_][\w-]*))?\s*:\s*(.+)$")
_DOES = re.compile(r"^%%\s*does\s+([A-Za-z_][\w-]*)\s*:\s*(.+)$")
_WRITES = re.compile(r"^%%\s*writes\s+([A-Za-z_][\w-]*)\s*:\s*(.+)$")
_RULE = re.compile(r"^%%\s*rule(?:\s+([A-Za-z_][\w-]*))?\s*:\s*(.+)$")
_DECISION = re.compile(
    r"^%%\s*decision(?:\s+([A-Za-z_][\w-]*))?\s*:\s*([^=]+?)\s*=\s*(.*?)"
    r"(?:\s*\((stated|filled|assumed|open|observed)\))?(?:\s*options:\s*(.+))?\s*$"
)
_DIRECTIVE = re.compile(r"^%%\s*([a-z][\w-]*):\s*(.*)$")
_SHAPES = {"[": ("[", "]"), "([": ("([", "])"), "{": ("{", "}"), "(": ("(", ")"), "[[": ("[[", "]]")}


LABEL_SEP = " · "  # several labels on one arrow: Mermaid draws them as one label, Espalier keeps each


def edge_label_set(label: str | None) -> set[str]:
    """The labels on an arrow: "unknown_order · not_owner" -> {"unknown_order", "not_owner"}."""
    return {part.strip() for part in label.split(LABEL_SEP.strip())} - {""} if label else set()


@dataclass
class DesignRule:
    step: str | None  # local step id, or None for a rule about the whole flow
    text: str
    writes: list[str] | None = None  # set when the rule comes from a `%% writes box: ...` line (the frame rule)
    implicit: bool = False  # not written in the design: a decision with no writes line writes nothing
    check: str | None = None  # set when the rule is a `%% check box: <expression>` the compiler evaluates itself


FRAME_PREFIX = "changes nothing in the watched state"


OUTSIDE_RULE = "the watched state changes only inside the design's boxes, never between them"


def writes_rule_text(paths: list[str]) -> str:
    """The rule a `%% writes` line stands for, in words."""
    if [p.lower() for p in paths] == ["nothing"]:
        return "changes nothing in the watched state"
    return "changes nothing in the watched state except " + ", ".join(paths)


ORIGINS = ("stated", "filled", "assumed", "open", "observed")  # observed: found in existing code by an import, not yet confirmed


@dataclass
class Decision:
    step: str | None  # local step id, or None for the whole flow (for a layer: the box it details)
    topic: str
    choice: str  # "" while an open question has no proposal
    origin: str = "stated"
    options: list[str] = field(default_factory=list)  # for an open question: the choices offered

    @property
    def key(self) -> str:
        return f"{self.step or ''}/{slug(self.topic)}"

    def text(self) -> str:
        return f"{self.topic} = {self.choice or '?'}"


@dataclass
class Design:
    flow: str
    labels: dict[str, str] = field(default_factory=dict)  # local id -> label, in order of appearance
    edges: set[tuple[str, str]] = field(default_factory=set)
    source: str = ""
    directives: dict[str, list[str]] = field(default_factory=dict)  # %% key: a, b
    edge_labels: dict[tuple[str, str], str] = field(default_factory=dict)
    edge_order: list[tuple[str, str]] = field(default_factory=list)
    shapes: dict[str, str] = field(default_factory=dict)  # local id -> opening bracket
    rules: list[DesignRule] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    direction: str = "LR"
    decisions: list[Decision] = field(default_factory=list)
    does: dict[str, list[str]] = field(default_factory=dict)  # %% does box: network, files (the effects it may have)

    @property
    def is_layer(self) -> bool:
        """An inner layer details one box of an outer design: its flow is that box's full id."""
        return "." in self.flow

    @property
    def default_origin(self) -> str:
        values = self.directive_list("origin")
        return values[0] if values and values[0] in ORIGINS else "stated"

    def step_origin(self, local_id: str) -> str:
        for origin in ("assumed", "filled", "observed", "stated"):
            if local_id in self.directive_list(origin):
                return origin
        return self.default_origin

    def decisions_for(self, local_id: str | None) -> list[Decision]:
        return [d for d in self.decisions if d.step == local_id]

    def directive_list(self, key: str) -> list[str]:
        return [v for v in self.directives.get(key, []) if v]

    def qualify(self, local_id: str) -> str:
        return f"{self.flow}.{local_id}"

    def local(self, node_id: str) -> str:
        return node_id.removeprefix(f"{self.flow}.")

    @property
    def node_ids(self) -> list[str]:
        return [self.qualify(n) for n in self.labels]

    def predecessors(self, node_id: str) -> set[str]:
        return {self.qualify(a) for a, b in self.edges if self.qualify(b) == node_id}

    def label(self, node_id: str) -> str:
        local = self.local(node_id)
        return self.labels.get(local, local)

    def rules_for(self, node_id: str) -> list[str]:
        step = None if node_id == self.flow else self.local(node_id)
        return [r.text for r in self.rules if r.step == step]


class DesignError(ValueError):
    pass


def load_design(path: Path) -> Design:
    """Read a Mermaid flowchart file into a Design."""
    return parse_design(path.read_text(), str(path))


def parse_design(text: str, where: str = "design") -> Design:
    """Parse Mermaid flowchart text into a Design."""
    design = Design(flow="", source=text)
    for raw in text.splitlines():
        line = raw.strip()
        if match := _FLOW.match(line):
            design.flow = match.group(1)
            continue
        if match := _DECISION.match(line):
            step, topic, choice, origin, options = match.groups()
            design.decisions.append(Decision(
                step, topic.strip(), "" if choice.strip() == "?" else choice.strip(), origin or "",
                [o.strip() for o in options.split("|") if o.strip()] if options else [],
            ))
            continue
        if match := _CHECK.match(line):
            from espalier.expressions import ExpressionError, parse as parse_expression
            expr = match.group(2).strip()
            try:
                parse_expression(expr)
            except ExpressionError as exc:
                raise DesignError(f"{where}: {exc}") from None
            design.rules.append(DesignRule(match.group(1), f"check: {expr}", check=expr))
            continue
        if match := _DOES.match(line):
            design.does[match.group(1)] = [p.strip().lower() for p in match.group(2).split(",") if p.strip()]
            continue
        if match := _WRITES.match(line):
            paths = [p.strip() for p in match.group(2).split(",") if p.strip()]
            design.rules.append(DesignRule(match.group(1), writes_rule_text(paths), writes=paths))
            if not any(r.step is None and r.writes is not None for r in design.rules):
                design.rules.append(DesignRule(None, OUTSIDE_RULE, writes=[]))  # once a box declares writes, none happen between boxes
            continue
        if match := _RULE.match(line):
            design.rules.append(DesignRule(match.group(1), match.group(2).strip()))
            continue
        if match := _DIRECTIVE.match(line):
            design.directives.setdefault(match.group(1), []).extend(v.strip() for v in match.group(2).split(","))
            continue
        if line.startswith("%%"):
            design.comments.append(line[2:].strip())
            continue
        if line.startswith(("flowchart", "graph")):
            parts = line.split()
            design.direction = parts[1] if len(parts) > 1 else "LR"
            continue
        if not line or line.startswith(("classDef", "class ", "style ", "linkStyle")):
            continue
        arrows = _ARROW.findall(line)
        groups = [_parse_group(part, design, raw) for part in _ARROW.split(line)]
        for arrow, left, right in zip(arrows, groups, groups[1:]):
            label = arrow.split("|")[1].strip() if "|" in arrow else ""
            for a in left:
                for b in right:
                    if (a, b) not in design.edges:
                        design.edge_order.append((a, b))
                    design.edges.add((a, b))
                    if label:  # two labelled arrows between the same boxes keep both labels ("a · b")
                        known = edge_label_set(design.edge_labels.get((a, b)))
                        design.edge_labels[(a, b)] = LABEL_SEP.join(sorted(known | {label})) if known else label

    declared = {r.step for r in design.rules if r.writes is not None and r.step}
    if declared:  # once a design says what boxes write, a decision writes nothing unless it says otherwise
        for local, shape in design.shapes.items():
            if shape == "{" and local not in declared:
                design.rules.append(DesignRule(local, writes_rule_text(["nothing"]), writes=["nothing"], implicit=True))
    for value in design.directive_list("origin"):
        if value not in ORIGINS:
            raise DesignError(f"{where}: '%% origin: {value}' is not an origin Espalier knows. Use one of: {', '.join(ORIGINS)}.")
    if not design.flow:
        raise DesignError(f"{where}: missing '%% flow: <name>' line (it names the flow, e.g. '%% flow: checkout')")
    for step in design.does:
        if step not in design.labels:
            raise DesignError(f"{where}: '%% does {step}' names a step that isn't in the design")
    for rule in design.rules:
        if rule.step is not None and rule.step not in design.labels:
            raise DesignError(f"{where}: rule for unknown step '{rule.step}': {rule.text}")
    for decision in design.decisions:
        decision.origin = decision.origin or design.default_origin
        if decision.step is not None and decision.step not in design.labels:
            raise DesignError(f"{where}: decision for unknown step '{decision.step}': {decision.text()}")
    return design


def _parse_group(part: str, design: Design, raw: str) -> list[str]:
    """Parse ``A & B[Label]`` into node IDs, recording any labels and shapes."""
    ids: list[str] = []
    for ref in part.split("&"):
        match = _NODE.match(ref)
        if not match:
            raise DesignError(f"cannot read step {ref.strip()!r} in line {raw.strip()!r}")
        node_id, shape, label = match.group(1), match.group(2), match.group(3)
        if label:
            design.labels[node_id] = label.strip("\"' ")
            design.shapes[node_id] = shape
        else:
            design.labels.setdefault(node_id, node_id)
        ids.append(node_id)
    return ids


# --- writing ---------------------------------------------------------------------------


def render_mermaid(design: Design) -> str:
    """Write a design back out as canonical Mermaid text."""
    lines = [f"%% flow: {design.flow}"]
    lines += [f"%% {c}" for c in design.comments]
    for key, values in design.directives.items():
        if values:
            lines.append(f"%% {key}: {', '.join(values)}")
    for step, kinds in design.does.items():
        lines.append(f"%% does {step}: {', '.join(kinds)}")
    for rule in design.rules:
        if rule.writes is not None and (rule.step is None or rule.implicit):
            continue  # stands for the %% writes lines themselves, or for a decision's default
        if rule.check is not None:
            lines.append(f"%% check {rule.step}: {rule.check}" if rule.step else f"%% check: {rule.check}")
        elif rule.writes is not None:
            lines.append(f"%% writes {rule.step}: {', '.join(rule.writes)}")
        else:
            lines.append(f"%% rule {rule.step}: {rule.text}" if rule.step else f"%% rule: {rule.text}")
    for d in design.decisions:
        head = f"%% decision {d.step}:" if d.step else "%% decision:"
        tail = f" options: {' | '.join(d.options)}" if d.options else ""
        lines.append(f"{head} {d.topic} = {d.choice or '?'} ({d.origin}){tail}")
    lines.append(f"flowchart {design.direction}")
    connected = {n for edge in design.edges for n in edge}
    declared: set[str] = set()

    def ref(node_id: str) -> str:
        if node_id in declared:
            return node_id
        declared.add(node_id)
        open_, close = _SHAPES.get(design.shapes.get(node_id, "["), ("[", "]"))
        return f"{node_id}{open_}{design.labels.get(node_id, node_id)}{close}"

    for node_id in design.labels:
        if node_id not in connected:
            lines.append(f"    {ref(node_id)}")
    for a, b in design.edge_order:
        if (a, b) not in design.edges:
            continue
        label = design.edge_labels.get((a, b))
        arrow = f"-->|{label}|" if label else "-->"
        lines.append(f"    {ref(a)} {arrow} {ref(b)}")
    return "\n".join(lines) + "\n"


def slug(label: str) -> str:
    """A step ID from a label: 'Notify customer' -> 'notify_customer'."""
    text = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
    return text if text and not text[0].isdigit() else f"step_{text}"


# --- comparing ---------------------------------------------------------------------------


@dataclass
class DesignDiff:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    relabeled: list[tuple[str, str, str]] = field(default_factory=list)  # id, old, new
    edges_added: list[tuple[str, str]] = field(default_factory=list)
    edges_removed: list[tuple[str, str]] = field(default_factory=list)
    rules_added: list[DesignRule] = field(default_factory=list)
    rules_removed: list[DesignRule] = field(default_factory=list)
    directives_changed: list[str] = field(default_factory=list)
    edge_labels_changed: list[tuple[str, str, str]] = field(default_factory=list)  # a, b, new label
    shapes_changed: list[tuple[str, bool]] = field(default_factory=list)  # id, is now a decision
    decisions_changed: list[tuple[Decision | None, Decision | None]] = field(default_factory=list)  # old, new

    @property
    def empty(self) -> bool:
        return not any(vars(self).values())

    def summary(self, old: Design | None, new: Design) -> list[str]:
        def name(d: Design | None, n: str) -> str:
            return (d.labels.get(n) if d else None) or new.labels.get(n, n)

        out = [f"Add {'decision' if new.shapes.get(n) == '{' else 'step'} '{new.labels[n]}' ({n})" for n in self.added]
        out += [f"Remove step '{name(old, n)}' ({n})" for n in self.removed]
        out += [f"Rename step {n}: '{a}' → '{b}'" for n, a, b in self.relabeled]
        out += [f"Add arrow {name(old, a)} → {name(old, b)}" + (f" [{new.edge_labels[(a, b)]}]" if (a, b) in new.edge_labels else "")
                for a, b in self.edges_added]
        out += [f"Remove arrow {name(old, a)} → {name(old, b)}" for a, b in self.edges_removed]
        out += [f"Add rule{' on ' + name(old, r.step) if r.step else ''}: {r.text}" for r in self.rules_added]
        out += [f"Remove rule{' on ' + name(old, r.step) if r.step else ''}: {r.text}" for r in self.rules_removed]
        out += [f"Label arrow {name(old, a)} → {name(old, b)} '{label}'" for a, b, label in self.edge_labels_changed]
        out += [f"Make '{name(old, n)}' {'a decision' if d else 'a plain step'}" for n, d in self.shapes_changed]
        for was, now in self.decisions_changed:
            d = now or was
            assert d is not None
            on = f" for '{name(old, d.step)}'" if d.step else ""
            if now is None:
                out.append(f"Drop decision{on}: {d.topic}")
            elif now.origin == "open":
                out.append(f"Question{on}: {now.topic}?" + (f" (proposed: {now.choice})" if now.choice else ""))
            elif was is None or was.choice != now.choice:
                out.append(f"Decide{on}: {now.text()} ({_ORIGIN_WORDS[now.origin]})")
            else:
                out.append(f"Decision{on} '{now.topic}' is now {_ORIGIN_WORDS[now.origin]}")
        for k in self.directives_changed:
            if k == "nondeterministic":
                was = set(old.directive_list(k)) if old else set()
                now = set(new.directive_list(k))
                out += [f"Allow '{name(old, n)}' to vary for the same input" for n in sorted(now - was)]
                out += [f"Require '{name(old, n)}' to give the same result for the same input" for n in sorted(was - now)]
            else:
                out.append(f"Change the '{k}' setting")
        return out


def diff_designs(old: Design | None, new: Design) -> DesignDiff:
    """What changed from ``old`` (the built design) to ``new`` (the draft)."""
    if old is None:
        return DesignDiff(
            added=list(new.labels), edges_added=[e for e in new.edge_order if e in new.edges],
            rules_added=list(new.rules), directives_changed=sorted(new.directives),
            decisions_changed=[(None, d) for d in new.decisions],
        )
    old_decisions = {d.key: d for d in old.decisions}
    new_decisions = {d.key: d for d in new.decisions}
    old_rules = {(r.step, r.text) for r in old.rules}
    new_rules = {(r.step, r.text) for r in new.rules}
    return DesignDiff(
        added=[n for n in new.labels if n not in old.labels],
        removed=[n for n in old.labels if n not in new.labels],
        relabeled=[(n, old.labels[n], new.labels[n]) for n in new.labels if n in old.labels and old.labels[n] != new.labels[n]],
        edges_added=[e for e in new.edge_order if e not in old.edges],
        edges_removed=[e for e in old.edge_order if e not in new.edges],
        rules_added=[r for r in new.rules if (r.step, r.text) not in old_rules],
        rules_removed=[r for r in old.rules if (r.step, r.text) not in new_rules],
        directives_changed=sorted(
            k for k in set(old.directives) | set(new.directives)
            if old.directive_list(k) != new.directive_list(k)
        ),
        shapes_changed=[
            (n, new.shapes.get(n) == "{") for n in new.labels
            if n in old.labels and (old.shapes.get(n) == "{") != (new.shapes.get(n) == "{")
        ],
        edge_labels_changed=[
            (a, b, new.edge_labels.get((a, b), "")) for a, b in new.edge_order
            if (a, b) in old.edges and old.edge_labels.get((a, b), "") != new.edge_labels.get((a, b), "")
        ],
        decisions_changed=[
            (old_decisions.get(k), new_decisions.get(k)) for k in [*new_decisions, *[k for k in old_decisions if k not in new_decisions]]
            if (lambda a, b: a is None or b is None or (a.choice, a.origin, a.options) != (b.choice, b.origin, b.options))(
                old_decisions.get(k), new_decisions.get(k))
        ],
    )


_ORIGIN_WORDS = {"stated": "stated by you", "filled": "filled by the agent", "assumed": "assumed by the agent",
                 "open": "an open question"}


DIFF_STYLE = {
    "added": "fill:#e3f6e8,stroke:#1e8449,stroke-width:2px,stroke-dasharray:5 3,color:#000",
    "removed": "fill:#f6e3e3,stroke:#c0392b,stroke-width:1px,stroke-dasharray:2 2,color:#888",
    "changed": "fill:#fff3d6,stroke:#b9770e,stroke-width:2px,color:#000",
}


def diff_mermaid(old: Design | None, new: Design, extra_classes: dict[str, str] | None = None) -> str:
    """The draft drawn over the built design: new steps dashed green, removed ones faded red,
    changed ones amber; new arrows green, removed arrows red and dashed."""
    diff = diff_designs(old, new)
    merged = Design(flow=new.flow, direction=new.direction)
    merged.labels = dict(new.labels)
    merged.shapes = dict(new.shapes)
    merged.edge_labels = dict(new.edge_labels)
    merged.edge_order = list(new.edge_order)
    if old is not None:
        merged.edge_labels.update({e: l for e, l in old.edge_labels.items() if e not in new.edges})
        for n in diff.removed:
            merged.labels[n] = f"✕ {old.labels[n]}"
            merged.shapes[n] = old.shapes.get(n, "[")
        merged.edge_order += diff.edges_removed
    merged.edges = set(merged.edge_order)
    text = render_mermaid(merged).splitlines()
    body = [line for line in text if not line.startswith("%%")]
    changed = {n for n, _, _ in diff.relabeled} | {r.step for r in [*diff.rules_added, *diff.rules_removed] if r.step}
    styled = {"added": diff.added if old is not None else [], "removed": diff.removed,
              "changed": [n for n in changed if n in merged.labels and n not in diff.added]}
    for cls, style in DIFF_STYLE.items():
        body.append(f"    classDef {cls} {style}")
    for cls, css in (extra_classes or {}).items():
        body.append(f"    classDef {cls} {css}")
    for cls, nodes in styled.items():
        if nodes:
            body.append(f"    class {','.join(nodes)} {cls}")
    edge_index = {e: i for i, e in enumerate([e for e in merged.edge_order])}
    if old is not None:
        for e in diff.edges_added:
            body.append(f"    linkStyle {edge_index[e]} stroke:#1e8449,stroke-width:3px")
        for e in diff.edges_removed:
            body.append(f"    linkStyle {edge_index[e]} stroke:#c0392b,stroke-width:2px,stroke-dasharray:4 3")
    return "\n".join(body) + "\n"
