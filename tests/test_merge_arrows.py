"""Arrows into a shared box (a merge) and several labels between the same two boxes.

Found by the overnight experiment: a correct refund service could not compile, because every decision with
an arrow into "Reject" was blamed, not just the one the run came from.
"""
from espalier import annotate, choose, node
from espalier.checks import check_conformance
from espalier.design import parse_design

MERGE = """%% flow: m
flowchart LR
    a{A ok?} -->|yes| b{B ok?}
    a -->|no| reject[Reject]
    b -->|yes| done[Done]
    b -->|no| reject
"""


@node("m")
def run(x):
    if not a(x):
        return reject()
    if not b(x):
        return reject()
    return done()


@node("m.a")
def a(x):
    ok = x > 0
    choose("yes" if ok else "no")
    return ok


@node("m.b")
def b(x):
    ok = x > 10
    choose("yes" if ok else "no")
    return ok


@node("m.reject")
def reject():
    return "rejected"


@node("m.done")
def done():
    return "done"


def _record(*xs):
    recorder = annotate.start_recording()
    try:
        for x in xs:
            run(x)
    finally:
        annotate.stop_recording()
    return recorder.spans


def test_a_merge_box_is_judged_by_the_arrow_the_run_came_along():
    design = parse_design(MERGE)
    result = check_conformance(design, _record(-1, 5, 50))  # rejected by a, rejected by b, done
    assert not result.violations, dict(result.violations)
    assert ("m.a", "m.reject") in result.edges_seen and ("m.b", "m.reject") in result.edges_seen


def test_a_wrong_arrow_into_a_merge_is_still_caught():
    design = parse_design(MERGE.replace("b -->|no| reject", "b -->|maybe| reject"))
    result = check_conformance(design, _record(5))  # b chose "no", but its arrow to Reject says "maybe"
    assert any("chose 'no'" in p for ps in result.violations.values() for p in ps)


def test_two_labels_between_the_same_boxes_are_both_kept():
    design = parse_design("""%% flow: m
flowchart LR
    screen{Which check fails?} -->|unknown_order| reject[Reject]
    screen -->|not_owner| reject
    screen -->|pass| done[Done]
""")
    assert design.edge_labels[("screen", "reject")] == "not_owner · unknown_order"


SKIP = """%% flow: s
flowchart LR
    need{Needs review?} -->|yes| queue[Queue it]
    need -->|no| reply[Reply]
    queue --> reply
"""


@node("s")
def flow_s(x):
    if need(x):
        queue()
    return reply()


@node("s.need")
def need(x):
    choose("yes" if x else "no")
    return x


@node("s.queue")
def queue():
    return None


@node("s.reply")
def reply():
    return "ok"


def test_a_skip_branch_that_rejoins_compiles():
    """The import critic's case: "Reply" is reached either straight from the decision or after "Queue it"."""
    recorder = annotate.start_recording()
    try:
        flow_s(True)
        flow_s(False)
    finally:
        annotate.stop_recording()
    result = check_conformance(parse_design(SKIP), recorder.spans)
    assert not result.violations, dict(result.violations)


def test_an_unknown_origin_is_rejected():
    import pytest
    from espalier.design import DesignError
    with pytest.raises(DesignError, match="not an origin Espalier knows"):
        parse_design("%% flow: x\n%% origin: invented\nflowchart LR\n    a[A]\n")
    assert parse_design("%% flow: x.a\n%% origin: observed\nflowchart LR\n    b[B]\n").step_origin("b") == "observed"
