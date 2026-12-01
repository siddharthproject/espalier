"""Stable error codes: every problem kind gets a code and `esp explain <code>` says why and how to fix it."""
from espalier.codes import CODES, code_for, explain, tag


def test_messages_get_their_codes_once():
    assert tag("rule “x” broke in 3 of 4 runs") .startswith("[E0006] ")
    assert tag(tag("rule “x” broke in 3 of 4 runs")).count("[E0006]") == 1
    assert code_for("store['audit'] changed between 'a' finishing and 'b' starting, outside every box").code == "E0009"
    assert code_for("Amount above zero?: a planted bug got through. No case sits right at this limit").code == "E0013"
    assert tag("something new") == "something new"


def test_every_code_is_unique_and_explained():
    assert len({c.code for c in CODES}) == len(CODES)
    text = explain("E0005")
    assert "decision" in text.lower() and "Fix:" in text and "choose(" in text
    assert "Known codes" in explain("E9999")


def test_an_unchanged_project_reuses_its_compile_and_a_change_recompiles(tmp_path):
    import subprocess
    from espalier.workspace import Project
    from tests.test_frame import CODE, DESIGN, HARNESS, VALUE_RULE
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="shop")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "__init__.py").write_text("")
    (tmp_path / "src" / "shop.py").write_text(CODE)
    (tmp_path / "checks").mkdir(exist_ok=True)
    (tmp_path / "checks" / "harness.py").write_text(HARNESS)
    (tmp_path / "checks" / "rules.py").write_text(VALUE_RULE)
    p.save_draft("shop", DESIGN.replace("store.orders", "store.*").replace(
        "flowchart LR", "%% rule keep: stores the total it was given\nflowchart LR"))
    first = p.check("shop")
    assert first["passed"] and not first.get("cached")
    assert p.check("shop").get("cached")
    assert not p.check("shop", fresh=True).get("cached")
    (tmp_path / "src" / "shop.py").write_text(CODE.replace("n * 10", "n * 11"))
    changed = p.check("shop")
    assert not changed.get("cached") and not changed["passed"] is None


def test_the_simplest_failing_run_is_shown_first():
    from espalier.annotate import Span
    from espalier.checks import check_rules
    from espalier.design import parse_design
    from espalier.rules import Rule
    design = parse_design("%% flow: f\n%% rule s: never negative\nflowchart LR\n    s[Step]\n")
    spans = [Span(node_id="f.s", span_id=i, parent_id=None, start_seq=i, end_seq=i + 100,
                  inputs={"items": list(range(n))}, output=-1) for i, n in enumerate([40, 9, 2, 25], 1)]
    rule = Rule("f.s", "never negative", lambda ctx: f"{len(ctx.inputs['items'])} items gave {ctx.output}")
    result = check_rules([rule], spans, design, None)[0]
    assert result.examples[0] == "2 items gave -1"


def test_import_writes_design_markers_and_harness_and_tests_still_pass(tmp_path):
    from pathlib import Path
    from espalier.importer import analyze, apply
    from espalier.workspace import Project
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "shop.py").write_text(
        "def price(n):\n    return n * 10\n\n\ndef total(items):\n    if not items:\n        return 0\n"
        "    return sum(price(n) for n in items)\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_shop.py").write_text(
        "from app.shop import total\n\n\ndef test_total():\n    assert total([1, 2]) == 30\n    assert total([]) == 0\n")
    plan = analyze(tmp_path)
    assert plan.entry.endswith("::total") and plan.flow == "shop" and plan.code == "app"
    result = apply(plan)
    assert result["ok"] and result["tests_before"] == result["tests_after"] == "1 passed"
    assert '@node("shop")' in (tmp_path / "app" / "shop.py").read_text()
    assert "from espalier import node" in (tmp_path / "app" / "shop.py").read_text()
    summary = Project(tmp_path).check("shop")
    assert summary["passed"], summary.get("problems") or summary.get("error")
    life = Project(tmp_path).lifecycle()
    assert life["next"]["action"] == "approve"


def test_an_import_that_would_change_the_tests_is_rolled_back(tmp_path, monkeypatch):
    from espalier import importer
    (tmp_path / "app.py").write_text("def run(x):\n    return helper(x)\n\n\ndef helper(x):\n    return x + 1\n")
    (tmp_path / "test_app.py").write_text("from app import run\n\n\ndef test_run():\n    assert run(1) == 2\n")
    original = (tmp_path / "app.py").read_text()
    calls = iter([(0, "1 passed"), (1, "1 failed")])
    monkeypatch.setattr(importer, "_run_tests", lambda root, tests: next(calls))
    result = importer.apply(importer.analyze(tmp_path))
    assert not result["ok"] and "taken out again" in result["message"]
    assert (tmp_path / "app.py").read_text() == original and not (tmp_path / "espalier.json").exists()


def test_importing_twice_keeps_your_design_edits_and_the_first_backup(tmp_path):
    from espalier.importer import analyze, apply
    app = tmp_path / "app"
    app.mkdir()
    (app / "shop.py").write_text("def price(x):\n    return x * 2\n\n\ndef run(x):\n    return price(x)\n")
    (app / "test_shop.py").write_text("from shop import run\n\n\ndef test_run():\n    assert run(2) == 4\n")
    assert apply(analyze(app))["ok"]
    original = (app / ".espalier" / "import" / "backup" / "shop.py").read_text()
    design = app / "design" / "shop.mmd"
    design.write_text(design.read_text() + "%% rule: my own rule\n")
    apply(analyze(app))
    assert "my own rule" in design.read_text()
    assert (app / ".espalier" / "import" / "backup" / "shop.py").read_text() == original  # still the unmarked original


def test_importing_a_home_folder_or_disk_root_is_refused(tmp_path):
    from pathlib import Path
    from espalier.importer import analyze
    plan = analyze(Path.home())
    assert plan.entry is None and "home folder" in " ".join(plan.notes)


def test_scenario_outline_is_refused_not_silently_skipped():
    import pytest
    from espalier.scenarios import parse_feature
    with pytest.raises(ValueError, match="Scenario Outline"):
        parse_feature("Feature: f\n\n  Scenario Outline: a\n    Given <x>\n    Then it succeeds\n")
