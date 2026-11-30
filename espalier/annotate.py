"""Design annotations: mark the code that implements a design node and record each run."""
from __future__ import annotations

import contextvars
import copy
import functools
import inspect
import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

F = TypeVar("F", bound=Callable[..., Any])


@dataclass
class Span:
    """One execution of a design node."""

    node_id: str
    span_id: int
    parent_id: int | None
    start_seq: int
    end_seq: int | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    error: str | None = None
    duration_s: float = 0.0
    branch: str | None = None  # for a decision: the label of the arrow it chose
    overridden: bool = False  # a test replaced this step's behavior (see override); its own rules skip it
    before: Any = None  # the watched state (see watch) when the step started, if the harness watches any
    after: Any = None  # ... and when it finished
    unwatched: list[str] = field(default_factory=list)  # state the step changed that watch(...) doesn't cover


class Recorder:
    """Collects spans in memory while recording is active."""

    def __init__(self) -> None:
        self.spans: list[Span] = []
        self._seq = itertools.count()
        self._ids = itertools.count(1)

    def next_seq(self) -> int:
        return next(self._seq)

    def next_id(self) -> int:
        return next(self._ids)


_recorder: Recorder | None = None
_watch: Callable[[], Any] | None = None
_current: contextvars.ContextVar[Span | None] = contextvars.ContextVar("esp_span", default=None)


def start_recording() -> Recorder:
    """Begin recording spans; returns the recorder that will hold them."""
    global _recorder, _watch
    _recorder = Recorder()
    _watch = None
    return _recorder


def watch(state: Callable[[], Any]) -> None:
    """Tell the compiler what state the steps change: ``watch(lambda: world)``.

    Every step then records that state as it was when the step started and when it finished, so rules can
    say what a step changed (``ctx.before``, ``ctx.after``, ``ctx.changes()``) and the design can declare
    what each box may write (``%% writes box: ledger, orders.*.refunded_cents``). Call it in the harness.
    """
    global _watch
    _watch = state


def _watched() -> Any:
    if _watch is None:
        return None
    try:
        return _snapshot(_watch())
    except Exception as exc:  # noqa: BLE001
        return {"<watch failed>": repr(exc)}


def stop_recording() -> Recorder | None:
    """Stop recording and return the recorder that was active."""
    global _recorder
    recorder, _recorder = _recorder, None
    return recorder


class node:  # noqa: N801 — lowercase so it reads as an annotation: @node("flow.step")
    """Mark code as the implementation of a design node.

    Use as a decorator on a function or method, or as a ``with`` block around a region.
    When no recording is active it does nothing beyond a single check.
    """

    def __init__(self, node_id: str, **inputs: Any) -> None:
        self.node_id = node_id
        self._inputs = inputs
        self._output: Any = None
        self._span: Span | None = None
        self._token: contextvars.Token[Span | None] | None = None
        self._t0 = 0.0

    def __call__(self, fn: F) -> F:
        signature = inspect.signature(fn)
        node_id = self.node_id

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                if _recorder is None and not _overrides:
                    return await fn(*args, **kwargs)
                target, forced = _override_for(node_id, fn, args, kwargs)
                region = node(node_id)
                region._open(_bind(signature, args, kwargs), overridden=forced)
                region._watch_reach(signature, args, kwargs)
                try:
                    result = target(*args, **kwargs)
                    if inspect.isawaitable(result):
                        result = await result
                except BaseException as exc:
                    region._close(error=exc)
                    raise
                region._close(output=result)
                return result

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            if _recorder is None and not _overrides:
                return fn(*args, **kwargs)
            target, forced = _override_for(node_id, fn, args, kwargs)
            region = node(node_id)
            region._open(_bind(signature, args, kwargs), overridden=forced)
            region._watch_reach(signature, args, kwargs)
            try:
                result = target(*args, **kwargs)
            except BaseException as exc:
                region._close(error=exc)
                raise
            region._close(output=result)
            return result

        return sync_wrapper  # type: ignore[return-value]

    def __enter__(self) -> node:
        rule = _active_override(self.node_id, (), self._inputs)
        if rule is not None and rule.raises is None:
            raise OverrideError(
                f'override("{self.node_id}") can only raise inside a `with node(...)` block, because the block\'s '
                "code runs anyway. Make the step a decorated function to replace its result."
            )
        if _recorder is not None:
            self._open(dict(self._inputs), overridden=rule is not None)
        if rule is not None:
            rule.calls += 1
            raise rule.raises  # type: ignore[misc]
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> None:
        if self._span is not None:
            self._close(output=self._output, error=exc)

    def output(self, value: Any) -> Any:
        """Record what a ``with node(...)`` block produced: ``with node("f.x", a=a) as n: n.output(r)``."""
        self._output = value
        return value

    def _open(self, inputs: dict[str, Any], overridden: bool = False) -> None:
        if _recorder is None:
            return
        parent = _current.get()
        self._span = Span(
            node_id=self.node_id,
            span_id=_recorder.next_id(),
            parent_id=parent.span_id if parent else None,
            start_seq=_recorder.next_seq(),
            inputs=_snapshot(inputs),
            overridden=overridden,
            before=_watched(),
        )
        _recorder.spans.append(self._span)
        self._token = _current.set(self._span)
        self._t0 = time.monotonic()

    def _watch_reach(self, signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        """Note the state this step can reach (self's attributes and its arguments) that watch(...) doesn't cover,
        so a change to it is reported instead of passing unseen (like a sanitizer for effects)."""
        self._reach = None
        if self._span is None or _watch is None:
            return
        try:
            watched = _reachable_ids(_watch())
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()  # a default like log=AUDIT is state the step can change too
        except Exception:  # noqa: BLE001
            return
        reach: dict[str, Any] = {}
        for name, value in bound.arguments.items():
            if name in ("self", "cls") and hasattr(value, "__dict__"):
                for attr, v in vars(value).items():
                    if id(v) not in watched and not callable(v):
                        reach[f"self.{attr}"] = v
            elif id(value) not in watched and isinstance(value, (list, dict, set)) or (
                    hasattr(value, "__dict__") and not isinstance(value, type) and id(value) not in watched
                    and not callable(value)):
                reach[name] = value
        if reach:
            self._reach = (reach, _snapshot(reach))

    def _close(self, output: Any = None, error: BaseException | None = None) -> None:
        span = self._span
        if span is None:
            return
        reach = getattr(self, "_reach", None)
        if reach is not None:
            live, before = reach
            from espalier.rules import state_changes
            span.unwatched = state_changes(before, _snapshot(live))
        span.duration_s = time.monotonic() - self._t0
        span.end_seq = _recorder.next_seq() if _recorder else None
        span.output = _snapshot(output)  # as it was when the step finished, not after later steps change it
        span.after = _watched()
        span.error = repr(error) if error else None
        if self._token is not None:
            _current.reset(self._token)


def _reachable_ids(root: Any, depth: int = 4) -> set[int]:
    """Ids of every container and object inside the watched state (to a few levels)."""
    seen: set[int] = set()
    stack = [(root, 0)]
    while stack:
        v, d = stack.pop()
        if id(v) in seen or d > depth:
            continue
        seen.add(id(v))
        if isinstance(v, dict):
            stack += [(x, d + 1) for x in v.values()]
        elif isinstance(v, (list, tuple, set)):
            stack += [(x, d + 1) for x in v]
        elif hasattr(v, "__dict__") and not isinstance(v, type):
            stack += [(x, d + 1) for x in vars(v).values()]
    return seen


def _snapshot(value: Any) -> Any:
    """A copy of a recorded value, so later mutation by other steps doesn't rewrite history.
    Values that can't be copied (clients, locks, files) are kept as references."""
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001
        if isinstance(value, dict):
            return {k: _snapshot(v) for k, v in value.items()}
        return value


def choose(label: str) -> str:
    """Inside a decision step, record which labeled arrow it takes: ``choose("approved")``.

    The checker then fails any run that continues along a different arrow.
    """
    span = _current.get()
    if span is not None:
        span.branch = label
    return label


def _bind(signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Name the call's arguments, leaving out ``self``."""
    try:
        bound = signature.bind(*args, **kwargs)
    except TypeError:
        return {"args": args, "kwargs": kwargs}
    bound.apply_defaults()
    return {name: value for name, value in bound.arguments.items() if name != "self"}


# --- overrides: step in at any box, at any layer, for testing --------------------------


class OverrideError(RuntimeError):
    pass


@dataclass
class _Override:
    node_id: str
    returns: Any = None
    raises: BaseException | type[BaseException] | None = None
    replace: Callable[..., Any] | None = None
    when: Callable[..., bool] | None = None
    has_return: bool = False
    calls: int = 0


_overrides: list[_Override] = []
_NOTHING = object()


class override:  # noqa: N801 — reads like the annotation it pairs with
    """Replace what one box does while a test runs. Works on every box at every layer, whoever designed it.

        with override("checkout.charge_card.call_provider", raises=CardDeclined("insufficient funds")):
            place(cart)

        with override("checkout.check_stock", returns={"in_stock": False}, when=lambda cart: len(cart) > 3):
            ...

    ``returns`` gives the box's result, ``raises`` makes it fail, ``replace`` runs another function with
    the same arguments. ``when`` (called with the box's arguments) limits it to some calls. The run is
    still recorded, marked as overridden, so the steps around the box are checked as usual; the box's
    own rules skip those runs, because its behavior was faked. Also usable as a decorator on a harness.
    """

    def __init__(self, node_id: str, returns: Any = _NOTHING, raises: BaseException | type[BaseException] | None = None,
                 replace: Callable[..., Any] | None = None, when: Callable[..., bool] | None = None) -> None:
        chosen = sum([returns is not _NOTHING, raises is not None, replace is not None])
        if chosen != 1:
            raise OverrideError("give exactly one of returns=, raises= or replace=")
        self._rule = _Override(node_id, None if returns is _NOTHING else returns, raises, replace, when,
                               has_return=returns is not _NOTHING)

    @property
    def calls(self) -> int:
        """How many times the override took effect (0 means the test never reached the box)."""
        return self._rule.calls

    def __enter__(self) -> override:
        _overrides.append(self._rule)
        return self

    def __exit__(self, *exc: Any) -> None:
        _overrides.remove(self._rule)

    def __call__(self, fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with self:
                return fn(*args, **kwargs)

        return wrapper  # type: ignore[return-value]


def _active_override(node_id: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Override | None:
    for rule in reversed(_overrides):  # the innermost override wins
        if rule.node_id != node_id:
            continue
        if rule.when is not None and not rule.when(*args, **kwargs):
            continue
        return rule
    return None


def _override_for(node_id: str, fn: Callable[..., Any], args: tuple[Any, ...],
                  kwargs: dict[str, Any]) -> tuple[Callable[..., Any], bool]:
    """The function to run for this call: the real one, or what an active override puts in its place."""
    rule = _active_override(node_id, args, kwargs)
    if rule is None:
        return fn, False
    rule.calls += 1
    if rule.replace is not None:
        return rule.replace, True
    if rule.raises is not None:
        error = rule.raises

        def fail(*_: Any, **__: Any) -> Any:
            raise error  # type: ignore[misc]

        return fail, True
    value = rule.returns
    return (lambda *_, **__: copy.deepcopy(value)), True
