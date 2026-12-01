# Changelog

What changed in Espalier, newest first. Each entry says what you can now do, and the compiler idea it
comes from where there is one.

## 2026-12-01 · Design and build with your agent, held to the design

### Fixed
- **More compiler hardening.** A harness that raises or calls `sys.exit()` is reported in plain words with the file and line, not a traceback. A
  `%% check` expression that multiplies by a number above 10,000, is enormous, or takes over 2 seconds is refused or stopped instead of eating memory
  or hanging. A replay that runs over 10 minutes is stopped with a message. Object addresses (`0x7f…`) in failure text no longer make two identical
  compiles produce different receipts.
- **Builders no longer have to learn the scenario API from another project.** The build brief now explains scenarios and the step definitions
  file; `esp scaffold` writes a starter `checks/steps.py` with one stub per Given/When/Then line nothing covers (it won't touch lines already
  defined); quoted step values may hold escaped quotes and `\n`; and scaffold no longer writes a broken rules file when a rule's text contains
  double quotes or backslashes.
- **A scenario can say a failure is expected in plain words.** Besides "it fails", a Then line can be "it is rejected", "it is rejected with …",
  "it raises ValueError" or "it is reported as <anything>". Before, only a line starting "it fails" counted, so a design that said "it is reported
  as an invalid version" could not be built as written. A step placeholder named `{rest}` takes everything left on the line.
- **`esp compile` compiles every flow.** With several flows and no `--flow` it used to compile only the first and print one verdict, so you
  thought the project compiled. It now compiles all of them, and the commands that change or show one flow (`rule`, `add-step`, `show`,
  and so on) ask you to say which with `--flow` instead of quietly using the first. It also no longer prints a receipt path that isn't there.
- **"The agent is building" no longer sticks once the code compiled.** When an agent compiled the project itself, the bar could keep saying
  the agent was building and hide *Save version*. If the code has compiled against today's design, nothing is waiting, and Save shows.
- **Compiler and import hardening, found by simulation.** A compile that runs too long (a harness that loops, sleeps or waits for input)
  is stopped after `compile_timeout` seconds (default 900) with a plain message, its whole process group is killed (no orphan compiles
  overwriting newer receipts), and it can no longer read your terminal. A half-written cache, receipt or build state no longer bricks the
  project. If the fresh-process replay can't run, the receipt now says determinism wasn't verified (it used to pass silently). A
  `Scenario Outline` is refused with a clear message instead of being skipped and passing. Importing twice no longer overwrites your design
  edits or your original backup, and importing a home folder or disk root is refused. Studio import errors are messages, not server errors.
- **Compile status could be wrong; found by simulation.** Edits to a helper beside your checks (e.g. `checks/fakes.py`) and to data
  files in your code now count as drift (before, the studio said "compiled ✓" while `--fresh` failed). An edit made *during* a
  compile is no longer recorded as seen. A compile killed halfway no longer leaves a stuck "found problems" with no boxes: Compile
  shows again. When the compiler can't run (an import error, a missing module) the bar says why. If you changed both the design and
  the code by hand, Compile shows next to Build. *Save version* no longer appears for a changed note or setting. The studio reloads
  `espalier.json` when you edit it elsewhere. A design that can't be read is a message, not a traceback.
- **Design-change fence: holes found by simulation.** The agent can no longer edit `espalier.json` (which holds the ask/auto
  setting) during a build, plan or verify; `Design/`, `DESIGN/` and `design/../design/` count as the design folder (macOS
  ignores case); planning really is inner layers only; `--designs ./design` or an absolute path no longer disables the fence;
  a half-written state or settings file no longer crashes the guard (a crash let the call through), and those files are now
  written atomically. The tool server reads the ask/auto mode fresh (it used to stay on the mode it started with and strand the
  agent); *Keep* after *Allow* takes the permission back; a refused build no longer wipes a pending request; `allow` must be a
  real true/false; a corrupt request file is ignored instead of erroring; the change log can't be forged with newlines; the
  agent's contract and tool instructions now mention `esp_request_design_change`.

### Added
- **A real quick start, and the project is open source (Apache 2.0).** `docs/quickstart.md` walks through opening the studio, connecting
  Claude Code, Codex or your own agent (what each needs, what Espalier sets up, the tools an agent gets), the lifecycle, the colours,
  and ask-versus-auto design changes. The welcome screen now shows how to connect an agent, and the README quick start is current.
- **One lifecycle, read from watermarks.** The studio now shows only the step that is due. Design moved since the code was
  built: **Build N changes**. Code, checks or design moved since the last compile: **Compile** (or turn on *Compile
  automatically* and it runs by itself). Everything in step: no Build, no Compile, just "Built and compiled ✓" (and **Save
  version** if unsaved). "Built" is the design the code last compiled against, no longer the last saved version, so a
  project whose code already has a marker for every step no longer asks you to build it again.
- **Changes view keeps the stage colours.** Boxes stay blue / green / red (with the yellow triangle); only what changed since the
  last saved version gets a coloured outline (purple added, pink updated, orange removed). With no saved version there is
  nothing to compare, so no diff is drawn: before, every box looked "added" and hid the compile result.
- **Steps with code show as built, even with no saved version or compile.** A step counts as built when a function in the code
  carries its marker; before, only steps in a saved version did, so a project with code looked like a fresh draft. There is
  also a **Compile** button beside Build and Save version: it runs the compiler on the code now and turns boxes green or red,
  without the agent and without saving.
- **Box positions are saved in a hidden file.** Where you drag a box (studio-only information) is kept in
  `.espalier/studio.json`: hidden, gitignored, never part of a version and never in your Mermaid. It now travels with the
  project folder instead of living in one browser.
- **Everyone lands on the simple screen.** A browser that had once switched to all panels stayed there (the preference is per
  address, so `localhost` and `127.0.0.1` each remember their own). The preference has a new key, so the simple screen is the
  start again; "Show all panels" in the project menu still gets the full view, and "Back to the simple screen" returns.
- **Colours by stage.** Draft steps are blue (dashed until code exists, solid once the agent has built them). After a
  compile each step is green (it compiles) or red (it doesn't). A green step that compiled with a warning, or with no rule
  saying what it must do, gets a yellow triangle in its corner (hover for the warning). The strip above the diagram counts
  each. The diff has its own colours: purple added, pink updated, orange removed.
- **Saving a version is no longer blocked by Espalier's own files.** Helpers beside your checks (e.g. `checks/fakes.py`) and
  the generated `notes/brief.md` are no longer flagged as "other files". If there are really other files (your own notes),
  the dialog now has a **Commit those files too** button, instead of pointing at a tick box that wasn't there.
- **Draft → Built → Compiled → Saved, shown.** Above the diagram a strip counts the steps at each stage (Draft 3 → Built 2 →
  Compiled 6 · Not saved), and every box is coloured by its own stage (blue draft, violet built, teal compiled). The diff
  keeps its own colours (added / changed / removed) in the Changes view.
- **Saving a version is its own button.** Compiling no longer turns Build into Save: *Save version* sits beside Build
  and is on whenever the code compiles and differs from the last version.
- **Saving after the agent touched files no longer fails.** If something changed after the build compiled (the agent
  answered a question and wrote a note, you edited a file), Save version compiles again first and records only if that
  compiles; a change that breaks the compile still blocks it, naming the files.
- **Design changes during a build: ask, or auto-accept.** A selector in the bar sets whether the agent must ask before
  changing the design when it can't build something as written (default *Ask*), or may just do it (*Auto-accept*; each
  change shows up as a change, and is logged in `.espalier/build/design-changes.md`). When it asks, the agent calls the
  new `esp_request_design_change` tool; you see why and what it needs, and **Allow it** or **Keep the design as it is**
  (your answer is typed to the agent). The guard enforces it: without your OK or auto, design edits stay blocked.
- **Edit the flow like a diagram.** *Edit* adds **+ Step** and **+ Decision**. Drag a box to move it (positions are
  kept in your browser). A selected box shows a blue dot: drag it onto another box to draw a line. Click a line to
  label it, delete it, or drag either end onto another box to reconnect it. **Delete** (or the red button) removes
  the selected box or line; ⌘Z undoes. No Mermaid typing.
- **Scenarios say whose they are.** The agent tags each one `@stated` (follows from what you said) or `@assumed`
  (it extrapolated); the screen shows "you said this" or "agent's guess" with **Keep**, and **Keep all guesses** /
  **Ask the agent which are mine** for older ones. The agent is told to write scenarios at your level of detail.
- **Design in conversation.** "Start designing with Claude Code" (or Codex) opens a live session with your agent in
  the studio's terminal, in the project folder: research, talk it through, try ideas. The agent knows the project and
  the design formats and keeps the design current as you agree on things; the canvas updates as it does. Resume it
  any time ("Continue designing", `esp design --resume`). With your own agent, Espalier gives you the opening prompt.
- **The design artifact is two standard formats:** Mermaid flows (`design/<flow>.mmd`, rules as `%%` lines) and
  Gherkin scenarios (`design/<flow>.feature`). A design turn can't end until both parse.
- **Scenarios view** for each flow: edit its Gherkin visually (scenario cards with Given/When/Then rows) or as text.
  Saved only if it parses.
- **Build from Espalier's skeleton.** Before any agent builds, Espalier writes the code skeleton from the design
  (every step's function with its @node marker, every decision's choose(...), each step's rules); the agent fills in
  the bodies and is told not to add, remove or rename markers. "Build with Claude Code, watching" runs the build as a
  live session; Build still runs it in the background.
- `esp design` / `esp design --resume` / `esp design --build` start these conversations from a terminal.

### Changed
- Tests are scenarios: while designing or building, agents can't write Python test files (`test_*.py`, `tests/`);
  they write scenarios in the design and step definitions in `checks/steps.py`.
- While designing, the agent can do anything except write the project's code, checks or Python tests.
- After a recorded version, the next step is "Change the design", then build again: the loop.
- Build refuses an empty design, and an empty design no longer shows Build or Compile as done.

### Fixed
- **"State changes only inside the boxes" no longer fails scenarios that are fine.** The rule looked up a run's steps by run
  number in the harness's recording, but numbers restart at 1 in every recording, so a scenario was compared with an
  unrelated run. It now uses the steps of the run it is checking.
- The hook commands accepted only the plan and build stages, so the verify stage's hooks (and the new design stage's)
  would have crashed, and a crashed hook blocks the agent. They accept every stage now, with a test that runs them.

### The simple screen (replaces the busy one)
- One window: the design on top, your agent (Claude Code, Codex, or your own command) in a terminal below that starts
  with the project, and a header with a Changes / Draft / Built switch, one status line and one button.
- **Changes** draws the draft over the built design: added steps green, changed amber, removed ones kept in place in
  red and dashed, with a list of what changed beneath. **Draft** is the design the next build will make; **Built** is
  the frozen design the code was generated from.
- **Build** tells the agent already running in the terminal to build (or starts one), after Espalier has written the
  code skeleton and put the project in build mode. When the agent says it's done, Espalier compiles it as the build
  and sends any errors straight back to the agent until it compiles; **Save version** then records it.
- A project that has code but no design says so on the screen, with a button to draw the design from the code.
- Everything else (files, versions, tests, questions, the old panels) is one menu item away: "Show all panels".
- The agent works freely while designing. The hooks no longer block code or tests there; only Espalier's own state
  and anywhere outside the project are off limits. While building, the design is frozen.

### Fixed
- A design that was never built (a new flow, or one renamed) lost the Changes view and its "Build N changes" count,
  because there was no built version to compare with. It now shows everything as new (green) and keeps the count.
- The Build button was pushed off the edge of narrow windows by the status text; the text now shrinks instead.
- Build now stops on undecided questions in the design with a dialog on the screen: answer each in your own words, pick
  an option, or let the agent decide, then build. Before, it showed a one-line message and the screen had no place to
  answer them.
- A design that can't be built (for example a flow renamed inside its file) now says so in the status line.
- The status text beside the Build button was squeezed to nothing by a spacer.
- Whether a conversation was started in a project is kept in the project, so changing the studio's port no longer
  starts a fresh conversation instead of resuming yours.
- The design didn't redraw while you were talking to the agent: the page skips redrawing while you type in a text
  box, and the terminal counted as one. It now redraws the design when it changes, with the terminal focused.
- An agent that renamed a flow inside its file (`%% flow: x` in `y.mmd`) made the file and flow disagree. It is now
  flagged when the agent ends its turn, and the agent is told to keep them equal.
- When an agent finished a build, the compile gate crashed and silently did nothing (an `else:` had been dropped from
  the stop hook). It now compiles the build and returns failures to the agent; a test covers it.

### Verified for real
- With Claude Code signed in: a description in words became a five-step design with rules, a background build wrote
  the code against it, and it compiled. The design conversation launches Claude Code in the studio's terminal.
  A full design conversation and a watched build have not yet been taken end to end.

## 2026-12-01 · Connect an agent, and a terminal in the studio

### Added
- **Connect an agent** (studio: the status bar, the project menu, or the bar's first step when nothing is
  connected). It shows whether Claude Code and Codex are installed and signed in (`claude auth status`), with a
  Sign in button for each, a field for an Anthropic or OpenAI API key, and "My own agent" for hand-off. Keys are
  saved in `~/.config/espalier/credentials.json` (readable only by you, never in a project) and passed to the
  agents Espalier starts.
- **A terminal in the studio** (bottom panel, Terminal tab): your shell in the project folder, so sign-ins and
  commands don't need another app. Sign in buttons open it with the login command already running.
- When the agent isn't ready, "Connect an agent" is the lifecycle's next step, and Build opens the connect screen
  instead of failing.

### Fixed
- The session panel said "✓ Agent writes code → ✗ Doesn't compile" when the agent never started; it now says
  "✗ Agent couldn't start".

### Not yet verified
- A real build through a signed-in Claude Code from the studio has not been run end to end yet; until now the
  agent path was only tested with a stand-in agent.

## 2026-11-30 · Project lifecycle and import

### Added
- **Bring in existing code.** `esp import <folder>` (and "Bring in existing code" in the studio) reads a project
  built elsewhere and writes everything Espalier needs: `espalier.json`, a design drawn from the code's call tree
  (a function that calls others gets an inner layer), one `@node` marker line per function, and a harness that runs
  the project's own tests as the compile's cases. Nothing is written without `--yes` (or Import in the studio) after
  a preview. The tests run before and after the markers go in; if their result changes, the markers come out again
  and nothing else is written. Originals are backed up in `.espalier/import/backup/`. Steps found in the code are
  marked "observed"; boxes that change state are listed as to-dos instead of invented rules.
- **The lifecycle.** Every project goes Research → Design → Build → Compile → Version. `esp` (no arguments) and
  `esp next` show where the project stands and the one next step; the studio shows the same as a bar at the top,
  with a button for that step.
- **New project from words.** `esp new <name> "what it should do"` and the studio's "New project" create the
  project, keep the words as the first research note (`notes/brief.md`), and draft the design from them. If no
  model is available, it says so and the project is still created.
- **A welcome with three doors:** New project, Bring in existing code, Open a project. Opening a folder that has
  code but no Espalier project offers to import it instead of failing.
- `%% can-stop-after: start, <box>` in a design: a run may end there (for code that returns early).

### Changed
- `esp init` in a folder that already has code points to `esp import` (or `esp init --empty`).
- Recording a version no longer needs an agent build: code you wrote or imported can be recorded once it
  compiles and the compile is current. Files that look like secrets are still refused.
- The folder browser says whether a folder holds Python code (and never looks inside other folders to find out).
- The next step follows what is really true. With no model signed in, it offers the model-free path ("Add the
  first step", then "Write the code" from `esp scaffold`, then "Fill in the code" while stubs remain); it never
  says "wait for the build" when nothing is building; a code change after a version leads to Compile, then Record.
- Plainer messages: a short "isn't signed in" with the fix; approve explains `--unattended`; compile prints its
  warnings and what "ran with no rule" means; `esp add-step` warns about a step that isn't connected; import
  to-dos come with the command to run; a code-only version lists the files it changed.
- Steps can be named by their label in commands (`--step "Add tip"`), not only by their id.
- In the studio: "Add the first step" and "Write the code" act directly; "or write it yourself" sits beside Build.

### Checked by
- Simulated users (a new developer, a returning user, someone importing a project, and a novice developer twice).
  The novice went from guessing commands to reaching a recorded version in all three journeys by following `esp`
  alone (knowing the next step 2.5 → 4.5 of 5; recovering from failures 2 → 4.5).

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
