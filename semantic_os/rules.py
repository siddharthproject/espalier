"""Behavior rules attached to design nodes.

A rule is checked against every recorded run of its node. It returns ``None`` when the
run satisfies it, or a short counterexample describing the violation.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from semantic_os.annotate import Span


NOT_APPLICABLE = "__not_applicable__"
"""Return this from a rule when the run is not a case the rule is about (e.g. a member-only
rule on a non-member). It is counted separately, so "applied to 40 of 100 runs" is visible."""


@dataclass
class RunContext:
    """What a rule can see.

    ``span``: this run of the step (``inputs``, ``output``, ``error``, ``branch``).
    ``root``: the whole flow run it belongs to. ``world``: what the harness returned.
    ``failed``: True when the step raised; ``output`` is then None and ``span.error`` says why.
    Rules run on failed runs too, because failure paths are where rules matter most.
    """

    span: Span
    root: Span | None
    world: Any

    @property
    def failed(self) -> bool:
        return self.span.error is not None

    @property
    def inputs(self) -> dict[str, Any]:
        return self.span.inputs

    @property
    def output(self) -> Any:
        return self.span.output


RuleFn = Callable[[RunContext], "str | None | Any"]


@dataclass
class Rule:
    node_id: str
    description: str
    fn: RuleFn


_registry: list[Rule] = []


def rule(node_id: str, description: str) -> Callable[[RuleFn], RuleFn]:
    """Register a behavior rule for a design node."""

    def register(fn: RuleFn) -> RuleFn:
        _registry.append(Rule(node_id=node_id, description=description, fn=fn))
        return fn

    return register


def take_registered() -> list[Rule]:
    """Return and clear the rules registered so far."""
    rules = list(_registry)
    _registry.clear()
    return rules
