"""Rules written in the design as expressions: ``%% check <box>: <expression>``.

Borrowed from contract languages (Dafny's ensures-clauses, Liquid Haskell's refinements): a rule is a
small, side-effect-free expression the compiler reads and evaluates itself, so nobody writes a Python
definition for it and the compiler can reason about it.

What an expression can use, for one run of its box:
  - the box's arguments by name (``request``, ``amount`` …), ``output``, ``failed``
  - ``before`` / ``after``: the watched state when the box started / finished (``watch(...)`` in the harness)
  - ``root``: the whole flow run (``root.inputs``, ``root.output``, ``root.before``, ``root.after``)
  - ``world``: what the harness returned
  - ``len abs min max sum all any set sorted round``; dict keys also read as attributes (``before.ledger``)
No assignments, no calls to anything else, no dunder attributes.

Boundaries come from the same expressions (the idea of deriving test cases from a solver's view of the
conditions, as KLEE and other symbolic-execution tools do): every comparison against a whole number, such as
``request.amount_cents > 0``, names an edge; the compiler requires that some run sat on each side of it.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any

SAFE_CALLS = {"len": len, "abs": abs, "min": min, "max": max, "sum": sum, "all": all, "any": any,
              "set": set, "sorted": sorted, "round": round}
_ALLOWED = (ast.Expression, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.IfExp, ast.Call, ast.Name,
            ast.Attribute, ast.Subscript, ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.Load,
            ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv,
            ast.Mod, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
            ast.GeneratorExp, ast.ListComp, ast.comprehension, ast.Store, ast.Slice, ast.keyword)


class ExpressionError(ValueError):
    pass


def parse(text: str) -> ast.Expression:
    """Parse and vet an expression: only reading, comparing and the safe helpers."""
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as exc:
        raise ExpressionError(f"`{text}` is not an expression ({exc.msg})") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > 2000:
        raise ExpressionError("this expression is far too large for a check; split it into several checks")
    for n in nodes:
        if not isinstance(n, _ALLOWED):
            raise ExpressionError(f"`{text}` uses {type(n).__name__}, which a check can't (checks only read and compare)")
        if isinstance(n, ast.Attribute) and n.attr.startswith("_"):
            raise ExpressionError(f"`{text}` reads `{n.attr}`; checks can't read private or dunder attributes")
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mult) and any(
                isinstance(side, ast.Constant) and isinstance(side.value, (int, float)) and abs(side.value) > 10_000
                for side in (n.left, n.right)):
            raise ExpressionError(f"`{text}` multiplies by a number above 10,000; a check only reads and compares, so that can't be what it means")
        if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in SAFE_CALLS):
            raise ExpressionError(f"`{text}` calls `{ast.unparse(n.func)}`; checks may only call {', '.join(sorted(SAFE_CALLS))}")
    return tree


class View:
    """Lets ``before.ledger`` read a dict key the way ``before.orders`` reads an attribute."""

    __slots__ = ("_v",)

    def __init__(self, value: Any) -> None:
        object.__setattr__(self, "_v", value)

    def __getattr__(self, name: str) -> Any:
        v = object.__getattribute__(self, "_v")
        if isinstance(v, dict) and name in v:
            return wrap(v[name])
        return wrap(getattr(v, name))

    def __getitem__(self, key: Any) -> Any:
        return wrap(object.__getattribute__(self, "_v")[unwrap(key)])

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_v"))

    def __iter__(self):  # noqa: ANN204
        return (wrap(x) for x in object.__getattribute__(self, "_v"))

    def __contains__(self, item: Any) -> bool:
        return unwrap(item) in object.__getattribute__(self, "_v")

    def __eq__(self, other: Any) -> bool:
        return object.__getattribute__(self, "_v") == unwrap(other)

    def __hash__(self) -> int:
        return hash(repr(object.__getattribute__(self, "_v")))

    def __repr__(self) -> str:
        return repr(object.__getattribute__(self, "_v"))


def wrap(v: Any) -> Any:
    if isinstance(v, (str, int, float, bool, type(None), View)):
        return v
    return View(v)


def unwrap(v: Any) -> Any:
    return object.__getattribute__(v, "_v") if isinstance(v, View) else v


def env(ctx: Any) -> dict[str, Any]:
    root = ctx.root
    names: dict[str, Any] = {k: wrap(v) for k, v in (ctx.inputs or {}).items()}
    names.update(output=wrap(ctx.output), failed=ctx.failed, before=wrap(ctx.before), after=wrap(ctx.after),
                 world=wrap(ctx.world),
                 root=View({"inputs": root.inputs, "output": root.output, "before": root.before, "after": root.after})
                 if root is not None else None)
    return names


def evaluate(tree: ast.Expression, names: dict[str, Any]) -> Any:
    return unwrap(eval(compile(tree, "<check>", "eval"), {"__builtins__": {}, **SAFE_CALLS}, names))  # noqa: S307


@dataclass
class Edge:
    side: str  # the expression whose value sits on one side of the limit, e.g. "request.amount_cents"
    limit: int
    op: str
    need: tuple[int, int]  # the two values on either side of the edge that some run must reach


_OPS = {ast.Gt: ">", ast.GtE: ">=", ast.Lt: "<", ast.LtE: "<=", ast.Eq: "==", ast.NotEq: "!="}
_FLIP = {">": "<", ">=": "<=", "<": ">", "<=": ">=", "==": "==", "!=": "!="}


def edges(tree: ast.Expression) -> list[Edge]:
    """Each comparison against a whole number, with the two values that sit either side of it."""
    out: list[Edge] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Compare) or len(n.ops) != 1 or type(n.ops[0]) not in _OPS:
            continue
        left, right, op = n.left, n.comparators[0], _OPS[type(n.ops[0])]
        if _int(right) is not None and _int(left) is None:
            side, limit = left, _int(right)
        elif _int(left) is not None and _int(right) is None:
            side, limit, op = right, _int(left), _FLIP[op]
        else:
            continue
        need = {">": (limit, limit + 1), "<=": (limit, limit + 1), ">=": (limit - 1, limit), "<": (limit - 1, limit),
                "==": (limit, limit + 1), "!=": (limit, limit + 1)}[op]
        out.append(Edge(ast.unparse(side), limit, op, need))
    return out


def _int(e: ast.expr) -> int | None:
    if isinstance(e, ast.Constant) and type(e.value) is int:
        return e.value
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.USub) and isinstance(e.operand, ast.Constant) \
            and type(e.operand.value) is int:
        return -e.operand.value
    return None
