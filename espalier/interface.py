"""The interface of the code: what a verifier may see without seeing how the code works.

Builder/tester isolation needs a line between them. The verifier writes the checks (rule definitions,
the harness) from the design. To call the code it needs names and signatures; to judge it, nothing more.
So this keeps every class (with its annotated fields), every function and method signature, every
``@node(...)`` marker and docstring, and drops every body. Module-level constants are dropped too: a
limit like ``LARGE = 50000`` is a choice the builder made, and the verifier's rule should come from the
design ("more than 50000 goes to review"), not from the code.

Deterministic: the same code gives the same interface, byte for byte.
"""
from __future__ import annotations

import ast
from pathlib import Path


def _strip(body: list[ast.stmt], keep_fields: bool) -> list[ast.stmt]:
    out: list[ast.stmt] = []
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        out.append(body[0])
    for st in body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(_function(st))
        elif isinstance(st, ast.ClassDef):
            out.append(_class(st))
        elif keep_fields and isinstance(st, ast.AnnAssign):
            out.append(ast.AnnAssign(target=st.target, annotation=st.annotation, value=None, simple=st.simple))
    return out


def _function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.stmt:
    body = _strip(fn.body, keep_fields=False)
    body = [b for b in body if isinstance(b, ast.Expr)] + [ast.Expr(ast.Constant(Ellipsis))]
    fn = type(fn)(**{**{f: getattr(fn, f) for f in fn._fields}, "body": body})
    return fn


def _class(cls: ast.ClassDef) -> ast.stmt:
    body = _strip(cls.body, keep_fields=True) or [ast.Expr(ast.Constant(Ellipsis))]
    return ast.ClassDef(**{**{f: getattr(cls, f) for f in cls._fields}, "body": body})


def interface_of(source: str) -> str:
    tree = ast.parse(source)
    keep: list[ast.stmt] = []
    for st in tree.body:
        if isinstance(st, (ast.Import, ast.ImportFrom)):
            keep.append(st)
        elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            keep.append(_function(st))
        elif isinstance(st, ast.ClassDef):
            keep.append(_class(st))
    if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(getattr(tree.body[0], "value", None), ast.Constant):
        keep.insert(0, tree.body[0])
    return ast.unparse(ast.fix_missing_locations(ast.Module(body=keep, type_ignores=[]))) + "\n"


def interface(code_root: Path) -> str:
    """The interface of every Python file under ``code_root``, one section per file."""
    parts = ["# The interface of the code: signatures, markers and docstrings only. Bodies are hidden on purpose.\n"]
    for file in sorted(code_root.rglob("*.py")):
        if "__pycache__" in file.parts:
            continue
        try:
            text = interface_of(file.read_text())
        except SyntaxError as exc:
            text = f"# (does not parse: {exc.msg}, line {exc.lineno})\n"
        if text.strip():
            rel = file.relative_to(code_root.parent)
            module = ".".join(rel.with_suffix("").parts).removesuffix(".__init__")
            parts.append(f"\n# ==== {rel.as_posix()} · import it as: import {module} (from the project folder) ====\n{text}")
    return "".join(parts)
