# Espalier

Research prototype of a semantic programming paradigm, and a **behavior compiler**: you design
at a high level (a flowchart, behavior rules), coding agents write the code, and Espalier
compiles the code against the design. Compiling deterministically verifies that the code
implements the behaviors the design states, and shows the evidence on your own diagram.

```bash
esp studio            # the IDE: open or create a project
esp compile           # compile the code against the design (writes a receipt)
esp build             # an agent builds the draft; it is compiled, then waits for your approval
```

**Start here:** [docs/wireframe-v0.md](docs/wireframe-v0.md), the first end-to-end
slice, run against kaiju-memory's real retrieval pipeline.

## Quick start

```bash
export PYTHONPATH=$PWD:$HOME/projects/kaiju-memory-sos
PY=$HOME/projects/kaiju-memory/.venv/bin/python
$PY -m espalier compile --design examples/kaiju/design/retrieval.mmd \
  --code ~/projects/kaiju-memory-sos/kaiju_memory \
  --rules examples/kaiju/rules.py --harness examples/kaiju/harness.py -v
PYTHONPATH=. $PY -m pytest -q tests
```

## Docs

- [Vision](docs/vision.md): why this should exist
- [Proposal](docs/proposal.docx) ([plain text](docs/proposal.txt)): the original research monograph
- [Research plan](docs/design/research-plan.md): tracks, entry formats, semantic debugger
- [Compiler lessons](docs/design/compiler-lessons.md): translation validation, annotations
- [Prior art](docs/design/prior-art.md), [Kiro and Intent](docs/design/kiro-and-intent.md), [Critique](docs/design/critique.md)
- [Friction log](docs/dogfood-log.md)
