"""Behavior rules attached to design nodes.

A rule is checked against every recorded run of its node. It returns ``None`` when the
run satisfies it, or a short counterexample describing the violation.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from espalier.annotate import Span


NOT_APPLICABLE = "__not_applicable__"
"""Return this from a rule when the run is not a case the rule is about (e.g. a member-only
rule on a non-member). It is counted separately, so "applied to 40 of 100 runs" is visible."""


@dataclass
class RunContext:
    """What a rule can see.

    ``span``: this run of the step (``inputs``, ``output``, ``error``, ``branch``).
    ``root``: the whole flow run it belongs to. ``world``: what the harness returned.
    ``failed``: True when the step raised; ``output`` is then None and ``span.error`` says why.
    ``inputs``, ``output``, ``before`` and ``after`` are copies taken when the step ran: compare by value, not ``is``.
    Rules run on failed runs too, because failure paths are where rules matter most.
    """

    span: Span
    root: Span | None
    world: Any
    spans: list = field(default_factory=list)  # every span of the run set being checked (a rule that walks a run's steps uses these)

    @property
    def failed(self) -> bool:
        return self.span.error is not None

    @property
    def inputs(self) -> dict[str, Any]:
        return self.span.inputs

    @property
    def output(self) -> Any:
        return self.span.output

    @property
    def before(self) -> Any:
        """The watched state (``watch(...)`` in the harness) when this step started."""
        return self.span.before

    @property
    def after(self) -> Any:
        """The watched state when this step finished."""
        return self.span.after

    def changes(self) -> list[str]:
        """What this step changed in the watched state, as paths: ``ledger``, ``orders['o1'].refunded_cents``."""
        return state_changes(self.span.before, self.span.after)


def state_changes(before: Any, after: Any, path: str = "", depth: int = 0) -> list[str]:
    """Where two snapshots of the watched state differ. Dicts and objects are walked into (dict keys as
    ``[key]``, attributes as ``.name``); anything else that differs is reported at its own path."""
    if before is after or depth > 6:
        return []
    try:
        if before == after:
            return []
    except Exception:  # noqa: BLE001
        pass
    if isinstance(before, dict) and isinstance(after, dict):
        out: list[str] = []
        for key in list(before) + [k for k in after if k not in before]:
            sub = key if not path and isinstance(key, str) else f"{path}[{key!r}]"
            if key not in before or key not in after:
                out.append(sub)
            else:
                out += state_changes(before[key], after[key], sub, depth + 1)
        return out
    if hasattr(before, "__dict__") and type(before) is type(after) and not isinstance(before, type):
        out = []
        for name in sorted(set(vars(before)) | set(vars(after))):
            sub = f"{path}.{name}" if path else name
            out += state_changes(getattr(before, name, None), getattr(after, name, None), sub, depth + 1)
        return out
    return [path or "(the whole watched state)"]


def frame_rule(node_id: str, text: str, allowed: list[str]) -> "Rule":
    """The rule a design's ``%% writes box: a, b`` line stands for: the box changes nothing in the watched state
    except those paths. Written by the compiler, not by anyone on the project."""
    from fnmatch import fnmatchcase
    nothing = [a.lower() for a in allowed] == ["nothing"]

    def ok(path: str) -> bool:
        return not nothing and any(path_matches(path, a) for a in allowed)

    def frame(ctx: RunContext) -> str | None:
        if ctx.before is None and ctx.after is None:
            return ("the harness watches no state, so what this box changes can't be seen. "
                    "Call espalier.watch(lambda: <your state>) at the start of the harness's run().")
        stray = [p for p in ctx.changes() if not ok(p)]
        return f"changed {', '.join(stray[:4])}, which the design does not say it writes" if stray else None

    frame.__name__ = f"frame_{node_id.replace('.', '_')}"
    return Rule(node_id=node_id, description=text, fn=frame)


def outside_rule(node_id: str, text: str, spans: list) -> "Rule":
    """Every change to the watched state happens inside some box: between one box finishing and the next
    starting (or before the first, or after the last), nothing may change."""
    def between(ctx: RunContext) -> str | None:
        # the steps of the run being checked: span numbers restart at 1 in every recording, so never look
        # them up in a list captured from another one (the harness's)
        children: dict[int, list] = {}
        for s in (ctx.spans or spans):
            if s.parent_id is not None:
                children.setdefault(s.parent_id, []).append(s)
        if ctx.before is None and ctx.after is None:
            return ("the harness watches no state, so changes between boxes can't be seen. "
                    "Call espalier.watch(lambda: <your state>) at the start of the harness's run().")
        steps = sorted(children.get(ctx.span.span_id, []), key=lambda s: s.start_seq)
        marks = [("the start of the flow", ctx.before)]
        for s in steps:
            marks += [(f"'{s.node_id}' starting", s.before), (f"'{s.node_id}' finishing", s.after)]
        marks.append(("the end of the flow", ctx.after))
        for (a_name, a), (b_name, b) in zip(marks[0::2], marks[1::2]):
            stray = state_changes(a, b)
            if stray:
                return f"{', '.join(stray[:4])} changed between {a_name} and {b_name}, outside every box"
        return None

    return Rule(node_id=node_id, description=text, fn=between)


class _Slow(Exception):
    pass


class _time_limit:  # noqa: N801
    """Stop an expression that runs too long (a check should read and compare, never compute for seconds)."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def __enter__(self) -> None:
        import signal
        import threading
        self._armed = threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer")
        if self._armed:
            self._old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(_Slow()))
            signal.setitimer(signal.ITIMER_REAL, self.seconds)

    def __exit__(self, *exc: object) -> None:
        import signal
        if self._armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._old)


def check_rule(node_id: str, text: str, expr: str) -> "Rule":
    """The rule a design's ``%% check box: <expression>`` line stands for, evaluated by the compiler."""
    from espalier.expressions import env, evaluate, parse
    tree = parse(expr)

    def check(ctx: RunContext) -> str | None:
        try:
            with _time_limit(2.0):
                ok = evaluate(tree, env(ctx))
        except _Slow:
            return f"`{expr}` took more than 2 seconds on this run; simplify it"
        except Exception as exc:  # noqa: BLE001
            return f"`{expr}` could not be evaluated on this run: {type(exc).__name__}: {exc}"
        return None if ok else f"`{expr}` is false on this run"

    return Rule(node_id=node_id, description=text, fn=check)


def unused_writes(allowed: list[str], spans: list) -> list[str]:
    """Paths a `%% writes` line allows that no recorded run of the box ever changed: either the line is wider
    than the box (a loose design hides effects behind it) or no case reaches that write."""
    from fnmatch import fnmatchcase
    if [a.lower() for a in allowed] == ["nothing"] or not spans or all(s.before is None for s in spans):
        return []
    seen = {p for s in spans for p in state_changes(s.before, s.after)}
    return [a for a in allowed if not any(path_matches(x, a) for x in seen)]


def path_name(path: str) -> str:
    """``orders['o1'].refunded_cents`` → ``orders.o1.refunded_cents``."""
    import re as _re
    return _re.sub(r"\[(['\"]?)([^\]]*?)\1\]", r".\2", path).lstrip(".")


def path_matches(path: str, declared: str) -> bool:
    """Does a changed path fall under a path the design declares? ``*`` stands for any one key or name, and a
    declared path covers everything inside it (``orders`` covers ``orders.o1.refunded_cents``)."""
    import re as _re
    name = path_name(path)
    pattern = "^" + _re.escape(declared.strip()).replace(r"\*", r"[^.]+") + r"(\..+)?$"
    return _re.match(pattern, name) is not None


def path_pattern(path: str) -> str:
    """``orders['o1'].refunded_cents`` → ``orders.*.refunded_cents``: the shape a design names."""
    import re as _re
    return _re.sub(r"\[[^\]]*\]", ".*", path).lstrip(".")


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
