"""Exhaustiveness: a decision's arrows and its choose(...) labels must match, checked from the code alone."""
from pathlib import Path

from espalier.design import parse_design
from espalier.exhaustive import check_exhaustive

DESIGN = """%% flow: shop
flowchart LR
    big{Big order?} -->|yes| review[Review it]
    big -->|no| ship[Ship it]
"""


def _code(tmp_path: Path, body: str) -> Path:
    (tmp_path / "shop.py").write_text(f'from espalier import choose, node\n\n@node("shop.big")\ndef big(n):\n{body}\n')
    return tmp_path


def test_both_arrows_handled_is_fine(tmp_path):
    assert check_exhaustive(parse_design(DESIGN), _code(tmp_path, '    return choose("yes" if n > 5 else "no")')) == {}


def test_an_arrow_the_code_never_chooses_is_reported(tmp_path):
    problems = check_exhaustive(parse_design(DESIGN), _code(tmp_path, '    return choose("yes")'))
    assert any("'no' arrow can never be taken" in p for p in problems["shop.big"])


def test_a_label_with_no_arrow_is_reported(tmp_path):
    problems = check_exhaustive(parse_design(DESIGN), _code(tmp_path, '    return choose("yes" if n > 5 else "maybe" if n else "no")'))
    assert any("'maybe'" in p and "no arrow" in p for p in problems["shop.big"])


def test_a_computed_label_is_left_to_the_runs(tmp_path):
    assert check_exhaustive(parse_design(DESIGN), _code(tmp_path, '    return choose(str(n))')) == {}


def test_effects_must_be_named_once_a_design_names_any(tmp_path):
    import subprocess
    from espalier.workspace import Project
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="shop")
    p.save_draft("shop", "%% flow: shop\n%% does notify: output\nflowchart LR\n    price[Price it] --> notify[Tell them]\n")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "__init__.py").write_text("")
    (tmp_path / "src" / "shop.py").write_text(
        'import random\nfrom espalier import node\n\n@node("shop")\ndef run(n):\n    return notify(price(n))\n\n'
        '@node("shop.price")\ndef price(n):\n    return n * 10 + random.randint(0, 1)\n\n'
        '@node("shop.notify")\ndef notify(t):\n    print(t)\n    return t\n')
    (tmp_path / "checks").mkdir(exist_ok=True)
    (tmp_path / "checks" / "harness.py").write_text("def run(cases, seed):\n    from src.shop import run as f\n    for n in range(cases):\n        f(n)\n")
    result = p.check("shop")
    problems = " ".join(result["problems"])
    assert "[E0020]" in problems and "Price it" in problems and "randomness" in problems
    assert "Tell them" not in problems.split("[E0020]")[1][:80]   # notify declared its output
    d = parse_design(p.draft_text("shop"))
    assert d.does == {"notify": ["output"]}
