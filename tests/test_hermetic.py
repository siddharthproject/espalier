"""Recording is hermetic: global random, time.time and uuid4 come from the seed while the harness runs."""
import random
import time
import uuid

from espalier.cli import _hermetic


def test_same_seed_same_values_and_everything_restored_after():
    before = time.time
    with _hermetic(7):
        a = (random.random(), time.time(), uuid.uuid4())
    with _hermetic(7):
        b = (random.random(), time.time(), uuid.uuid4())
    with _hermetic(8):
        c = (random.random(), time.time(), uuid.uuid4())
    assert a == b and a[0] != c[0] and a[2] != c[2]
    assert time.time is before and time.time() > 1_700_000_000 + 10**6


def test_replay_in_a_fresh_process_catches_hash_order(tmp_path):
    import subprocess
    from espalier.workspace import Project
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    p = Project.init(tmp_path, flow="tags")
    p.save_draft("tags", "%% flow: tags\n%% rule pick: returns one of the tags\nflowchart LR\n    pick[Pick a tag]\n")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "__init__.py").write_text("")
    (tmp_path / "src" / "tags.py").write_text(
        'from espalier import node\n\n@node("tags")\ndef run(n):\n    return pick(n)\n\n'
        '@node("tags.pick")\ndef pick(n):\n    return next(iter({f"tag{i}-{n}" for i in range(8)}))\n')
    (tmp_path / "checks").mkdir(exist_ok=True)
    (tmp_path / "checks" / "rules.py").write_text(
        'from espalier import rule\n\n@rule("tags.pick", "returns one of the tags")\n'
        'def one(ctx):\n    return None if ctx.output.startswith("tag") else "not a tag"\n')
    (tmp_path / "checks" / "harness.py").write_text(
        "def run(cases, seed):\n    from src.tags import run as flow\n    for n in range(cases):\n        flow(n)\n")
    result = p.check("tags")
    assert not result["passed"]
    assert any("replay" in x.lower() or "differ" in x.lower() for x in result["problems"] + result["warnings"]), result


def test_datetime_now_is_frozen_too():
    import datetime
    with _hermetic(3):
        a = datetime.datetime.now()
    with _hermetic(3):
        b = datetime.datetime.now()
    assert a == b and datetime.datetime.now().year >= 2026


def test_same_inputs_give_a_byte_identical_receipt_json(tmp_path):
    import subprocess
    from tests.test_frame import CODE, DESIGN, HARNESS, VALUE_RULE
    from espalier.workspace import Project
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
    receipt = tmp_path / ".espalier" / "receipts" / "shop" / "receipt.json"
    p.check("shop"); first = receipt.read_bytes()
    p.check("shop"); again = receipt.read_bytes()
    assert first == again
