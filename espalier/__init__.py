"""Espalier: design differently, write code differently, and compile for deterministic behavior.

The behavior compiler runs code written against a design and verifies it does what the design says."""
from espalier.annotate import choose, node, override
from espalier.rules import NOT_APPLICABLE, rule

__all__ = ["NOT_APPLICABLE", "choose", "node", "override", "rule"]
