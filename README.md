# Espalier

**Design differently. Write code differently. Compile, and know how it behaves.**

Programming has moved up a level before. We went from machine code to high-level languages, and a compiler made
sure the high-level program behaved exactly as written once it ran as machine code. Espalier is the next level up:
**you program in design and behavior.** Your development artifacts are the design (flows of steps and their rules) and the
behavior (examples of how it must act). A **design and behavior compiler** takes those artifacts as the source and makes
sure the code, whoever or whatever wrote it, compiles against them.

1. **Design and behavior.** Describe what the program does as flows of steps and the rules each step must keep, plus
   examples of how it should behave. That is the source of your program. Any step can have a design of its own, a layer down.
2. **Code.** A coding agent such as Claude Code or Codex writes the code, or you do. The design and behavior are what it has to meet.
3. **Compile.** The compiler runs the code against your design and behavior and gives a **deterministic verdict**: the same
   code and artifacts always give the same answer. If the code doesn't do what you designed, it doesn't compile. What
   compiles can be saved as a version you can roll back to.

```bash
esp studio            # open the studio: design, build with your agent, compile
```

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
