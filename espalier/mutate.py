"""Mutation testing: the compiler plants small bugs in each box's code and checks that the compile notices.

"It compiles" only means the rules held. Whether those rules could catch anything is a separate question,
and the agent that wrote the code usually wrote the rules too. This answers it without trusting anyone:
for each box, make small, real changes to its code (flip a comparison, shift a constant, delete a state
write, swap and/or), compile each changed copy, and report every change the compile did not notice.

A surviving change means: this box can be broken in this way and nothing in the design's rules will say so.
Deterministic: the same code and design give the same mutants, in the same order, with the same outcomes.
"""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from espalier.boundaries import _with_node_id

_CMP_SWAP = {ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Eq: ast.NotEq,
             ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In}
_CMP_TEXT = {ast.Gt: ">", ast.GtE: ">=", ast.Lt: "<", ast.LtE: "<=", ast.Eq: "==", ast.NotEq: "!=",
             ast.In: "in", ast.NotIn: "not in"}
_KEEP_CALLS = {"choose", "node", "output"}
HELPER = "helper:"  # mutants outside any box, in a function the boxes may call  # deleting these breaks the markers, not the behavior


@dataclass
class Mutant:
    index: int  # position among all sites in this file, in a fixed traversal order
    file: str  # relative to the code root
    line: int
    box: str
    kind: str  # compare | constant | delete | boolean
    change: str  # what was changed, in words
    outcome: str = ""  # killed | survived | crashed
    caught_by: str = ""  # the first problem the compile reported
    own_box: bool = False  # caught by a problem on the box the bug was planted in (not by something unrelated)


@dataclass
class MutationReport:
    flow: str
    baseline_ok: bool
    mutants: list[Mutant] = field(default_factory=list)
    note: str = ""

    @property
    def killed(self) -> int:
        return sum(m.outcome in ("killed", "crashed") for m in self.mutants)

    @property
    def killed_at_box(self) -> int:
        return sum(m.outcome == "killed" and m.own_box for m in self.mutants)

    def per_box(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for m in self.mutants:
            row = out.setdefault(m.box, {"total": 0, "killed": 0})
            row["total"] += 1
            row["killed"] += m.outcome in ("killed", "crashed")
        return out

    def to_json(self) -> dict[str, Any]:
        return {"flow": self.flow, "baseline_ok": self.baseline_ok, "note": self.note,
                "killed": self.killed, "killed_at_box": self.killed_at_box, "total": len(self.mutants), "per_box": self.per_box(),
                "mutants": [asdict(m) for m in self.mutants]}


def _box_of_decorators(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    for d in fn.decorator_list:
        if isinstance(d, ast.Call) and d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
            name = d.func.attr if isinstance(d.func, ast.Attribute) else getattr(d.func, "id", "")
            if name == "node":
                return d.args[0].value
    return None


def _call_name(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def _sites(tree: ast.Module) -> list[tuple[str, Any, Any, str, int, str]]:
    """Every place a mutant can go, inside a box, in a fixed order:
    (kind, holder, key, box, line, change). ``holder``/``key`` locate what to change."""
    out: list[tuple[str, Any, Any, str, int, str]] = []

    def expressions(e: ast.AST, box: str) -> None:
        protected: set[int] = set()
        for n in ast.walk(e):
            if isinstance(n, ast.Call) and _call_name(n) in _KEEP_CALLS - {"choose"}:
                protected |= {id(x) for x in ast.walk(n)}  # the markers themselves; a decision's condition stays fair game
        for n in ast.walk(e):
            if id(n) in protected:
                continue
            if isinstance(n, ast.Compare):
                for j, op in enumerate(n.ops):
                    if type(op) in _CMP_SWAP:
                        new = _CMP_TEXT[_CMP_SWAP[type(op)]]
                        out.append(("compare", n, j, box, n.lineno, f"`{_CMP_TEXT[type(op)]}` becomes `{new}` in `{ast.unparse(n)}`"))
            elif isinstance(n, ast.Constant) and type(n.value) is int:
                out.append(("constant", n, +1, box, n.lineno, f"`{n.value}` becomes `{n.value + 1}`"))
                out.append(("constant", n, -1, box, n.lineno, f"`{n.value}` becomes `{n.value - 1}`"))
            elif isinstance(n, ast.BoolOp):
                new = "or" if isinstance(n.op, ast.And) else "and"
                out.append(("boolean", n, None, box, n.lineno, f"`{'and' if new == 'or' else 'or'}` becomes `{new}` in `{ast.unparse(n)}`"))
                for j, operand in enumerate(n.values):
                    out.append(("drop", n, j, box, n.lineno, f"drop `{ast.unparse(operand)}` from `{ast.unparse(n)}`"))
            if isinstance(n, ast.Compare):
                for j, side in enumerate([n.left, *n.comparators]):
                    if isinstance(side, ast.Constant) and isinstance(side.value, str):
                        out.append(("string", side, None, box, n.lineno, f"`{side.value!r}` becomes `{side.value + '~'!r}` in `{ast.unparse(n)}`"))
            if isinstance(n, ast.IfExp) and not _is_choose(n.test):
                out.append(("negate", n, None, box, n.lineno, f"`{ast.unparse(n.test)}` becomes `not ({ast.unparse(n.test)})`"))

    def deletable(st: ast.stmt) -> bool:
        if isinstance(st, ast.AugAssign):
            return True
        if isinstance(st, ast.Assign):
            return any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in st.targets)
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
            return isinstance(st.value.func, ast.Attribute) and _call_name(st.value) not in _KEEP_CALLS
        return False

    def statements(body: list[ast.stmt], box: str | None) -> None:
        for i, st in enumerate(body):
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = _box_of_decorators(st)
                if inner:
                    statements(st.body, inner)
                elif box is None and not st.name.startswith("__"):
                    statements(st.body, HELPER + st.name)  # code the boxes lean on is as breakable as the boxes
                continue
            if isinstance(st, ast.ClassDef):
                statements(st.body, None)
                continue
            if isinstance(st, (ast.With, ast.AsyncWith)):
                statements(st.body, _with_node_id(st) or box)
                continue
            if box is not None and isinstance(st, (ast.If, ast.While, ast.Assert)) and not _is_choose(st.test):
                out.append(("negate", st, None, box, st.lineno, f"`{ast.unparse(st.test)}` becomes `not ({ast.unparse(st.test)})`"))
            if box is not None and deletable(st):
                out.append(("delete", body, i, box, st.lineno, f"delete `{ast.unparse(st)}`"))
            for _name, value in ast.iter_fields(st):
                if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                    statements(value, box)
                elif isinstance(value, list):
                    for v in value:
                        if isinstance(v, ast.excepthandler):
                            statements(v.body, box)
                        elif isinstance(v, ast.AST) and box is not None:
                            expressions(v, box)
                elif isinstance(value, ast.AST) and box is not None:
                    expressions(value, box)

    statements(tree.body, None)
    return out


def _is_choose(e: ast.expr) -> bool:
    return isinstance(e, ast.Call) and _call_name(e) in _KEEP_CALLS


def find_mutants(code_root: Path) -> list[Mutant]:
    mutants = []
    for file in sorted(code_root.rglob("*.py")):
        if "__pycache__" in file.parts:
            continue
        try:
            tree = ast.parse(file.read_text())
        except SyntaxError:
            continue
        rel = file.relative_to(code_root).as_posix()
        for k, (kind, _h, _k, box, line, change) in enumerate(_sites(tree)):
            mutants.append(Mutant(index=k, file=rel, line=line, box=box, kind=kind, change=change))
    return mutants


def mutated_source(source: str, index: int) -> str:
    tree = ast.parse(source)
    kind, holder, key, *_ = _sites(tree)[index]
    if kind == "compare":
        holder.ops[key] = _CMP_SWAP[type(holder.ops[key])]()
    elif kind == "constant":
        holder.value = holder.value + key
    elif kind == "boolean":
        holder.op = ast.Or() if isinstance(holder.op, ast.And) else ast.And()
    elif kind == "delete":
        holder[key] = ast.Pass()
    elif kind == "drop":
        rest = [v for j, v in enumerate(holder.values) if j != key]
        holder.values = rest if len(rest) > 1 else rest + [ast.Constant(isinstance(holder.op, ast.And))]
    elif kind == "string":
        holder.value = holder.value + "~"
    elif kind == "negate":
        holder.test = ast.UnaryOp(op=ast.Not(), operand=holder.test)
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def choose(mutants: list[Mutant], boxes: set[str], per_box: int, limit: int) -> list[Mutant]:
    """A spread of mutants: for each box of the design, up to ``per_box``, alternating kinds."""
    picked: list[Mutant] = []
    boxes = set(boxes) | {m.box for m in mutants if m.box.startswith(HELPER)}
    for box in sorted(boxes):
        mine = [m for m in mutants if m.box == box]
        by_kind: dict[str, list[Mutant]] = {}
        for m in mine:
            by_kind.setdefault(m.kind, []).append(m)
        order = ["delete", "compare", "negate", "constant", "drop", "string", "boolean"]
        round_robin: list[Mutant] = []
        while any(by_kind.values()) and len(round_robin) < per_box:
            for kind in order:
                if by_kind.get(kind) and len(round_robin) < per_box:
                    round_robin.append(by_kind[kind].pop(0))
        picked += round_robin
    return picked[:limit]


def run_mutation(*, flow: str, project_root: Path, design: Path, code: Path, extra: list[str], python: str,
                 env: dict[str, str], cases: int, boxes: set[str], per_box: int = 6, limit: int = 60,
                 timeout: int = 120) -> MutationReport:
    """Compile once as-is (it must compile), then once per mutant on a scratch copy of the project."""
    report = MutationReport(flow=flow, baseline_ok=False)
    with tempfile.TemporaryDirectory(prefix="esp-mutate-") as tmp:
        copy = Path(tmp) / "project"
        shutil.copytree(project_root, copy, ignore=shutil.ignore_patterns(".git", ".espalier", "__pycache__", ".venv", "node_modules"))
        rel = lambda p: copy / Path(p).resolve().relative_to(project_root.resolve())  # noqa: E731
        args = [python, "-m", "espalier", "compile", "--design", str(rel(design)), "--code", str(rel(code)),
                "--cases", str(cases), "--no-replay", "--out", str(Path(tmp) / "out")]
        for i in range(0, len(extra), 2):
            args += [extra[i], str(rel(extra[i + 1]))]
        run_env = {**env, "PYTHONPATH": env.get("PYTHONPATH", "").replace(str(project_root), str(copy))}

        problems: list[str] = []

        def compile_once() -> tuple[int, str]:
            problems.clear()
            try:
                done = subprocess.run(args, cwd=copy, capture_output=True, text=True, env=run_env, timeout=timeout)
            except subprocess.TimeoutExpired:
                return 2, "the compile timed out (an infinite loop?)"
            summary = Path(tmp) / "out" / "receipt.json"
            if summary.exists():
                problems.extend(json.loads(summary.read_text()).get("problems", []))
            return done.returncode, (problems[0] if problems else "") or (done.stderr.strip().splitlines() or [""])[-1]

        code_copy = rel(code)
        base, why = compile_once()
        if base != 0:
            report.note = f"the project does not compile as it is, so mutants would prove nothing: {why}"
            return report
        report.baseline_ok = True
        mutants = choose(find_mutants(code_copy), boxes, per_box, limit)
        for m in mutants:
            target = code_copy / m.file
            original = target.read_text()
            try:
                target.write_text(mutated_source(original, m.index))
                status, why = compile_once()
            finally:
                target.write_text(original)
            m.outcome = "survived" if status == 0 else ("killed" if status == 1 else "crashed")
            m.caught_by = "" if status == 0 else why[:240]
            mine = [p for p in problems if f"({m.box})" in p or p.startswith(m.box)]
            m.own_box = bool(mine)
            if mine:
                m.caught_by = mine[0][:240]
            report.mutants.append(m)
    return report


HINTS = {
    "constant": "No case sits right at this limit: add cases at the number the rule names and one either side.",
    "compare": "No case sits exactly on this comparison's edge: add a case equal to the limit.",
    "delete": "No rule notices when this write is gone: say in a rule what this box must write (if that state is not "
              "in the harness's watch(...), add it there first, or no rule can see it).",
    "boolean": "No case tells these conditions apart: add a case where only one of them holds.",
    "drop": "No case needs this part of the condition: add a case where only this part decides, or remove it if the design doesn't ask for it.",
    "string": "No case depends on this exact value: add a case with it and one without, or remove it if the design doesn't ask for it.",
    "negate": "No case notices when this condition flips: add cases on both sides of it, or remove it if the design doesn't ask for it.",
}


def hint(kind: str) -> str:
    return HINTS.get(kind, "")


def render_markdown(report: MutationReport, labels: dict[str, str]) -> str:
    if not report.baseline_ok:
        return f"# Mutation test: `{report.flow}`\n\n{report.note}\n"
    total = len(report.mutants)
    lines = [f"# Mutation test: `{report.flow}`", "",
             f"**{report.killed} of {total} planted bugs were caught by the compile**"
             + (f" ({round(100 * report.killed / total)}%)" if total else "")
             + f", {report.killed_at_box} of them by a problem on the box the bug was planted in", "",
             "| Box | Caught | Bugs that got through |", "|---|---|---|"]
    for box, row in sorted(report.per_box().items()):
        survivors = [f"{m.change} ({m.file}:{m.line}): {hint(m.kind)}" for m in report.mutants if m.box == box and m.outcome == "survived"]
        lines.append(f"| {labels.get(box, box)} | {row['killed']}/{row['total']} | {'; '.join(survivors) or '—'} |")
    lines += ["", "A bug that got through means: this box can break in that way and no rule in the design says so. "
              "Add or sharpen a rule on that box (what it must write, and when)."]
    return "\n".join(lines) + "\n"
