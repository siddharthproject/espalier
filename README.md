# Semantic OS

Research prototype of a semantic programming paradigm: you design at a high level
(a flowchart, behavior rules), coding agents write the code, and Semantic OS checks
that the code follows the design, then shows the evidence on your own diagram.

**Start here:** [docs/wireframe-v0.md](docs/wireframe-v0.md), the first end-to-end
slice, run against kaiju-memory's real retrieval pipeline.

## Quick start

```bash
export PYTHONPATH=$PWD:$HOME/projects/kaiju-memory-sos
PY=$HOME/projects/kaiju-memory/.venv/bin/python
$PY -m semantic_os check --design examples/kaiju/design/retrieval.mmd \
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
