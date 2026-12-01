"""The 'state changes only inside boxes' rule must judge the run it is given, not another recording's."""
from espalier.annotate import Span
from espalier.rules import RunContext, outside_rule


def run(change_inside: bool, stray: bool = False) -> list[Span]:
    """A flow run with span ids from 1, as every recording numbers them."""
    root = Span("flow", 1, None, 0, 5, before={"n": 0}, after={"n": 1 if change_inside else 0})
    step = Span("flow.store", 2, 1, 1, 2, before={"n": 0}, after={"n": 1 if change_inside else 0})
    if stray:
        root.after = {"n": 9}
    return [root, step]


def test_rule_uses_the_spans_of_the_run_it_checks():
    harness = run(change_inside=False)               # the harness run: nothing changes
    scenario = run(change_inside=True)               # a scenario: the box changes the state, between its own marks
    rule = outside_rule("flow", "writes only inside boxes", harness)
    root = scenario[0]
    assert rule.fn(RunContext(span=root, root=root, world=None, spans=scenario)) is None  # was a false alarm


def test_a_real_stray_change_is_still_caught():
    scenario = run(change_inside=True, stray=True)
    rule = outside_rule("flow", "writes only inside boxes", [])
    root = scenario[0]
    assert "outside every box" in rule.fn(RunContext(span=root, root=root, world=None, spans=scenario))
