"""Import a project that was built outside Espalier.

The project already works; what it lacks is everything Espalier keeps beside the code: a design, markers that
tie the code to it, a harness and a configuration. This builds those from the code itself, deterministically
(no LLM), without changing what the code does:

1. Read: every function and method, what it calls, and the project's tests (syntax trees only).
2. Entry: the function the tests call that reaches the most of the project (or the one you name).
3. Sketch: the entry is the flow; the project functions it calls are its boxes; a box that calls more project
   functions gets an inner layer of its own. Arrows join calls that always run one after another.
   Everything is marked `%% origin: observed`: found in the code, not yet confirmed by you.
4. Markers: one `@node("...")` line above each function. The originals are backed up first, the project's
   tests run before and after, and if anything changes the markers are taken out again.
5. Harness: the project's own tests become the compile's cases.

Rules are left to you: each box that changes state gets an open question ("what must it write?") instead of
an invented rule.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

SKIP_DIRS = {".git", ".venv", "venv", "env", ".env", "node_modules", "__pycache__", "build", "dist", ".espalier",
             ".tox", ".mypy_cache", ".pytest_cache", "site-packages", ".idea", ".vscode", "esp-out"}


@dataclass
class Func:
    key: str  # "src/refunds.py::RefundService.handle"
    file: str  # relative to the project
    qualname: str  # "RefundService.handle"
    name: str  # "handle"
    line: int  # the def line (1-based)
    indent: str  # the def's indentation
    first_line: int  # the line where its first decorator starts, or the def
    calls: list[str] = field(default_factory=list)  # keys of project functions it calls, in source order
    straight: list[str] = field(default_factory=list)  # ...of those, the ones called unconditionally, in order
    marked: str | None = None  # an existing @node(...) id
    changes_state: bool = False
    may_stop: bool = False  # it can return before calling every project function it calls


@dataclass
class Box:
    node_id: str  # "refunds.decide" or, inside a layer, "refunds.decide.call_gateway"
    label: str
    func: str  # Func.key
    file: str
    line: int


@dataclass
class ImportPlan:
    root: str
    flow: str
    code: str  # the code folder, relative to the project ("src", or "." when code sits at the top)
    tests: list[str]
    entry: str | None  # Func.key
    entry_candidates: list[dict]
    designs: dict[str, str] = field(default_factory=dict)  # relative path -> design text
    boxes: list[Box] = field(default_factory=list)
    markers: list[dict] = field(default_factory=list)  # {file, line, node_id, function}
    notes: list[str] = field(default_factory=list)
    already_project: bool = False
    todo: list[str] = field(default_factory=list)  # what is left for a person after the import

    def to_json(self) -> dict:
        return asdict(self)


def _own_files(root: Path) -> tuple[set[str], set[str]]:
    """When the folder is already an Espalier project: its checks (files) and its designs folder, which are
    Espalier's, not the project's code."""
    for name in ("espalier.json", "semantic-os.json"):
        if (root / name).is_file():
            try:
                cfg = json.loads((root / name).read_text())
            except ValueError:
                cfg = {}
            files = {str(cfg.get(k, d)).strip("/") for k, d in (("rules", "checks/rules.py"), ("harness", "checks/harness.py"),
                                                                ("steps", "checks/steps.py"))}
            return files, {str(cfg.get("designs", "design")).strip("/")}
    return set(), set()


def _py_files(root: Path) -> list[Path]:
    """The project's Python code: not its virtualenvs and caches, not Espalier's own files (designs, checks), and
    not the code of other Espalier projects nested elsewhere. A nested project inside this project's own code
    folder (a mistaken import there) counts as code, minus its Espalier files."""
    own_files, own_dirs = _own_files(root)
    code_dir = ""
    for name in ("espalier.json", "semantic-os.json"):
        if (root / name).is_file():
            try:
                code_dir = str(json.loads((root / name).read_text()).get("code", "")).strip("/.")
            except ValueError:
                pass
    nested: list[Path] = []
    for marker in ("espalier.json", "semantic-os.json"):
        nested += [m.parent for m in root.rglob(marker) if m.parent != root
                   and not any(part in SKIP_DIRS for part in m.relative_to(root).parts)]
    skipped: set[Path] = set()  # whole nested projects elsewhere
    skipped_files: set[Path] = set()  # Espalier's own files inside nested projects in the code folder
    skipped_dirs: set[Path] = set()
    for n in nested:
        inside_code = bool(code_dir) and (n == root / code_dir or (root / code_dir) in n.parents)
        if inside_code:
            files, dirs = _own_files(n)
            skipped_files |= {n / f for f in files}
            skipped_dirs |= {n / d for d in dirs}
        else:
            skipped.add(n)
    out = []
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts[:-1]):
            continue
        if rel.as_posix() in own_files or rel.parts[0] in own_dirs:
            continue
        if any(n in p.parents for n in skipped) or p in skipped_files or any(d in p.parents for d in skipped_dirs):
            continue
        out.append(p)
    return out


def enclosing_project(folder: Path) -> Path | None:
    """The Espalier project this folder sits inside (not the folder itself), if any."""
    for parent in folder.resolve().parents:
        if (parent / "espalier.json").is_file() or (parent / "semantic-os.json").is_file():
            return parent
    return None


def _is_test(rel: Path) -> bool:
    return any(part in ("tests", "test") for part in rel.parts[:-1]) or rel.name.startswith("test_") \
        or rel.name.endswith("_test.py") or rel.name == "conftest.py"


def _node_id_of(decorators: list[ast.expr]) -> str | None:
    for d in decorators:
        if isinstance(d, ast.Call) and d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
            name = d.func.attr if isinstance(d.func, ast.Attribute) else getattr(d.func, "id", "")
            if name == "node":
                return d.args[0].value
    return None


def _read(root: Path) -> tuple[dict[str, Func], list[Path], list[Path], dict[str, ast.Module]]:
    funcs: dict[str, Func] = {}
    code_files, test_files, trees = [], [], {}
    for path in _py_files(root):
        rel = path.relative_to(root)
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        trees[rel.as_posix()] = tree
        if _is_test(rel):
            test_files.append(rel)
            continue
        code_files.append(rel)
        lines = path.read_text().splitlines()

        def add(fn: ast.FunctionDef | ast.AsyncFunctionDef, owner: str | None) -> None:
            qual = f"{owner}.{fn.name}" if owner else fn.name
            first = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
            text = lines[fn.lineno - 1]
            funcs[f"{rel.as_posix()}::{qual}"] = Func(
                key=f"{rel.as_posix()}::{qual}", file=rel.as_posix(), qualname=qual, name=fn.name, line=fn.lineno,
                indent=text[: len(text) - len(text.lstrip())], first_line=first, marked=_node_id_of(fn.decorator_list))

        for st in tree.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(st, None)
            elif isinstance(st, ast.ClassDef):
                for sub in st.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        add(sub, st.name)
    return funcs, code_files, test_files, trees


def _resolve_calls(funcs: dict[str, Func], trees: dict[str, ast.Module]) -> None:
    by_module_name: dict[tuple[str, str], str] = {}
    by_method: dict[tuple[str, str], str] = {}  # (file, Class.method)
    names_anywhere: dict[str, list[str]] = {}
    for f in funcs.values():
        if "." in f.qualname:
            by_method[(f.file, f.qualname)] = f.key
        else:
            by_module_name[(f.file, f.name)] = f.key
        names_anywhere.setdefault(f.name, []).append(f.key)

    for file, tree in trees.items():
        imported: dict[str, str] = {}  # local name -> function key, from "from x import f"
        for st in ast.walk(tree):
            if isinstance(st, ast.ImportFrom) and st.module:
                for alias in st.names:
                    for f in funcs.values():
                        if "." not in f.qualname and f.name == alias.name and \
                                f.file.removesuffix(".py").replace("/", ".").endswith(st.module.split(".")[-1]):
                            imported[alias.asname or alias.name] = f.key

        def visit(node: ast.AST, owner: str | None) -> None:
            for st in getattr(node, "body", []):
                if isinstance(st, ast.ClassDef):
                    visit(st, st.name)
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = f"{file}::{owner + '.' if owner else ''}{st.name}"
                    if key in funcs:
                        _calls_in(funcs[key], st, owner, file, by_module_name, by_method, imported)

        visit(tree, None)


def _calls_in(func: Func, fn: ast.AST, owner: str | None, file: str, by_module_name: dict, by_method: dict,
              imported: dict) -> None:
    def target(call: ast.Call) -> str | None:
        f = call.func
        if isinstance(f, ast.Name):
            return by_module_name.get((file, f.id)) or imported.get(f.id)
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls") and owner:
            return by_method.get((file, f"{owner}.{f.attr}"))
        return None

    def calls_of(node: ast.AST) -> list[str]:
        out = []
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and (k := target(n)) and k != func.key:
                out.append((n.lineno, n.col_offset, k))
        return [k for _l, _c, k in sorted(out)]

    seen: list[str] = []
    for k in calls_of(fn):
        if k not in seen:
            seen.append(k)
    func.calls = seen
    straight: list[str] = []
    for st in getattr(fn, "body", []):  # statements at the top of the body run every time (until a return)
        if isinstance(st, (ast.If, ast.For, ast.While, ast.Try, ast.With, ast.AsyncFor, ast.AsyncWith, ast.Match)):
            continue
        for k in calls_of(st):
            if k not in straight:
                straight.append(k)
    func.straight = straight
    func.may_stop = any(isinstance(n, ast.Return) for n in ast.walk(fn)) or len(straight) < len(seen)
    for n in ast.walk(fn):
        if isinstance(n, (ast.AugAssign, ast.Assign)) and any(
                isinstance(t, (ast.Subscript, ast.Attribute)) for t in getattr(n, "targets", [getattr(n, "target", None)])):
            func.changes_state = True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in (
                "append", "extend", "insert", "update", "pop", "remove", "clear", "add", "discard", "setdefault"):
            func.changes_state = True


def _reach(funcs: dict[str, Func], start: str, limit: int = 200) -> list[str]:
    seen, queue = [start], [start]
    while queue and len(seen) < limit:
        for k in funcs[queue.pop(0)].calls:
            if k not in seen:
                seen.append(k)
                queue.append(k)
    return seen


def _entry_candidates(funcs: dict[str, Func], trees: dict[str, ast.Module], tests: list[Path]) -> list[dict]:
    called_by_tests: dict[str, int] = {}
    for rel in tests:
        for n in ast.walk(trees[rel.as_posix()]):
            if isinstance(n, ast.Call):
                name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                called_by_tests[name] = called_by_tests.get(name, 0) + 1
    called_by_code = {k for f in funcs.values() for k in f.calls}
    out = []
    for f in funcs.values():
        if f.name.startswith("_"):
            continue
        reach = len(_reach(funcs, f.key)) - 1
        tested = called_by_tests.get(f.name, 0)
        score = reach * 10 + min(tested, 50) * 3 + (0 if f.key in called_by_code else 5)
        out.append({"key": f.key, "function": f.qualname, "file": f.file, "line": f.line, "reaches": reach,
                    "called_by_tests": tested, "score": score})
    return sorted(out, key=lambda c: (-c["score"], c["key"]))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_") or "main"


def _label(name: str) -> str:
    words = name.strip("_").replace("_", " ").strip()
    return (words[:1].upper() + words[1:]) or name


def analyze(root: Path, entry: str | None = None, flow: str | None = None) -> ImportPlan:
    """Work out the import without writing anything: the preview a person approves."""
    root = root.resolve()
    if root == Path(root.anchor) or root in (Path.home().resolve(), Path.home().resolve().parent):
        return ImportPlan(root=str(root), flow="", code=".", tests=[], entry=None, entry_candidates=[], notes=[
            f"{root} is your home folder or the top of a disk, not a project. Open the folder of one project "
            "(the one with its own code and tests) and import that."])
    outer = enclosing_project(root)
    if outer is not None:
        return ImportPlan(root=str(root), flow="", code=".", tests=[], entry=None, entry_candidates=[], notes=[
            f"This folder is inside the Espalier project {outer.name} ({outer}). A project can't live inside another one: "
            f"open {outer.name} and use “Draw the design from this code” there, or run `esp import` in {outer}."])
    funcs, code_files, test_files, trees = _read(root)
    _resolve_calls(funcs, trees)
    candidates = _entry_candidates(funcs, trees, test_files)
    plan = ImportPlan(root=str(root), flow="", code=".", tests=[t.as_posix() for t in test_files], entry=None,
                      entry_candidates=candidates[:8],
                      already_project=(root / "espalier.json").exists() or (root / "semantic-os.json").exists())
    if not code_files:
        plan.notes.append("There is no Python code here to import. Pick the folder that holds the project.")
        return plan
    chosen = None
    if entry:
        chosen = next((f for f in funcs.values() if f.key == entry or f.qualname == entry or
                       f"{f.file}:{f.qualname}" == entry or f.name == entry), None)
        if chosen is None:
            plan.notes.append(f"No function called {entry!r}; using the best candidate instead.")
    if chosen is None and candidates:
        chosen = funcs[candidates[0]["key"]]
    if chosen is None:
        plan.notes.append("No public function found to start from.")
        return plan
    plan.entry = chosen.key
    plan.flow = _slug(flow or Path(chosen.file).stem)
    top = Path(chosen.file).parts
    plan.code = top[0] if len(top) > 1 else "."

    used_ids: set[str] = set()

    def box_id(parent: str, func: Func) -> str:
        base = f"{parent}.{_slug(func.name.strip('_'))}"
        n, out = 2, base
        while out in used_ids:
            out, n = f"{base}_{n}", n + 1
        used_ids.add(out)
        return out

    placed: dict[str, str] = {chosen.key: plan.flow}  # func key -> node id

    def layer(parent_id: str, func: Func, depth: int) -> None:
        kids = [funcs[k] for k in func.calls if k not in placed]
        if not kids:
            return
        ids = {}
        for k in kids:
            nid = box_id(parent_id, k)
            placed[k.key] = nid
            ids[k.key] = nid
            plan.boxes.append(Box(node_id=nid, label=_label(k.name), func=k.key, file=k.file, line=k.line))
        local = lambda nid: nid.rsplit(".", 1)[1]  # noqa: E731
        lines = [f"%% flow: {parent_id}", "%% origin: observed",
                 f"%% from {func.file}:{func.line} ({func.qualname}), read by esp import"]
        if func.may_stop:
            ends = [local(ids[k.key]) for k in kids
                    if any(a == k.key for a in func.straight[:-1]) and k.key in func.straight]
            lines.append("%% can-stop-after: " + ", ".join(["start", *ends]))
        for k in kids:
            if k.changes_state:
                lines.append(f"%% to do: {local(ids[k.key])} changes state; say what it must write with a %% check or "
                             "%% writes line, then remove its unchecked line")
                lines.append(f"%% unchecked: {local(ids[k.key])}")
                plan.todo.append(f"Say what {_label(k.name)} must write (it changes state and no rule says what): "
                                 f"esp rule \"what it must write\" --flow {ids[k.key].rsplit('.', 1)[0]} --step {local(ids[k.key])}")
        lines.append("flowchart LR")
        straight = [k for k in func.straight if k in ids]
        for a, b in zip(straight, straight[1:]):
            lines.append(f"    {local(ids[a])}[{_label(funcs[a].name)}] --> {local(ids[b])}[{_label(funcs[b].name)}]")
        for k in kids:
            if k.key not in straight or len(straight) < 2:
                lines.append(f"    {local(ids[k.key])}[{_label(k.name)}]")
        rel = "design/" + "/".join(parent_id.split(".")[:-1] + [parent_id.split(".")[-1] + ".mmd"])
        plan.designs[rel] = "\n".join(lines) + "\n"
        if depth < 3:
            for k in kids:
                layer(ids[k.key], k, depth + 1)

    layer(plan.flow, chosen, 1)
    if f"design/{plan.flow}.mmd" not in plan.designs:  # the entry calls nothing else in the project: one box, itself
        plan.designs[f"design/{plan.flow}.mmd"] = (f"%% flow: {plan.flow}\n%% origin: observed\nflowchart LR\n"
                                                   f"    run[{_label(chosen.name)}]\n")
        plan.notes.append(f"{chosen.qualname} calls no other function in the project, so the design has one box. "
                          "Add steps with `esp plan` or in the studio.")
    plan.markers = [{"file": chosen.file, "line": chosen.line, "node_id": plan.flow, "function": chosen.qualname}]
    plan.markers += [{"file": b.file, "line": b.line, "node_id": b.node_id, "function": funcs[b.func].qualname}
                     for b in plan.boxes]
    already = [m for m in plan.markers if funcs[f"{m['file']}::{m['function']}"].marked]
    if already:
        plan.notes.append(f"{len(already)} function(s) already carry an @node marker; they are left as they are.")
    if not test_files:
        plan.notes.append("No tests found, so the harness can't replay real use yet. Write checks/harness.py "
                          "(esp scaffold writes a skeleton).")
    return plan


def _run_tests(root: Path, tests: list[str]) -> tuple[int, str]:
    if not tests:
        return 0, "no tests"
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "--color=no", "-p", "no:cacheprovider", *sorted({str(Path(t).parent)
                           if Path(t).parent.as_posix() != "." else t for t in tests})],
                          cwd=root, capture_output=True, text=True, timeout=600,
                          env={**__import__("os").environ, "PYTHONPATH": f"{root}{__import__('os').pathsep}"
                               + str(Path(__file__).resolve().parent.parent)})
    out = re.sub(r"\x1b\[[0-9;]*m", "", done.stdout)
    last = (out.strip().splitlines() or [""])[-1].strip("= ")
    return done.returncode, re.sub(r" in [\d.]+s.*$", "", last)


def _add_markers(root: Path, markers: list[dict], funcs_marked: set[str]) -> list[str]:
    changed = []
    by_file: dict[str, list[dict]] = {}
    for m in markers:
        if f"{m['file']}::{m['function']}" not in funcs_marked:
            by_file.setdefault(m["file"], []).append(m)
    for file, items in by_file.items():
        path = root / file
        lines = path.read_text().splitlines(keepends=True)
        tree = ast.parse("".join(lines))
        firsts = {}
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                firsts[n.lineno] = min([n.lineno, *(d.lineno for d in n.decorator_list)])
        for m in sorted(items, key=lambda m: -m["line"]):
            at = firsts.get(m["line"], m["line"]) - 1
            indent = lines[m["line"] - 1][: len(lines[m["line"] - 1]) - len(lines[m["line"] - 1].lstrip())]
            lines.insert(at, f'{indent}@node("{m["node_id"]}")\n')
        text = "".join(lines)
        if not re.search(r"^from espalier import .*\bnode\b", text, re.M):
            lines = text.splitlines(keepends=True)
            body = ast.parse(text).body
            after = 0
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
                after = body[0].end_lineno or 0
            for st in body:
                if isinstance(st, ast.ImportFrom) and st.module == "__future__":
                    after = max(after, st.end_lineno or 0)
            lines.insert(after, "from espalier import node\n")
            text = "".join(lines)
        path.write_text(text)
        changed.append(file)
    return changed


HARNESS = '''"""Harness written by esp import: the project's own tests are the compile's cases.

Espalier records every marked function while they run. To go further than the tests do, add cases below,
and call watch(lambda: <your state>) so rules can see what each step changes.
"""
import os
import sys


def run(cases, seed):
    import pytest
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if here not in sys.path:
        sys.path.insert(0, here)
    pytest.main(["-q", "-p", "no:cacheprovider", "-p", "no:randomly", {tests}], plugins=[])
'''


def apply(plan: ImportPlan) -> dict:
    """Write the import: configuration, designs, harness and markers. The tests must give the same result
    before and after the markers, or the markers are taken out again."""
    from espalier.workspace import Project
    root = Path(plan.root)
    if plan.entry is None:
        raise ValueError("nothing to import: " + " ".join(plan.notes))
    funcs, _c, _t, _trees = _read(root)
    before = _run_tests(root, plan.tests)
    backup = root / ".espalier" / "import" / "backup"
    files = sorted({m["file"] for m in plan.markers})
    for f in files:
        if not (backup / f).exists():  # keep the first backup: a second import must not replace your original with a marked copy
            (backup / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / f, backup / f)
    marked = {k for k, f in funcs.items() if f.marked}
    changed = _add_markers(root, plan.markers, marked)
    after = _run_tests(root, plan.tests)
    if after != before:
        for f in changed:
            shutil.copy2(backup / f, root / f)
        return {"ok": False, "message": f"The tests changed after adding markers ({before[1]!r} → {after[1]!r}), so the "
                                        "markers were taken out again and nothing else was written.",
                "tests_before": before[1], "tests_after": after[1]}
    yours = {rel for rel in plan.designs if (root / rel).exists()}  # designs that were there before this import
    project = Project.init(root, flow=plan.flow, code=plan.code)
    for rel, text in plan.designs.items():
        if rel in yours:
            continue  # a design that already exists is yours (rules, edits): importing again never overwrites it
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    harness = root / project.config["harness"]
    if not harness.exists():
        harness.parent.mkdir(parents=True, exist_ok=True)
        targets = ", ".join(json.dumps(t) for t in sorted({str(Path(t).parent) if Path(t).parent.as_posix() != "."
                                                            else t for t in plan.tests}))
        harness.write_text(HARNESS.replace("{tests}", targets or '"."') if plan.tests else
                           HARNESS.replace('    pytest.main(["-q", "-p", "no:cacheprovider", "-p", "no:randomly", {tests}], plugins=[])',
                                           "    pass  # no tests were found: call the flow's entry point here"))
    (root / ".espalier" / "import" / "plan.json").write_text(json.dumps(plan.to_json(), indent=2))
    return {"ok": True, "changed": changed, "tests_before": before[1], "tests_after": after[1],
            "designs": sorted(plan.designs), "flow": plan.flow, "todo": plan.todo,
            "message": f"Imported: {len(plan.designs)} design file(s), {len(plan.markers)} marker(s) in {len(changed)} file(s); "
                       f"the tests still say {after[1] or 'the same'}. Originals are in .espalier/import/backup/."}


def render_preview(plan: ImportPlan) -> str:
    out = [f"Import {plan.root}"]
    if plan.already_project:
        out.append("  (it is already an Espalier project: this adds designs for code that has none)")
    if plan.entry is None:
        return "\n".join(out + [f"  {n}" for n in plan.notes])
    out += [f"  flow:     {plan.flow}  (entry: {plan.entry.split('::')[1]} in {plan.entry.split('::')[0]})",
            f"  code:     {plan.code}/", f"  tests:    {len(plan.tests)} file(s) — they become the compile's cases",
            "", "  Other places it could start (esp import --entry <function>):"]
    out += [f"    {c['function']:<34} calls {c['reaches']} other function(s) here, used {c['called_by_tests']} time(s) in tests"
            + ("   (probably not where it starts)" if not c["reaches"] and not c["called_by_tests"] else "")
            for c in plan.entry_candidates[1:5]]
    out += ["", "  Designs it will write:"]
    for rel, text in plan.designs.items():
        out.append(f"    {rel}")
        out += [f"      {line}" for line in text.splitlines() if line.startswith("    ")]
    out += ["", "  Markers it will add (one line above each function; originals backed up):"]
    out += [f"    {m['file']}:{m['line']}  @node(\"{m['node_id']}\")  {m['function']}" for m in plan.markers]
    out += [f"  note: {n}" for n in plan.notes]
    if plan.todo:
        out += ["", "  Left for you after the import (it compiles without them):"] + [f"    - {t}" for t in plan.todo]
    return "\n".join(out)
