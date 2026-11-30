# Friction log

Every time working through the design was harder than it should be. Raw material for
UX and design decisions. Newest first.

## 2026-11-30 (late): it's a compiler, not a checker

Espalier is positioned as a **behavior compiler**. The design is the source, and compiling
deterministically verifies that the code implements the behaviors it states. Everything users see
says so:

- the commands are `esp compile`, `esp build --compile` and `esp plan --compile`
- receipts read "COMPILES · 5 of 6 steps verified by rules" or "DOESN'T COMPILE · …"
- the verdicts are *verified* and *no rule*
- a rule's code is its *definition*
- the agent's tool is `esp_compile`, and the Stop hook is `stop-compile`

Old commands (`esp check`, `--check`, `stop-check`) still work, unlisted.

"Proven" was considered for the verdict and rejected. The compiler runs generated cases, so a
pass is strong evidence, not a proof, and the receipt says so.

## 2026-11-30 (night): a cold start like an IDE

`esp studio` outside a project now opens a welcome screen instead of an error. It has:

- **Start:** New project, Open project, Try the example
- **Recent** projects
- **How it works**, in three steps
- **Walkthroughs** that open the right panel once a project is open
- **Keyboard** shortcuts

The same page is a Welcome tab inside a project, and the 🌿 menu opens, creates and closes projects.

1. **The folder picker is the security-relevant part, so it was designed and checked first**
   (`browse`). It lists folder names only, never files or hidden folders, and never anything
   outside your home folder, including links that lead outside. A folder counts as a project only
   with `espalier.json` (or the old name). Removing those checks on purpose broke exactly those
   rules.
2. **My test suite wrote into the user's real recent-projects list.** Fixed with an autouse
   fixture that gives every test a private `ESPALIER_HOME`.
3. **Two UI bugs from hiding panels.** A grid with hidden items put the welcome page in a
   0px column. And double-click in the folder list never worked, because the first click redrew
   the list. One click now enters a folder, and projects have an Open button.

## 2026-11-30 (evening): testing, apart from development

What a test is here: evidence that behavior is built the way the design says. Tests are kept at
two levels:

- **In the compiler** (`design/<flow>.feature`). These are small, self-contained, one flow,
  against the fake test world, and run on every check. They can't drift: change the design and
  they fail until they're updated with it.
- **On demand**, in a separate Tests panel. Tests are either **kept** (`scenarios/`, committed)
  or **run once** (`.espalier/scratch/`, not committed). Integration, latency, what-ifs and
  cross-flow checks live here.

A test can move into the compiler only through the `promote` flow. It refuses anything that needs
real services, spans flows, isn't reliably passing, or is slower than 2 seconds, and it names
every reason at once. Removing two of its checks on purpose broke exactly those two rules.

1. **Scenarios are Gherkin, checked on recorded runs.** Built-in Then steps (`"Allowed?" takes
   "no"`, `"Deny with the reason" ran`, `answers within 5 ms for 95% of runs`) need no code,
   because every run is recorded. Agents only write the Given/When glue in `checks/steps.py`.
2. **Exploring found a real gap in Espalier itself.** The scenario "a plan writes without saying
   which file" showed the guard *allows* it. No rule or decision covers that case, so the studio
   flags it "Nobody decided this", with a choice to keep the behavior as stated, ask about it on
   the box, or change the design. The same exploration through a symlink pointing outside the
   project was covered: the guard resolves the link and the "outside the project" rule applied.
3. **The design's rules also judge scenario runs.** A scenario fails if any rule breaks on its
   runs, and rules that applied are listed. A rule that needs the harness's world is skipped
   rather than reported as a false failure.
4. **A cross-flow scenario was refused by the gate**, as designed. "The Claude fence really
   blocks code during a plan" touches agent_run and guard, so it stays on demand.
5. **The commit scanner caught a fake secret in a scenario.** Gherkin can't split a string, so
   the fake secret now lives in a step that builds it at runtime.
6. **Tests know when they're stale.** Each run fingerprints what the design said about every box
   it touched. Changing a box marks those tests "may be stale" without blocking anything.

## 2026-11-30 (later): renamed to Espalier

Semantic OS is now **Espalier**: a fruit tree trained to grow along a frame. The agent grows the
code, but only along the shape your design sets. What changed:

- the package is `espalier` and the CLI is `esp`
- project state is in `.espalier/` and the config is `espalier.json`
- the MCP server is `espalier`, with tools `esp_*`

Older projects keep working without changes. `semantic-os.json` is still read, `.semantic-os/`
moves to `.espalier/` on first use, `from semantic_os import node` resolves to Espalier, `sos`
still runs, and an old contract block in CLAUDE.md or AGENTS.md is replaced, not duplicated.
Older entries below were updated to the new name.

The rename touched old test fixtures with fake secrets, and the build's secret scanner caught
them. A mechanical rename also broke a real worktree path in an old doc (`kaiju-memory-sos`),
which was put back by hand.

## 2026-11-30: the studio becomes an IDE

Two critics, an IDE power user and a visual-tool designer, independently said the studio was a
page, not a workbench. There was no project tree, no links from design to code to evidence, problems
were scattered across the page, and agent runs were invisible. The rebuild follows their shared plan:

- a design tree (flow › box › inner layer)
- editor tabs over designs, code, receipts, diffs and versions
- one diagram with three overlays: fill shows the check result, border colour shows who decided,
  dashes show what isn't built yet
- an inspector with box ↔ code ↔ rule ↔ evidence links
- Problems, Questions, Session and Output panels
- a status bar, a ⌘K palette and keyboard navigation

1. **The only security-relevant piece was designed and checked first.** Reading project files
   into the browser is the `file_view` flow: it never shows files outside the project, private
   state or secrets, and it caps file size. Sabotaging it (dropping the secret check, allowing paths
   outside the project) broke exactly those rules. Everything else is UI, checked by tests and by
   looking at it in the browser pane.
2. **The secret scanner kept blocking honest builds.** Its own module was named `secretscan.py`,
   the test fixtures contained fake keys, and `token=False` in a function call looked like an
   assignment. Booleans and `None` no longer count as secrets, the fake secrets are built at
   runtime, and the module is now `leaks.py`.
3. **Receipts couldn't be linked to a box.** They only had `#span-N` anchors. They now accept
   `#node-<id>`, so "evidence" opens on the box itself.
4. **Packaging bug found along the way.** `pyproject.toml` listed only `espalier`, so a wheel
   would have shipped without `espalier.agents`.

## 2026-11-29 (night): the agent layer, built with Espalier itself

The middle layer between Espalier and coding agents (adapters for Claude Code, Codex and
hand-off; a guard hook; a Stop hook; the esp MCP tool server; the CLAUDE.md/AGENTS.md
contract) was designed as three flows in `design/` (`agent_run`, `guard`, `mcp`, plus an inner
layer for `agent_run.launch`). It was then built in hand-off mode, with Claude as the agent,
until `esp build --check` passed.

1. **The checker caught two weak rules of mine.**
   - "A decision the agent records is never stated" only looked at the test world, which the
     probe never alters. It now also checks what the agent was told.
   - "Notifications get no reply" could never be probed, because every run it applied to
     returned `None`. That was a framework gap: probes only built wrong outputs from runs where
     the rule passed. They now also borrow the step's outputs from runs the rule didn't apply to.
2. **Sabotage was caught by the right rule each time.** I broke three things on purpose:
   - Let a build edit the user's layer.
   - Baked the wrong stage into the guard hook.
   - Let the agent record *stated* decisions.

   Each broke exactly the rule written for it.
3. **An unverifiable fact became an *assumed* decision, not a silent guess.** Codex isn't
   installed here, so its CLI flags are recorded as `(assumed)` in the inner layer. The receipt
   carries that warning until someone verifies them or overrides `agent_args.codex`.
4. **The secret scanner blocked the framework's own build.** `TOKEN = secrets.token_urlsafe(16)`
   in `studio.py` looked like a key assignment. Assignments whose value is code or a placeholder
   no longer count.
5. **Name clash.** `esp connect` already meant "connect two steps", so the agent setup command
   is `esp setup`. A design-level registry of command names would have caught this before the
   build. The tests caught it here.
6. **Only the designed core is checked.** `espalier/agents/` (the designed core) is checked;
   the glue (`connect.py`, CLI wiring) is covered by pytest only. The approval screen lists that
   glue as "outside code/checks/design". That's honest, but a framework that builds itself will
   want several code roots.

## 2026-11-29 (later still): critique round 2, the same four developers

The critics re-tested their own projects against the round 1 fixes. Most round 1 problems
were confirmed fixed: failure-path rules really run, empty passes fail, routing is checked,
rollback is safe, and approval exists. The checker was no longer the main problem. What
remained was **evidence that looked trustworthy but wasn't**, and **a workflow that fought git**.

| Found by | Problem | Fixed by |
|---|---|---|
| 1, 2, 3 | The "can this rule fail?" probe warned on good rules (ones that read the test world or the step's inputs), so the warning fired on working and broken code alike, and people learned to ignore it | The checker watches what each rule reads. It probes outputs and/or inputs only if the rule reads them. A rule that reads only the world or the flow run gets a note ("the probe does not apply"), not a warning. A rule that reads nothing is flagged as unable to fail |
| 1 | Rules saw objects as they were at the end of the run: a later step changed an earlier step's output, so a correct step failed its rule | Inputs and outputs are deep-copied when recorded |
| 4 | Code between steps could return early, skip the rest of the flow and still PASS | Every run must reach an ending step (one with no outgoing arrows), or it fails, naming where it stopped |
| 4 | A decision chose "suspicious", the code ignored it, and the receipt *also* said the 'suspicious' arrow was never taken ("Extend the harness") | Arrows a decision chose count as reached; only the misrouting is reported |
| 1 | `choose()` can't name an unlabeled arrow, and nothing said so | A decision with unlabeled arrows fails with "label its arrows first (`esp label …`)". A plain step with one labeled arrow is no longer treated as a decision |
| 4 | Secrets were detected only by file name: a `.yaml` holding a Postgres URL with its password inline was committed | File contents are scanned for URLs with passwords, cloud keys, private keys, API tokens and password assignments |
| 3, 4 | Approval was an honor system: an agent could approve under your name, and a weakened check showed only as a file name | Approval shows the **diff of the rules and harness**, and warns when the code and its checks changed together. It records `Approved-via` (studio / terminal / unattended). `esp approve` refuses without a terminal unless `--unattended`. Changed files outside the code, checks and design need explicit opt-in. Still not proof of identity (see below) |
| 3 | Failed attempts vanished from the record | The version keeps its failed-attempt count (`Failed-attempts:` trailer) and a copy of the build log, attempts and brief |
| 1 | `esp versions` missed changes made after the build started | The version summary is worked out at approval, from built vs. draft |
| 1, 2, 3, 4 | Any uncommitted file blocked a build, including the ones `esp scaffold` and `esp rename-id` had just written, and brownfield edits made first | A build can start with files already changed. They are recorded and shown at approval as "changed before the build started" |
| 4 | After a crash, the old `.md`/`.html` receipt still said PASS; a stale `problems.md` leaked into unrelated runs | Every receipt file is deleted before a check; problems are cleared at build start and on a pass |
| 1 | `add-step --after` on a step with two arrows silently made a branch | It now refuses and asks for `--before` or `--branch`. After a decision it branches and says so. Every placement is named in the edit output |
| 2, 4 | Default-argument clocks and IDs (`clock=datetime.now`), class-level shared lists (`Cls.seen.append`, `self.seen.append`), and `importlib.import_module` slipped past the static check | Defaults are followed as calls. Mutable class attributes count as shared state. Dynamic imports and `exec`/`eval` are listed as unresolved |
| 3 | "Open that run" landed on the wrong place; a FAIL headline didn't say what failed; fake services' internals cluttered recorded inputs | The receipt opens `#span-N` (finds the step, expands the run and scrolls to it, even if the diagram library fails to load). The FAIL headline names the first problem. Random generators, functions and modules are left out of recorded values |

Still open, honestly:
- **A rule that copies the code's bug passes.** The same agent writes both. Showing the
  checks diff at approval is the mitigation; separate review of checks (or a different
  agent writing them from the design) is the real fix.
- **Approval identity is not verified.** A local tool can't prove a person pressed the
  button. It only records how the approval was given. Real identity needs a server with
  sign-in.
- **Branches inside a step that the harness never reaches** still pass. Line and branch
  coverage per step is the next check.
- **No `esp adopt`** (proposing a design from existing code) yet. Version history is
  still local, apart from the commit trailers.

## 2026-11-29 (later): critique round 1, four simulated developers

Four critic agents, each a different kind of developer, built a sample project with `esp`
and the studio, acting as the coding agent themselves in hand-off mode. Their projects:
- invite a teammate (a greenfield backend developer)
- adopting it on a messy checkout (a tech lead with an existing service)
- CRM lead routing (an architect who doesn't read code)
- maintenance sabotage on the refunds demo (a staff engineer)

They agreed on one thing: **a green receipt could not be trusted.**

| Found by | Problem | Fixed by |
|---|---|---|
| 1, 4 | A pass could be empty: a new step that never ran, a rule checked 0 times | A step that never ran, a rule that never applied, and an arrow no run took all fail |
| 2 | Rules skipped runs where the step raised, but still showed ✓ 75/75 | Rules run on failed runs (`ctx.failed`). `NOT_APPLICABLE` is counted separately: "held in 40 of 40, 60 not applicable" |
| 1, 3, 4 | A rule that can't fail showed as *tested* | A sensitivity probe re-runs each rule on wrong outputs taken from other runs, plus small changes. If none make it fail, there's a warning |
| 4 | Approving after "suspicious" passed (branches unchecked) | `choose("label")` in a decision. The checker fails runs that go down another arrow, or decisions that never say |
| 4 | A stale receipt from a crashed run was stamped as a version | The receipt is deleted before every run, and its timestamp is checked |
| 2, 4 | Dict "db" writes, `print`, `os.system` and `getattr` dispatch were invisible | Detected as I/O outside steps, or listed as unresolved |
| 4 | `build --check` ran `git add -A`, committing `.env.local` and work in progress | Checking needs an active build. A pass waits for **approval**. Only the changed files are committed, and nothing else may be staged. Files that look like secrets are refused |
| 3 | No sign-off, no audit trail | Approve with a note. `Approved-by` and `Espalier-Version` trailers go in the commit. Each version keeps its frozen receipt |
| 4 | Rollback used `git revert` over a range: it wedged the repo, undid foreign commits silently, and recorded failing versions | Rollback restores the tree (`read-tree`), runs checks first and changes nothing if they fail, restores HEAD on any error, and names foreign commits it would undo (the CLI asks for `--yes`) |
| 1, 2, 3 | A "Start" placeholder step, no way to change an id, add a flow, mark a decision or label an arrow, and edits with silent side effects | Flows start empty. Added `rename-id` (rewrites `@node`/`@rule` in code), `flow`, `mark`, `label`, `brief` and `scaffold` (failing rule stubs). Every edit prints the resulting arrows, and removed rules are named |
| 3 | The receipt's words were opaque; counterexamples weren't linked to runs; "observed" looked like a warning | Verdicts renamed (*unchecked*, grey) with a legend and plain meanings. Counterexample runs are listed first, with every field (no hidden fields; `%% hide:` is opt-in). The headline is "PASS · 2 of 5 steps checked by rules, 3 ran unchecked" |
| studio | Polling redrew the page every 2.5 s, so buttons moved under clicks and the build mode reset | Redraw only on change; remember the mode |

Not done yet: mutation testing of code (the probe alters outputs, not code), proposing a
design from existing code (`esp adopt`), version history that survives a clone (git trailers
are a start), rules spanning flows, and line coverage inside steps.

## 2026-11-29: wireframe v0 on kaiju-memory retrieval

1. **The architecture doc had drifted before we started.** ARCHITECTURE.md describes
   4 retrieval steps; the code runs 7. Found by the first run. Suggests a cheap
   first product move: point the checker at an existing doc and show the drift.
2. **The end-to-end rule passed while a step leaked data.** "Only return accessible
   memories" held for the bundle, but a middle step sent other users' content to an LLM.
   Per-box rules caught it. Lesson: invariants need to be stated per box, not just per
   flow, which argues for hierarchical designs.
3. **A box's rule needed context from its flow.** The augment step doesn't receive the
   user, so its rule reads the user from the root span (`ctx.root`). Designs need a way
   to say "this flow runs on behalf of user X" once, for every box under it.
4. **Strings lose provenance.** Snippets are plain text, so the rule had to find their
   source memory by prefix match. Data lineage (which record a value came from) should
   be part of what spans record. This overlaps with Geas (action provenance).
5. **Rules are code.** Writing them in Python was fast for me, but they aren't visible
   on the design. Need a rule notation the receipt can show next to each box.
6. **The harness is most of the work.** Users, entities, memories, sharing, fake LLMs.
   Most of it is derivable from the model's types plus a few hints about volumes.
7. **Mermaid can't express join semantics** (all vs. any incoming arrows). A small
   annotation (`%% join assemble: all`) would do.
8. **Inline steps needed a `with` block** (record access is a loop inside `retrieve`, not
   a function). Worked fine; worth keeping both forms.
9. **The product now imports `espalier`.** Kaiju's tests need it on the path. Fine
   for a branch; for real use it needs to be a tiny, dependency-free package or an
   optional import.
10. **The HTML receipt needs a server** to load Mermaid from the CDN; opened as a local
    file in a sandboxed preview it showed raw Mermaid text. Bundle Mermaid or serve it.
11. **Undeclared-step noise.** One undeclared step produced one flow violation per run
    (200 lines). The receipt groups them, but it should say "in every run" instead.
