"""Rules as expressions in the design (`%% check box: ...`), evaluated by the compiler, and the edge cases
the compiler derives from them."""
import subprocess
from pathlib import Path

import pytest

from espalier.design import DesignError, parse_design, render_mermaid
from espalier.expressions import ExpressionError, edges, evaluate, parse, wrap

DESIGN = """%% flow: shop
%% check big: output == ("yes" if n > 5 else "no")
%% check price: output == n * 10
flowchart LR
    big{Big?} -->|yes| price[Price it]
    big -->|no| skip[Skip]
"""
CODE = '''from espalier import choose, node

@node("shop")
def run(n):
    return price(n) if big(n) == "yes" else skip(n)

@node("shop.big")
def big(n):
    return choose("yes" if n > 5 else "no")

@node("shop.price")
def price(n):
    return n * 10

@node("shop.skip")
def skip(n):
    return 0
'''


def test_only_reading_and_comparing_is_allowed():
    parse("len(before.ledger) + 1 == len(after.ledger)")
    for bad in ("__import__('os')", "open('x')", "x.__class__", "[y := 1]"):
        with pytest.raises(ExpressionError):
            parse(bad)
    with pytest.raises(DesignError):
        parse_design("%% flow: f\n%% check s: open('x')\nflowchart LR\n    s[S]\n")


def test_dict_keys_read_like_attributes_and_values_compare():
    tree = parse("before.ledger[-1] == request.amount and after.orders['o1'].refunded == 5")
    class O:  # noqa: E306
        refunded = 5
    names = {"before": wrap({"ledger": [1, 7]}), "after": wrap({"orders": {"o1": O()}}), "request": wrap({"amount": 7})}
    assert evaluate(tree, names) is True


def test_edges_come_from_the_numbers_in_the_check():
    found = {(e.side, e.need) for e in edges(parse('output == ("yes" if request.amount_cents > 0 else "no") and 50000 >= x'))}
    assert found == {("request.amount_cents", (0, 1)), ("x", (50000, 50001))}


def test_checks_round_trip_and_need_no_python_definition(tmp_path: Path):
    d = parse_design(DESIGN)
    assert "%% check big: output == ('yes' if n > 5 else 'no')" in render_mermaid(d) or \
           '%% check big: output == ("yes" if n > 5 else "no")' in render_mermaid(d)
    _project(tmp_path, harness_values="[0, 5, 6, 9]")
    from espalier.workspace import Project
    result = Project(tmp_path).check("shop")
    assert result["passed"], result["problems"]


def test_a_missing_edge_case_does_not_compile(tmp_path: Path):
    _project(tmp_path, harness_values="[0, 1, 9]")   # never 5 or 6: the edge of n > 5
    from espalier.workspace import Project
    result = Project(tmp_path).check("shop")
    assert not result["passed"]
    assert any("[E0021]" in p and "`n`" in p and "5 or 6" in p for p in result["problems"]), result["problems"]


def test_a_false_check_does_not_compile(tmp_path: Path):
    _project(tmp_path, harness_values="[0, 5, 6, 9]", code=CODE.replace("return n * 10", "return n * 11"))
    from espalier.workspace import Project
    result = Project(tmp_path).check("shop")
    assert any("[E0022]" in p and "Price it" in p for p in result["problems"]), result["problems"]


def _project(root: Path, harness_values: str, code: str = CODE) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    from espalier.workspace import Project
    p = Project.init(root, flow="shop")
    p.save_draft("shop", DESIGN)
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "__init__.py").write_text("")
    (root / "src" / "shop.py").write_text(code)
    (root / "checks").mkdir(exist_ok=True)
    (root / "checks" / "harness.py").write_text(
        f"def run(cases, seed):\n    from src.shop import run as flow\n    for n in {harness_values}:\n        flow(n)\n")


def test_a_check_cannot_multiply_by_a_huge_number_or_be_enormous():
    import pytest
    from espalier.expressions import ExpressionError, parse
    with pytest.raises(ExpressionError, match="10,000"):
        parse("len(output * 100000000000) > 0")
    with pytest.raises(ExpressionError, match="too large"):
        parse(" and ".join(["output == 1"] * 3000))
    parse("len(output) * 2 > 0")  # ordinary arithmetic still works
