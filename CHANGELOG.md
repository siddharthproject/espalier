# Changelog

What changed in Espalier, newest first. Each entry says what you can now do, and the compiler idea it
comes from where there is one.

## 2026-11-30 · Rule language, exhaustiveness, effects (`4e86c40`)

### Added
- **Checks in the design.** `%% check <box>: <expression>` is a rule the compiler evaluates itself, with no
  Python definition. An expression can read the box's arguments, `output`, `before` / `after` (the
  watched state), `root` and `world`, and call `len abs min max sum all any set sorted round`. Unsafe
  expressions are rejected when the design loads. *(contract languages: Dafny, Liquid Haskell)*
- **Edge cases from the design.** Every comparison with a whole number in a check names an edge
  (`request.amount_cents > 0` → 0 and 1); the compile fails until some run sits on each side (E0021).
  *(test-case derivation in symbolic execution: KLEE)*
- **Exhaustiveness.** Read from the code alone, a decision fails if an arrow can never be chosen or the code
  chooses a label no arrow has. *(pattern-match exhaustiveness: Rust, OCaml, Elm)*
- **Declared effects.** `%% does <box>: network, database, files, processes, output, clock, randomness, llm`;
  once a design has one, each box may only have the effects it lists (E0020). *(effect systems: Koka)*
- **Unwatched writes.** A box that changes `self.*`, an argument or a default value the harness doesn't watch
  fails (E0019). *(sanitizers: AddressSanitizer)*
- **Error codes.** Every problem starts with a stable code (`[E0013]`); `esp explain E0013` says why it
  matters, how to fix it, and shows an example. *(`rustc --explain`)*
- **Incremental compiling.** A compile, and the mutation gate, are reused when nothing they depend on has
  changed; `esp compile --fresh` forces a full run. *(Bazel, Salsa)*

### Changed
- Counterexamples in the receipt are shown simplest first. *(shrinking: QuickCheck, Hypothesis)*

### Measured
- On the refund experiment, adding checks for the 10 decisions moved planted bugs caught by a rule on their
  own box from 6 to 25 of 37, and found the 1-cent edge case two blind verifiers had missed.

## 2026-11-30 · Isolation, declared writes, mutation gate, research mode (`016626f`)

### Added
- **Builder/tester isolation.** `esp verify` runs a separate agent that writes the checks from the design and
  `esp interface` (signatures, markers, docstrings; no bodies). The guard stops it reading the code or using
  the shell; with `"isolate_checks": true` the builder can't edit the checks.
- **Declared writes.** `watch(lambda: world)` in the harness gives rules `ctx.before`, `ctx.after` and
  `ctx.changes()`. `%% writes <box>: paths` becomes a rule the compiler writes itself, plus "nothing changes
  between boxes". Decisions write nothing unless they say otherwise. *(frame conditions)*
- **Mutation testing.** `esp mutate` plants small bugs (comparisons, constants ±1, deleted writes, and/or,
  negated conditions, dropped operands, changed strings) in every box and helper. `esp compile --mutate` or
  `"mutation_gate": 1.0` makes it part of compiling, with a hint per surviving bug and kill attribution;
  `esp mutate --accept "<reason>"` records known gaps. *(PIT, mutmut)*
- **Research mode.** `"research_mode": true`: with nothing running, the agent can read, search, browse and take
  notes; writes to code, designs and checks are refused with a pointer to `esp plan` / `esp build`.
- **Scaffold.** `esp scaffold` writes `@node` stubs from the design (to `.espalier/scaffold/` when the code has
  no markers yet).
- **Observed origin** for decisions found in existing code.

### Changed
- A box that changes state must have a rule that says what it writes; writes through local aliases count.
- Recording is hermetic (random, `time.time`, `uuid4`, `datetime.now` come from the seed) and replay runs in a
  separate process with another hash seed.
- `receipt.json` is byte-identical for identical inputs and carries content hashes and an input id; the wall
  clock moved to `receipt.meta.json`.
- The receipt headline says which steps are verified only by what they may change.
- Warnings for `%% writes` paths no run changed, and for `is` comparisons on recorded values.

### Fixed
- Two arrows joining one box: the compiler now judges the arrow the run actually came along; several labels
  on one arrow are kept.
- `esp mutate` now reaches conditions inside `choose(...)` and helper functions.
- A design naming `store.orders` now matches a change recorded as `store['orders']`.
- Check files that fail to load give a "DOESN'T COMPILE" message instead of a traceback.

## 2026-11-29 · Versions 1–4 (`3575fd0` … `ebdee42`)
- The compiler, workspace, studio and layered designs, built through Espalier itself and recorded as approved
  versions.

## 2026-11-28 · Start (`99d3928`, `79b6f6b`)
- Initial commit, research proposal and project summary.
