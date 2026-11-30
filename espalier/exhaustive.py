"""Exhaustiveness: every arrow out of a decision can be chosen by its code, and the code chooses no arrow
the design doesn't have.

Borrowed from pattern-match exhaustiveness checking (Rust, OCaml, Elm): the compiler proves from the code
alone, without running it, that each case is handled. Here the "cases" are a decision's labeled arrows and
the "handlers" are the ``choose("label")`` calls in that decision's code.

Deterministic and static. A ``choose(variable)`` whose label isn't written in the code (for example
``choose(outcome)``) can't be judged statically; that decision is left to the recorded runs.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from espalier.design import Design, edge_label_set


@dataclass
class Choices:
    labels: set[str] = field(default_factory=set)  # every label the code can pass to choose(...)
    dynamic: bool = False  # some choose(...) takes a label computed at run time
    where: str = ""  # file:line of the first choose(...)


def _label_literals(arg: ast.expr) -> tuple[set[str], bool]:
    """The labels an expression can evaluate to, if they are all written in the code."""
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return {arg.value}, False
    if isinstance(arg, ast.IfExp):
        a, da = _label_literals(arg.body)
        b, db = _label_literals(arg.orelse)
        return a | b, da or db
    if isinstance(arg, ast.BoolOp):
        out, dyn = set(), False
        for v in arg.values:
            s, d = _label_literals(v)
            out, dyn = out | s, dyn or d
        return out, dyn
    return set(), True


def _node_id(call: ast.expr) -> str | None:
    if isinstance(call, ast.Call) and call.args and isinstance(call.args[0], ast.Constant) \
            and isinstance(call.args[0].value, str):
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        if name == "node":
            return call.args[0].value
    return None


def find_choices(code_root: Path) -> dict[str, Choices]:
    found: dict[str, Choices] = {}
    if not code_root.exists():
        return found
    files = sorted(code_root.rglob("*.py")) if code_root.is_dir() else [code_root]
    for path in files:
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        rel = path.name if not code_root.is_dir() else path.relative_to(code_root).as_posix()

        def visit(node: ast.AST, box: str | None) -> None:
            for child in ast.iter_child_nodes(node):
                inner = box
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inner = next((i for d in child.decorator_list if (i := _node_id(d))), None)
                elif isinstance(child, (ast.With, ast.AsyncWith)):
                    inner = next((i for it in child.items if (i := _node_id(it.context_expr))), box)
                if isinstance(child, ast.Call) and box is not None and child.args:
                    name = child.func.attr if isinstance(child.func, ast.Attribute) else getattr(child.func, "id", "")
                    if name == "choose":
                        labels, dynamic = _label_literals(child.args[0])
                        c = found.setdefault(box, Choices(where=f"{rel}:{child.lineno}"))
                        c.labels |= labels
                        c.dynamic = c.dynamic or dynamic
                visit(child, inner)

        visit(tree, None)
    return found


def check_exhaustive(design: Design, code_root: Path) -> dict[str, list[str]]:
    """Problems per decision box: arrows no code path can choose, and labels the code chooses that no
    arrow has."""
    choices = find_choices(code_root)
    problems: dict[str, list[str]] = {}
    for local in design.labels:
        arrows = {x for e in design.edges if e[0] == local for x in edge_label_set(design.edge_labels.get(e))}
        if len(arrows) < 2 and design.shapes.get(local) != "{":
            continue
        found = choices.get(design.qualify(local))
        if found is None:
            continue  # no choose(...) written: the recorded runs report a decision that never says where it goes
        mine: list[str] = []
        extra = sorted(found.labels - arrows)
        if extra:
            mine.append(f"the code can choose {', '.join(repr(x) for x in extra)} ({found.where}), but no arrow out of "
                        f"it is labeled that way. Label an arrow {', '.join(repr(x) for x in extra)}, or fix the code.")
        if not found.dynamic:
            never = sorted(arrows - found.labels)
            if never:
                mine.append(f"the {', '.join(repr(x) for x in never)} arrow can never be taken: no code in this decision "
                            f"chooses it ({found.where}). Handle that case in the code, or remove the arrow.")
        if mine:
            problems[design.qualify(local)] = mine
    return problems
