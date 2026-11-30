"""Static boundary check: no I/O or nondeterminism outside the design's boxes.

Starting from the function annotated as the flow (``@node("retrieval")``), walk every
call the code can make. Each call happens either inside a box (an annotated function or
``with node(...)`` block) or in *glue*: the code between boxes.

* **I/O outside a box.** A call matching an I/O pattern (database, network, LLM, files)
  reached from glue means the code does real work the design does not show.
* **Nondeterminism outside a marked box.** A call matching a nondeterminism pattern
  (clock, randomness, UUIDs, LLM) must sit in a box the design marks
  ``%% nondeterministic: <box>, ...``. Anywhere else, replaying the same inputs can
  give a different result.
* **Unresolved calls.** Calls the walker cannot follow (a function passed in as a
  variable) are listed, so a silent gap becomes a visible one.

Resolution is by name and deliberately over-approximates: a call ``x.save()`` may lead
to any project function named ``save``. That can report too much, never too little,
for calls it can see. Declared I/O calls are treated as leaves: the walker does not look
inside them.
"""
from __future__ import annotations

import ast
import builtins
import fnmatch
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from espalier.design import Design

DEFAULT_IO = [
    "*.messages.create", "*.chat.completions.create", "*.responses.create",  # LLM APIs
    "requests.*", "httpx.*", "*client.get", "*client.post", "*client.put", "*client.delete",
    "urllib.request.*", "socket.*", "subprocess.*", "open", "*.write_text", "*.write_bytes",
    "*.read_text", "*.read_bytes", "os.remove", "os.unlink", "shutil.*", "*.execute", "*.executemany",
    "*.commit", "smtplib.*", "os.system", "os.popen", "os.exec*", "os.spawn*", "print",
]
_DYNAMIC = {"__import__", "importlib.import_module", "exec", "eval", "compile"}
_MUTATORS = {"append", "extend", "insert", "update", "pop", "popitem", "remove", "clear", "setdefault",
             "add", "discard", "appendleft", "extendleft", "sort"}
DEFAULT_NONDETERMINISTIC = [
    "random.*", "time.time", "datetime.now", "datetime.utcnow", "*.now", "*.utcnow", "date.today",
    "uuid.uuid1", "uuid.uuid4", "uuid1", "uuid4", "os.urandom", "secrets.*",
    "*.messages.create", "*.chat.completions.create", "*.responses.create",
]
_BUILTINS = set(dir(builtins))

# What kind of effect a call is, for `%% does box: ...` lines (effect systems, as in Koka: the design names
# what each box may do to the world beyond the state it writes).
EFFECT_KINDS = [
    ("llm", ["*.messages.create", "*.chat.completions.create", "*.responses.create"]),
    ("network", ["requests.*", "httpx.*", "*client.get", "*client.post", "*client.put", "*client.delete",
                 "urllib.request.*", "socket.*", "smtplib.*"]),
    ("database", ["*.execute", "*.executemany", "*.commit"]),
    ("files", ["open", "*.write_text", "*.write_bytes", "*.read_text", "*.read_bytes", "os.remove", "os.unlink", "shutil.*"]),
    ("processes", ["subprocess.*", "os.system", "os.popen", "os.exec*", "os.spawn*"]),
    ("output", ["print"]),
    ("clock", ["time.time", "datetime.now", "datetime.utcnow", "*.now", "*.utcnow", "date.today"]),
    ("randomness", ["random.*", "uuid.uuid1", "uuid.uuid4", "uuid1", "uuid4", "os.urandom", "secrets.*"]),
]


def effect_kind(call: str) -> str | None:
    for kind, patterns in EFFECT_KINDS:
        if any(fnmatch.fnmatchcase(call, p) for p in patterns):
            return kind
    return None

# Libraries whose use is a design decision (where data lives, who is called, what it costs). Using one
# in a flow that records decisions, with no decision mentioning it, is an undeclared decision.
DECISION_LIBRARIES = {
    "sqlite3": "storage", "psycopg": "storage", "psycopg2": "storage", "asyncpg": "storage", "sqlalchemy": "storage",
    "pymongo": "storage", "motor": "storage", "redis": "storage", "duckdb": "storage", "boto3": "cloud",
    "botocore": "cloud", "google": "cloud", "azure": "cloud", "requests": "network", "httpx": "network",
    "aiohttp": "network", "urllib3": "network", "stripe": "payments", "braintree": "payments", "paypalrestsdk": "payments",
    "openai": "llm", "anthropic": "llm", "litellm": "llm", "langchain": "llm", "smtplib": "messaging",
    "twilio": "messaging", "sendgrid": "messaging", "kafka": "messaging", "pika": "messaging", "celery": "queue",
}


@dataclass
class Finding:
    kind: str  # "io" | "nondeterminism" | "unresolved"
    call: str
    location: str  # file:line
    box: str | None  # the box the call runs in, or None for glue
    path: list[str] = field(default_factory=list)  # functions from the flow entry to the call


@dataclass
class Boundaries:
    entry: list[str] = field(default_factory=list)  # file:line of the flow's entry functions
    findings: list[Finding] = field(default_factory=list)
    functions_walked: int = 0
    libraries: dict[str, dict[str, str]] = field(default_factory=dict)  # box -> {library: file:line}
    writes: dict[str, list[str]] = field(default_factory=dict)  # box -> state it changes ("file:line  world.reviews.append")
    effects: dict[str, dict[str, str]] = field(default_factory=dict)  # box -> {effect kind: "file:line  call"}

    def of_kind(self, kind: str) -> list[Finding]:
        return [f for f in self.findings if f.kind == kind]

    @property
    def passed(self) -> bool:
        return not self.of_kind("io") and not self.of_kind("nondeterminism")


@dataclass
class _Func:
    name: str
    qualname: str
    cls: str | None
    file: str
    lineno: int
    tree: ast.FunctionDef | ast.AsyncFunctionDef
    box: str | None
    imports: dict[str, str]
    module_state: set[str] = field(default_factory=set)  # mutable globals defined in this module
    instance_attrs: set[str] = field(default_factory=set)  # attributes assigned on self anywhere in the class


def check_boundaries(design: Design, code_root: Path) -> Boundaries:
    funcs, by_name = _index(code_root)
    io_patterns = DEFAULT_IO + design.directive_list("io")
    nondet_patterns = DEFAULT_NONDETERMINISTIC + design.directive_list("nondeterministic-calls")
    ignore = design.directive_list("ignore")
    allowed_nondet = {design.qualify(b) for b in design.directive_list("nondeterministic")}
    allowed_nondet |= set(design.directive_list("nondeterministic"))
    declared = sorted({design.flow, *design.node_ids}, key=len, reverse=True)

    def own(box: str | None) -> str | None:
        """The box of *this* design a call runs in: a call inside an inner layer's step belongs to
        the outer box that layer details."""
        if box is None or box in declared:
            return box
        return next((d for d in declared if box.startswith(d + ".")), box)

    result = Boundaries()
    seen: set[tuple[int, str | None]] = set()
    reported: set[tuple[str, str, str | None]] = set()

    def report(kind: str, call: str, func: _Func, line: int, box: str | None, path: list[str]) -> None:
        box = own(box)
        location = f"{func.file}:{line}"
        if (kind, location, box) in reported:
            return
        reported.add((kind, location, box))
        result.findings.append(Finding(kind, call, location, box, path))

    def note_write(box: str, func: _Func, line: int, what: str) -> None:
        entry = f"{func.file}:{line}  {what}"
        bucket = result.writes.setdefault(own(box) or box, [])
        if entry not in bucket:
            bucket.append(entry)

    def walk(func: _Func, box: str | None, path: list[str]) -> None:
        key = (id(func.tree), box)
        if key in seen:
            return
        seen.add(key)
        result.functions_walked += 1
        here = [*path, func.qualname]
        for stmt in func.tree.body:
            visit(stmt, func, box, here)

    def visit(tree: ast.AST, func: _Func, box: str | None, path: list[str]) -> None:
        if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return  # nested definitions are walked when called
        if isinstance(tree, (ast.With, ast.AsyncWith)):
            inner = _with_node_id(tree) or box
            for item in tree.items:
                visit(item.context_expr, func, box, path)
            for stmt in tree.body:
                visit(stmt, func, inner, path)
            return
        if isinstance(tree, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = tree.targets if isinstance(tree, (ast.Assign, ast.Delete)) else [tree.target]
            for target in targets:
                if not isinstance(target, (ast.Subscript, ast.Attribute)):
                    continue
                if box is None and _is_shared(target.value, func):
                    report("io", f"writes shared state {ast.unparse(target)}", func, tree.lineno, box, path)
                elif box is not None and _is_visible_state(target.value, func):
                    note_write(box, func, tree.lineno, ast.unparse(target))
        if isinstance(tree, ast.Call):
            handle_call(tree, func, box, path)
        for child in ast.iter_child_nodes(tree):
            visit(child, func, box, path)

    def handle_call(call: ast.Call, func: _Func, box: str | None, path: list[str]) -> None:
        text = _call_text(call.func, func.imports)
        if text is None:
            report("unresolved", ast.unparse(call.func), func, call.lineno, box, path)
            return
        if text in {"node", "espalier.node", "choose", "espalier.choose"} or _matches(text, ignore):
            return
        if isinstance(call.func, ast.Attribute) and call.func.attr in _MUTATORS:
            if box is None and _is_shared(call.func.value, func):
                report("io", f"changes shared state {ast.unparse(call.func)}", func, call.lineno, box, path)
            elif box is not None and _is_visible_state(call.func.value, func):
                note_write(box, func, call.lineno, ast.unparse(call.func))
        if text.startswith("getattr()") or text in _DYNAMIC or text.endswith(".import_module"):
            report("unresolved", ast.unparse(call.func), func, call.lineno, box, path)
            return
        if isinstance(call.func, ast.Name):
            default = _param_default(func, call.func.id)
            if default is not None:  # clock=datetime.now, new_id=lambda: uuid4(): check what the default calls
                if isinstance(default, ast.Lambda):
                    visit(default.body, func, box, path)
                    return
                if isinstance(default, (ast.Name, ast.Attribute)):
                    handle_call(ast.Call(func=default, args=call.args, keywords=call.keywords, lineno=call.lineno), func, box, path)
                    return
        library = text.split(".")[0]
        base = _base_name(call.func)  # only a name imported from the library counts, not self.requests
        if library in DECISION_LIBRARIES and base in func.imports and func.imports[base].split(".")[0] == library:
            result.libraries.setdefault(own(box) or design.flow, {}).setdefault(library, f"{func.file}:{call.lineno}")
        kind = effect_kind(text)
        if kind and box is not None:
            result.effects.setdefault(own(box) or box, {}).setdefault(kind, f"{func.file}:{call.lineno}  {text}")
        if _matches(text, nondet_patterns) and own(box) not in allowed_nondet and box not in allowed_nondet:
            report("nondeterminism", text, func, call.lineno, box, path)
        if _matches(text, io_patterns):
            if box is None:
                report("io", text, func, call.lineno, box, path)
            return  # declared I/O is a leaf
        targets = _resolve(call.func, text, func, by_name)
        # functions passed as arguments (callbacks, executors) may run here too
        for arg in [*call.args, *(k.value for k in call.keywords)]:
            if isinstance(arg, (ast.Name, ast.Attribute)):
                arg_text = _call_text(arg, func.imports)
                if arg_text:
                    targets += _resolve(arg, arg_text, func, by_name)
        for target in targets:
            walk(target, target.box or box, path)
        if not targets and isinstance(call.func, ast.Name) and _is_local_variable(call.func.id, func):
            report("unresolved", text, func, call.lineno, box, path)

    for func in funcs:
        if func.box == design.flow:
            result.entry.append(f"{func.file}:{func.lineno}")
            walk(func, None, [])
    return result


# --- indexing -------------------------------------------------------------------------


def _index(code_root: Path) -> tuple[list[_Func], dict[str, list[_Func]]]:
    funcs: list[_Func] = []
    for path in sorted(code_root.rglob("*.py")):
        if any(part.startswith(".") or part in {"__pycache__", "node_modules", "tests"} for part in path.relative_to(code_root).parts):
            continue
        try:
            tree = ast.parse(path.read_text(), filename=str(path))
        except SyntaxError:
            continue
        imports = _imports(tree)
        rel = str(path.relative_to(code_root))
        state = _module_state(tree)
        assigned = _instance_attrs(tree)
        for item, cls in _defs(tree):
            funcs.append(_Func(
                name=item.name, qualname=f"{cls}.{item.name}" if cls else item.name, cls=cls,
                file=rel, lineno=item.lineno, tree=item, box=_decorator_node_id(item), imports=imports,
                module_state=state, instance_attrs=assigned.get(cls or "", set()),
            ))
    shared = {name for f in funcs for name in f.module_state}
    for func in funcs:  # globals imported from other project modules count too
        func.module_state = func.module_state | {n for n in func.imports if n in shared}
    by_name: dict[str, list[_Func]] = defaultdict(list)
    for func in funcs:
        by_name[func.name].append(func)
    return funcs, by_name


def _module_state(tree: ast.Module) -> set[str]:
    """Names of module-level mutable containers: ``DB = {}``, ``QUEUE: list = []``, ``CACHE = dict()``."""
    names: set[str] = set()
    for item in tree.body:
        targets: list[ast.expr] = []
        value = None
        if isinstance(item, ast.Assign):
            targets, value = item.targets, item.value
        elif isinstance(item, ast.AnnAssign) and item.value is not None:
            targets, value = [item.target], item.value
        if _is_mutable(value):
            names |= {t.id for t in targets if isinstance(t, ast.Name)}
        if isinstance(item, ast.ClassDef):  # class attributes are shared by every instance: Cls.seen = []
            for member in item.body:
                if isinstance(member, ast.Assign) and _is_mutable(member.value):
                    names |= {f"{item.name}.{t.id}" for t in member.targets if isinstance(t, ast.Name)}
                elif isinstance(member, ast.AnnAssign) and member.value is not None and _is_mutable(member.value) \
                        and isinstance(member.target, ast.Name):
                    names.add(f"{item.name}.{member.target.id}")
    return names


def _instance_attrs(tree: ast.Module) -> dict[str, set[str]]:
    """For each class, the attributes some method assigns on ``self`` (shadowing any class attribute)."""
    out: dict[str, set[str]] = {}
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        names: set[str] = set()
        for item in ast.walk(cls):
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                for t in item.targets if isinstance(item, ast.Assign) else [item.target]:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                        names.add(t.attr)
        out[cls.name] = names
    return out


def _param_default(func: _Func, name: str) -> ast.expr | None:
    """The default value of parameter ``name``, if it has one."""
    args = func.tree.args
    positional = [*args.posonlyargs, *args.args]
    for arg, default in zip(positional[len(positional) - len(args.defaults):], args.defaults):
        if arg.arg == name:
            return default
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        if arg.arg == name and default is not None:
            return default
    return None


def _is_mutable(value: ast.expr | None) -> bool:
    return isinstance(value, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)) or (
        isinstance(value, ast.Call) and isinstance(value.func, (ast.Name, ast.Attribute))
        and (value.func.id if isinstance(value.func, ast.Name) else value.func.attr)
        in {"dict", "list", "set", "defaultdict", "OrderedDict", "deque", "Counter"}
    )


def _is_shared(expr: ast.expr, func: _Func) -> bool:
    """Does ``expr`` (what is being written or mutated) live in module or class state?"""
    chain: list[str] = []
    current = expr
    while isinstance(current, (ast.Subscript, ast.Attribute)):
        if isinstance(current, ast.Attribute):
            chain.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return False
    name, chain = current.id, list(reversed(chain))
    if name in func.module_state and not _is_local_variable(name, func):
        return True
    if chain and f"{name}.{chain[0]}" in func.module_state:  # Cls.seen.append(...)
        return True
    # self.seen.append(...) where seen is a mutable class attribute of this class
    return bool(name in {"self", "cls"} and chain and func.cls and f"{func.cls}.{chain[0]}" in func.module_state
                and not _assigned_on_instance(func, chain[0]))


def _is_visible_state(expr: ast.expr, func: _Func) -> bool:
    """Is ``expr`` state that outlives the call: reached through a parameter, self, or module state?
    A box that changes such state has effects someone should check."""
    current = expr
    while isinstance(current, (ast.Subscript, ast.Attribute, ast.Call)):
        current = current.func if isinstance(current, ast.Call) else current.value
    if not isinstance(current, ast.Name):
        return False
    a = func.tree.args
    params = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, *([a.vararg] if a.vararg else []),
                              *([a.kwarg] if a.kwarg else [])]}
    roots = params | {"self", "cls"} | _aliases(func, params | {"self", "cls"})
    return current.id in roots or _is_shared(expr, func)


def _aliases(func: _Func, roots: set[str]) -> set[str]:
    """Local names bound to state that outlives the call: ``w = self.world``, ``order = world.orders[oid]``,
    ``ledger = w.ledger`` (followed through chains of such assignments)."""
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for st in ast.walk(func.tree):
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                name, value = st.targets[0].id, st.value
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                continue
            elif isinstance(st, ast.NamedExpr) and isinstance(st.target, ast.Name):
                name, value = st.target.id, st.value
            else:
                continue
            base = value
            while isinstance(base, (ast.Subscript, ast.Attribute)) or (
                    isinstance(base, ast.Call) and isinstance(base.func, ast.Attribute) and base.func.attr in ("get", "setdefault")):
                base = base.func.value if isinstance(base, ast.Call) else base.value
            if isinstance(base, ast.Name) and base.id in roots | found and name not in found:
                found.add(name)
                changed = True
    return found


def _assigned_on_instance(func: _Func, attr: str) -> bool:
    """Whether code anywhere in this function's class body assigns ``self.<attr> = ...`` (an instance copy)."""
    return attr in func.instance_attrs


def _defs(tree: ast.AST, cls: str | None = None):
    for item in ast.iter_child_nodes(tree):
        if isinstance(item, ast.ClassDef):
            yield from _defs(item, item.name)
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield item, cls


def _imports(tree: ast.Module) -> dict[str, str]:
    """Map local names to what they import: ``from datetime import datetime`` → datetime.datetime."""
    names: dict[str, str] = {}
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            for alias in item.names:
                names[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
        elif isinstance(item, ast.ImportFrom) and item.module:
            for alias in item.names:
                names[alias.asname or alias.name] = f"{item.module}.{alias.name}"
    return names


def _decorator_node_id(item: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    for dec in item.decorator_list:
        if isinstance(dec, ast.Call) and _is_node_call(dec):
            return dec.args[0].value  # type: ignore[attr-defined]
    return None


def _with_node_id(item: ast.With | ast.AsyncWith) -> str | None:
    for with_item in item.items:
        expr = with_item.context_expr
        if isinstance(expr, ast.Call) and _is_node_call(expr):
            return expr.args[0].value  # type: ignore[attr-defined]
    return None


def _is_node_call(call: ast.Call) -> bool:
    func = call.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    return name == "node" and bool(call.args) and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)


# --- resolution -----------------------------------------------------------------------


def _call_text(expr: ast.expr, imports: dict[str, str]) -> str | None:
    """A normalized dotted name for a call target, or None if it is not a plain name chain.

    ``self._store.get`` → ``store.get``; ``dt.now`` with ``from datetime import datetime as dt``
    → ``datetime.datetime.now`` (matched by patterns like ``datetime.now`` via suffixes).
    """
    parts: list[str] = []
    current = expr
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Call):  # e.g. super().save or factory().run
        inner = _call_text(current.func, imports)
        if inner is None:
            return None
        parts.append(inner.split(".")[-1] + "()")
    elif isinstance(current, ast.Name):
        if current.id not in {"self", "cls"}:
            parts.append(imports.get(current.id, current.id))
    elif parts:
        parts.append("?")  # a method called on a value: "a b".join, df.iloc[0].to_dict
    else:
        return None  # calling a subscript or other expression: handlers[kind]()
    return ".".join(p.lstrip("_") or p for p in reversed(parts))


def _matches(text: str, patterns: list[str]) -> bool:
    """Match the dotted text, or any dotted suffix of it, against glob patterns."""
    pieces = text.split(".")
    candidates = {".".join(pieces[i:]) for i in range(len(pieces))}
    return any(fnmatch.fnmatchcase(c, p) for p in patterns for c in candidates)


def _resolve(expr: ast.expr, text: str, func: _Func, by_name: dict[str, list[_Func]]) -> list[_Func]:
    name = text.split(".")[-1]
    raw_name = expr.attr if isinstance(expr, ast.Attribute) else expr.id if isinstance(expr, ast.Name) else name
    candidates = by_name.get(raw_name, [])
    if not candidates:
        return []
    if isinstance(expr, ast.Name):
        return [c for c in candidates if c.cls is None]
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and expr.value.id in {"self", "cls"}:
        own = [c for c in candidates if c.cls == func.cls]
        return own or [c for c in candidates if c.cls is not None]
    return [c for c in candidates if c.cls is not None] or candidates


def _base_name(expr: ast.expr) -> str | None:
    while isinstance(expr, (ast.Subscript, ast.Attribute)):
        expr = expr.value
    return expr.id if isinstance(expr, ast.Name) else None


def _is_local_variable(name: str, func: _Func) -> bool:
    """A parameter or a name assigned inside the function (so calling it is calling an unknown)."""
    if name in _BUILTINS or name in func.imports:
        return False
    for item in ast.walk(func.tree):
        if isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                return True
        if isinstance(item, (ast.For, ast.AsyncFor, ast.withitem)):
            target = item.target if isinstance(item, (ast.For, ast.AsyncFor)) else item.optional_vars
            if isinstance(target, ast.Name) and target.id == name:
                return True
        if isinstance(item, ast.Global) and name in item.names:
            return False
    args = func.tree.args
    params = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    if args.vararg:
        params.add(args.vararg.arg)
    if args.kwarg:
        params.add(args.kwarg.arg)
    return name in params
