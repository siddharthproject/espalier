# Wireframe v0: checking kaiju-memory's retrieval against its design

Built 2026-11-29. The first end-to-end slice of Semantic OS, run on a real system
(kaiju-memory) rather than a toy.

## What it does

```
Mermaid design ──► coverage: is every box annotated in the code exactly once?
      │
      ├──► run the real code with generated cases (fake LLM + embeddings only)
      │        └── each annotated box records a span: inputs, output, timing, nesting
      │
      ├──► conformance: does every recorded run follow the design's arrows?
      ├──► rules: does every run of a box satisfy that box's behavior rules?
      │
      └──► receipt: the user's own diagram colored by verdict, plus a clickable viewer
                    (click a box → its rules, counterexamples, and recorded runs)
```

One mechanism, the `@node("flow.step")` annotation, drives testing, rule checking, flow
checking and the debugger view.

## The pieces

| Piece | File | What it does |
|---|---|---|
| Annotations | `semantic_os/annotate.py` | `@node(...)` decorator or `with node(...)` block. Records nested spans when recording is on; does nothing otherwise. Works across `asyncio.gather`. |
| Design | `semantic_os/design.py` | Parses a Mermaid flowchart (with `%% flow: name`) into boxes and arrows. |
| Checks | `semantic_os/checks.py` | Coverage (static scan for annotations), conformance (span tree vs. arrows), rules (per-box behavior). |
| Rules | `semantic_os/rules.py` | `@rule(node_id, description)`; a rule returns `None` or a counterexample. |
| Receipt | `semantic_os/receipt.py` | Verdict per box: *tested*, *observed* (ran in order, no rules), *failed*, *not run*, *not annotated*, *undeclared*. Markdown and HTML. |
| CLI | `semantic_os/cli.py` | `python -m semantic_os check ...`; exits 1 on a failing receipt. |
| Claude Code hook | `semantic_os/hook.py` | Stop hook: exits 2 with the receipt's problems so the agent must fix them before finishing. |
| Kaiju example | `examples/kaiju/` | Two designs, rules written from the design, a harness that drives the real pipeline. |
| Tests | `tests/test_semantic_os.py` | 13 tests of the checker itself (parsing, recording, each kind of violation). |

## What happened on kaiju-memory

The real retrieval pipeline was annotated (8 boxes, 30 added lines, no logic changed) on
branch `semantic-os/retrieval-annotations` in the worktree `~/projects/kaiju-memory-sos`.
The main kaiju checkout is untouched.

**Run 1: against the design as documented in ARCHITECTURE.md.**
FAIL. Three steps run in the code but are not in the documented design: *augment*,
*post-rank*, *record access*. The architecture doc had drifted from the code. The
receipt draws them on the diagram as red dashed boxes.

**Run 2: against the reconciled design** (`retrieval.mmd`, which adds those steps).
FAIL on one box: **Add related context** violated *adds related context only from
memories the user can access* in 180 of 200 runs. Example counterexample:

> Bob received related context from memory 'Carol's private note: fastembed connection
> pooling has a kno…' owned by Carol, not shared with Bob (sent to the post-rank LLM)

This is a real gap in kaiju's code: `Augmenter._related_snippets` fetches every memory
linked to an entity without calling `can_access`, and the post-ranker puts those
snippets into its LLM prompt. They do not reach the bundle returned to the user, so the
end-to-end rule passed; only the per-box rule caught it. Impact today is limited (kaiju
runs single-user), but it matters as soon as `share`/`unshare` are used between users.

**Run 3: after a fix** (`examples/kaiju/patches/02-fix-augmenter-access.patch`: pass
`user_id` to the augmenter and skip memories the user can't access).
PASS: 6 boxes *tested*, 2 *observed*, on 3 seeds × 300 cases. Related context still
appears in 727 of 1,345 post-rank candidates, now only from the user's own or shared
memories, so the pass isn't vacuous. Kaiju's own 6 tests still pass.

## How to run it

```bash
cd ~/projects/semantic-os
export PYTHONPATH=$PWD:$HOME/projects/kaiju-memory-sos
PY=$HOME/projects/kaiju-memory/.venv/bin/python
$PY -m semantic_os check \
  --design examples/kaiju/design/retrieval.mmd \
  --code ~/projects/kaiju-memory-sos/kaiju_memory \
  --rules examples/kaiju/rules.py --harness examples/kaiju/harness.py \
  --cases 300 --out sos-out/latest -v
python3 -m http.server 8765 --directory sos-out   # open http://localhost:8765/latest/receipt.html
```

Unit tests: `PYTHONPATH=. $PY -m pytest -q tests`

## Honest limits

- **Rules are Python.** They are written from the design, but in code. A rule format
  that lives next to the diagram (BDD-style or a small expression language) is needed.
- **The harness is hand-written** (~200 lines): world generator, fake LLM and embedder.
  It's the largest piece and the next thing to generate from the design's types.
- **Evidence, not proof.** *Tested* means no counterexample in the generated runs.
- **Joins are approximate.** Mermaid can't say whether a box needs *all* or *any* of
  its incoming arrows; conformance requires at least one predecessor to have run and
  every predecessor that ran to have finished first.
- **Analyze query and record access have no rules,** so they're only *observed*.
- **Not yet tried:** an agent building code *from* the design with the hook gating it
  (the hook is tested on its own, not installed anywhere), and production traces.
