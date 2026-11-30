# Research plan

Three research tracks, run in parallel. All three revolve around the semantic model,
whose shape is itself an output of Track 1. Until that settles, Tracks 2 and 3 assume a
placeholder: typed nodes with stable IDs (entity, action, role, policy, workflow,
invariant), each with a specification status.

Shared running example for every track (a small CRM slice):
- A salesperson may see only the accounts assigned to them.
- Moving an opportunity to a new stage creates a follow-up task.
- "Stalled deals" is not yet defined: left to the system to propose.

---

## Track 1: Abstraction and interaction

**Core question.** What is the best way for a person to see, change, follow and debug a
system at a level above code? Natural-language chat is now the main input, but it gives
no persistent, high-level picture of what the system is and how it flows. Ad-hoc HTML
visualizations show there is a need, but a graphical view is not necessarily the answer.

**1a. Representation and surface**
- What does someone look at and edit: prose, a text language, a structured graph, a
  visual canvas, or several surfaces over one canonical store?
- How does partial specification appear: what is pinned versus delegated?
- How do zoom levels work without losing identity (outcome → workflow → contract → code)?
- What is the relationship between chat and the persistent model: does chat produce
  reviewable model diffs?

Prior art to survey: projectional editing (JetBrains MPS), moldable development
(Glamorous Toolkit), typed holes and live programming (Hazel), live/explorable systems
(Bret Victor, Eve, Dark), notebooks (Observable, Jupyter), visual workflow tools
(Node-RED, n8n, Temporal UI), architecture-as-code views (C4/Structurizr), and today's
spec-driven agent tools (Kiro, GitHub Spec Kit).

**Emerging direction: many ways in, one model underneath.** There may be no single
right format. People enter however suits them, and every entry point compiles into the
same model:

| Entry point | Who might use it | What it can express well |
|---|---|---|
| Diagram first (Mermaid flow, sequence, state, ER) | Architects | Components, flows, states, data |
| Behavior spec (Gherkin/EARS style) | PMs, QA, engineers | Expected outcomes, examples, rules |
| Chat | Anyone | Rough intent, which becomes proposed model changes |
| Existing code | Teams with a codebase | Derived model, confirmed by a human |

Like a compiler with several front ends and one intermediate representation: front ends
produce the model; checks and runtime events attach to model nodes regardless of
where they came from; every view can be regenerated from the model, including views
in a format the author didn't use (a BDD author can see the flow diagram, and vice
versa).

**Principle: you verify what you designed, in the form you designed it.** The
annotations the agent must put in the code are derived from the user's own design
artifact, because that is what the user can see and wants checked. Each format yields
its own kind of check, and results are shown back on the same artifact:

| Design format | Annotations required in code | What gets checked |
|---|---|---|
| Flowchart | One wrapper per box, nested | Every run follows the arrows; no box skipped |
| Sequence diagram | Wrapper per participant and call | Calls happen in the drawn order |
| State diagram | Wrapper per transition | Only drawn transitions ever occur |
| ER diagram | Entities and relations at the data layer | Stored data has the drawn shape |
| BDD / TDD scenarios | Wrapper at each scenario's boundary | Given/When/Then: inject the Given, trigger the When, observe the Then |

Whatever the user hasn't designed gets no annotation, and shows as "not verified"
rather than silently passing.

Open problems this creates:
- Each entry point covers only part of the model (a sequence diagram can't express a
  permission rule), so the model must track which parts are still unspecified.
- Two people editing through different surfaces must merge at the model level.
- A view regenerated from the model may not match what the author wrote, so the
  author's original wording needs to survive as an annotation.

**1b. Behavior-level testing and debugging**

Hypothesis: the unit of execution, testing and debugging becomes a *behavior*, not a
code path. Debugging means watching behaviors execute; testing means checking behaviors
against expectations, some exact and some judged.
- What is a "behavior", formally? A stimulus, the expected outcome, and the invariants
  that must hold along the way?
- How do exact checks (assertions, properties, model checks) coexist with judged checks
  (evals, LLM-as-judge) in one framework, with their evidence levels kept separate?
- What does a breakpoint or step mean at behavior level?

**Emerging direction: familiar developer tools, remapped onto the design.** Underneath,
checking is still tests, behavior evals and runtime traces. On the surface, a developer
gets the tools they already know, pointed at boxes and arrows instead of lines of code:

| Familiar tool | Semantic equivalent | Underneath |
|---|---|---|
| Breakpoint on a line | Breakpoint on a box or arrow: capture each time that behavior runs | Runtime events tagged with node IDs |
| Inspect variables | See the box's inputs, outputs, state change and policy decisions | Recorded event payloads (redacted) |
| Step over / step into | Step through a flow box by box; step into a box to open its sub-flow, down to code | Causal parent/child event links |
| Stack trace | The path through boxes that led here | Event causality chain |
| Conditional breakpoint | "Stop when a salesperson reads an account not assigned to them": an invariant | A monitor that is always on |
| Run test | Run a box's behaviors; the box turns green, red or grey | BDD scenarios, property tests, evals |
| Coverage gutter | Box shading: verified, tested, assumed, never observed | Receipt data per node |
| Red squiggle | Drift: the box says one thing, the code does another | Conformance check result |
| REPL | Feed a box an input in a sandbox and see what it does | Isolated execution or replay |
| Git blame | Why this box exists, who approved it, what changed | Model change history |

In production, a breakpoint records rather than pauses (pausing would stall real
traffic or repeat side effects). Pausing and stepping happen in a sandbox or on replay.

Prior art to survey: BDD (Gherkin/Cucumber), property-based and model-based testing,
P and PObserve, TLA+, trace-based testing, eval-driven development for LLM systems,
record/replay and omniscient debugging, Temporal replay.

**Output.** Candidate interaction models compared on the running example, a
recommendation, and a first sketch of a formal behavior/test definition.

---

## Track 2: Compiler

**Core question.** How does the semantic model become running software, with an LLM in
the loop, while producing deterministic evidence that the result matches the model?

Questions:
- Target: one fixed stack (easier to verify and instrument) or arbitrary targets?
- Granularity: full regeneration or incremental, per affected node?
- Decision memory: how are choices the LLM made on delegated parts recorded and pinned,
  so recompiling does not silently change them?
- Two lowerings: implementation lowering (candidate code) versus semantic lowering
  (obligations to check). Is semantic lowering deterministic and LLM-free?
- Escape hatches: how does handwritten code coexist with generated code?
- Live systems: how does recompilation interact with existing data and in-flight
  workflows?

Prior art to survey: Djinnlang, Dafny/Verus-based synthesis, PDD Kit, Spec Growth
Engine, model-driven code generation (MDA, Power Apps model-driven apps), incremental
compilation (Salsa, "Build systems à la carte"), hermetic and reproducible builds.

**Output.** A compiler pipeline sketch, traced end to end on the running example.

---

## Track 3: Capability-confined generative UX

**Core question.** Given the semantic model and compiled backend, how can the system
generate UI on demand, tailored to a person and task, while staying strictly confined
to the system's capabilities and the viewer's permissions and roles?

Questions:
- What is the contract between the backend and the UI generator: a typed capability
  surface the generator can bind to, and nothing else?
- Where is enforcement: always server-side, with the UI's restrictions treated only as
  a usability aid?
- How are permissions expressed in the model, and how do they reach the generator?
- Which generated UI changes need approval? How are accessibility and consistency kept?
- How does a request such as "show me stalled deals" become a proposed rule rather
  than a silent widening of access?

Prior art to survey: generative UI (Vercel AI SDK, A2UI, MCP Apps), server-driven UI,
schema-driven forms, Power Apps model-driven forms, capability-based security (object
capabilities, Macaroons, Biscuit), authorization engines (Zanzibar/SpiceDB, OpenFGA,
Cedar, OPA), row-level security and derived APIs (PostgREST, Hasura).

**Output.** A capability and permission model, the generator contract, and the
running example's "stalled deals" screen traced through it.

---

## Direction: works with existing coding agents

Semantic OS is not a new coding agent and does not replace Claude Code or Codex. It is
the layer around them:

1. The user works in the Semantic OS interface (views, model edits, behaviors).
2. A coding agent (Claude Code, Codex, or the user's own LLM) connects to Semantic OS,
   reads the model change, and builds it.
3. The Semantic OS checker compiles and checks the result against the model.
4. If the result doesn't match, the failures go back to the agent, which fixes them.
5. When it passes, the user gets a receipt of how it was built and what was checked.

Likely shape: a local core service (model store, checker, receipts, event store) that
agents connect to over MCP, plus a web UI that can also run embedded in an editor. Open
questions: whether the UI should be a standalone web app, an editor extension, or both;
how agents are driven (agent pulls tasks, or Semantic OS pushes them); and how
bring-your-own-LLM works when Semantic OS itself needs model calls (for example, judged
behavior checks).

## Building it with itself

Research and building run together. Semantic OS is described in its own format from the
start, and we use each version of the system to build the next one. How easy or painful
that is becomes the main evidence about the user experience.

**Wireframe first.** Start with a crude end-to-end skeleton that has every part present
but none of them good: a model format, a loader, one view, a simulated compile step,
events tied to node IDs, and one behavior check. Then use that wireframe to build
everything else, both extensions to Semantic OS itself and other systems such as the
CRM. Each problem we hit becomes a change to the wireframe, and the change is itself
made through the wireframe.

**Bootstrapping in stages.** The system can't build itself before it exists, so the
missing parts are simulated first and replaced one at a time:

| Stage | Model | Compiler | Runtime and debugging |
|---|---|---|---|
| 0 | Hand-written in a candidate format | Simulated: Claude reads the model and writes the code | Ordinary logs |
| 1 | Parsed and validated by tooling | Simulated, but driven from the parsed model | Views rendered from the model |
| 2 | Edited through the system's own surface | Real for some node kinds | Semantic events tied to node IDs |
| 3 | The system's own model is its source of truth | Real | Behavior-level debugging of itself |

A simulated part is useful in its own right: when Claude plays the compiler, we learn
what the compiler must be told and what it has to guess.

**Friction log.** Every time working through the model is harder than editing code
directly, record it in `docs/dogfood-log.md`: what we tried, what got in the way, and
what we did instead. This log is the raw material for the UX decisions.

**Two examples, not one.** Semantic OS is a developer tool. It has little durable
business data, few roles, and no end users with restricted access, so it tests Tracks 1
and 2 well but Track 3 poorly. The CRM slice stays as the second example, to cover
permissions, durable state and generated UI.

## After each round

Compare what the research tracks found with what dogfooding showed, settle the
conflicts, and update the model format. The format is expected to change many times
before it settles.
