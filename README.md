# Espalier

**Design differently. Write code differently. Compile, and know how it behaves.**

Espalier is a new way to program, built around a **behavior compiler**:

1. **Design differently.** The design is the source of your program, not a sketch next to it:
   flows of boxes, and the rules each box must keep. Any box can have a design of its own, a layer
   down, as far as you need.
2. **Write code differently.** Code is written against the design. Every box is one annotated unit
   of code (`@node("checkout.charge_card")`) that the compiler can see, whoever writes it: you, or
   an agent such as Claude Code or Codex.
3. **Compile.** The behavior compiler runs the code against the design and gives a deterministic
   verdict, with evidence on every box. If the code doesn't do what the design says, it doesn't
   compile. What compiles can become a version you can roll back to.

```bash
esp studio            # the IDE: open or create a project
esp compile           # compile the code against the design (writes a receipt)
esp build             # optional: an agent writes the code; then it is compiled and waits for your approval
```

**Start here:** [docs/wireframe-v0.md](docs/wireframe-v0.md), the first end-to-end
slice, run against kaiju-memory's real retrieval pipeline.

## Quick start

```bash
pip install -e .              # gives you `esp`
esp studio                    # open the studio: New project, Bring in existing code, or Open a project
```

Full walkthrough, including how to connect Claude Code, Codex or your own agent: [docs/quickstart.md](docs/quickstart.md).
(The compiler's own tests: `python -m pytest -q tests`.)

## Docs

- [Vision](docs/vision.md): why this should exist
- [Proposal](docs/proposal.docx) ([plain text](docs/proposal.txt)): the original research monograph
- [Research plan](docs/design/research-plan.md): tracks, entry formats, semantic debugger
- [Compiler lessons](docs/design/compiler-lessons.md): translation validation, annotations
- [Prior art](docs/design/prior-art.md), [Kiro and Intent](docs/design/kiro-and-intent.md), [Critique](docs/design/critique.md)
- [Friction log](docs/dogfood-log.md)

## License

Apache License 2.0, see [LICENSE](LICENSE).
