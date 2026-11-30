# Prior art: what we can use

Notes from reading the systems cited in the proposal. Each section ends with what to
take and what to avoid. Djinnlang is not covered yet: fetching the paper was blocked.

Sources read: Spec Growth Engine (arXiv 2606.27045), Intent Formalization (arXiv
2603.17150), PDD Kit (Microsoft Research blog), Kiro (blog plus spec docs), P language
and PObserve (docs), JetBrains MPS (basic notions), Power Apps model-driven apps.

---

## The patterns that matter most

1. **Scoped context for the coding agent (Spec Growth Engine).** The agent gets a
   deterministic bundle, not the whole repo: root invariants, the chain of parent
   contracts, the node's own full spec, the contracts (never internals) of its
   dependencies, and its own code. If the bundle isn't enough, the fix is to repair the
   model, not to widen the context. This is close to what our core service should hand
   Claude Code or Codex over MCP.
2. **A gate, not a request (Spec Growth Engine, PDD Kit).** Both systems learned that
   asking the agent to keep the spec in sync doesn't work. Conformance is enforced by a
   deterministic check that blocks the change. PDD Kit: an LLM reviewer may advise, but
   "only a deterministic Verus run decides whether it passed."
3. **Three-way failure routing (PDD Kit, Kiro).** When a check fails, the cause is the
   code, the test, or the spec. Code failures go back to the agent automatically; spec
   failures go to the human as a decision. This fits our loop exactly.
4. **Honest trust labels (PDD Kit).** Results grouped as *Proved*, *Trusted and tested*,
   and *Assumed*, with one card per assumption saying what breaks if it's wrong, and
   status labels *planned → passed at commit X*. This is most of our receipt.
5. **Check the spec itself, before code exists (Intent Formalization, PDD Kit).** A spec
   can pass while constraining nothing. Mutation checks (plant a bug per clause; the
   checker must reject each) catch vacuous rules. Soundness and completeness of a spec
   can be measured with tests alone.
6. **Ask only where implementations disagree (Intent Formalization, TiCoder).** Generate
   candidate implementations, find inputs where they differ, and ask the user
   Yes / No / Undefined. "Undefined" maps directly onto our *delegated* status. The
   reported user study improved correct evaluation from 40% to 84%.
7. **Monitors as the formal unit of behavior (P, PObserve).** A behavior property is an
   observer state machine over events: safety via assertions, liveness via "hot" states
   that must eventually be left. PObserve checks these monitors against production
   logs, partitioned by key. Pair every safety property with a liveness one, because a
   system that does nothing passes all safety checks.

---

## Spec Growth Engine

- One SPEC.md per node, with a `kind`. Nodes sit at C4 levels (system, container,
  component, code).
- Each node has a **contract** (outward: interfaces, invariants, errors, acceptance
  criteria) and a **design** (inward). Neighbours may read only the contract.
- Two edge types: an ownership tree (a parent's contract is the sum of its children's)
  and a dependency DAG, one hop only.
- Cross-cutting rules live in one ARCHITECTURE.md, prepended to every bundle.
- Capabilities have stable IDs (`cap:<name>`) and exactly one provider.
- Growth: invariants first (persistence, security, integrations, errors), then features
  as hardest-first vertical slices. Fakes are allowed only as *frontier stubs* that name
  their successor slice and keep status `specd`.
- Drift gate: compares an intent graph (from specs) with an evidence graph (static
  analysis and tests). Hard errors block merges (orphan code, undeclared dependency,
  bypassed contract); warnings don't. Approval tiers: HARD (human), SOFT (async),
  AUTO (policy), chosen by blast radius and reversibility.

**Take:** contract/design split, the deterministic context bundle, stable capability
IDs, frontier stubs, hard/warn drift checks, approval tiers.
**Avoid:** stopping at structural evidence. Its drift gate checks imports and test
presence, not behavior. Ours must also check behavior.

## Intent Formalization

- Core problem: AI code is plausible by construction, not correct by construction.
  There is no oracle for whether a spec is right except the user.
- Specs form a spectrum, used together: tests → runtime contracts → logical contracts
  (Dafny, Verus) → DSLs.
- Open problems it names that hit us directly: state, side effects, concurrency,
  composition, change intent, and human-AI interaction for specs, which it calls a
  largely unexplored design space.

**Take:** spec quality checks before implementation, disagreement-targeted questions,
approved answers kept as regression tests.
**Avoid:** treating "passes tests" as "matches intent"; assuming results on single
functions carry over to whole systems.

## PDD Kit

- Plain-language *intent artifacts*, then Verus specs for the formalizable parts and
  Given/When/Then tests for the rest. An *intent map* links each requirement to its
  spec and tests. *Decision cards* force both readings of ambiguous wording.
- Real scope is narrow: in a ~5,000-line Rust app, only login logic was verified.
  Rust-only today, and proofs take real effort.

**Take:** decision cards, intent map, trust cards, status labels, spec mutation checks.
**Avoid:** depending on full formal proof. Most of our model will be checked by tests,
monitors and evals, and the receipt must say so.

## Kiro

- EARS requirements ("THE System SHALL …") rewritten as "For any …" properties, shown
  beside the original. Property-based tests (Hypothesis) with counterexample shrinking.
  Requirement → property → task → code traceability on hover.

**Take:** the "For any…" rewrite shown next to the requirement; shrunk counterexamples
as the feedback payload to the agent; passage-level comments on specs.
**Avoid:** the same agent both fixing code and judging failures (no independent
checker); optional checks that let requirements go unchecked; no receipt.

## P and PObserve

- Concurrent state machines with asynchronous events; spec monitors observe events.
- The checker explores interleavings and reports coverage as "correct up to step N".
  A clean run is not a proof.
- PObserve: a user-written parser turns log lines into events (key, timestamp, event);
  events are ordered by timestamp and routed to monitors by key.

**Take:** monitors as the definition of a checkable behavior; checking real runtime
events against them; bounded-coverage language in receipts.
**Avoid:** relying on timestamps for ordering (clock skew). Our events should carry
causal parent IDs. PObserve checks properties, not that a trace is a legal run of the
model; that refinement check would be ours to build.

## JetBrains MPS

- The AST is the source of truth; there is no parser. Concept definitions are
  themselves nodes, so the schema is versioned with the data.
- One AST can have several projections, switchable at any time. Generators run in
  phases (model to model, then model to text).

**Take:** schema stored in the model; several projections over one store; generation
in explicit phases, with permission filtering as its own phase.
**Avoid:** pure projectional editing as the only way in. Every keystroke becomes a model
operation, which complicates undo, versioning and concurrency.

## Power Apps model-driven apps

- The app is driven by the data model (tables, columns, relationships). Business rules
  are defined at the table level, so they apply to every form and view.
- Logic is split across the table designer, Power Automate and the app designer.

**Take:** invariants live in the model, never in a particular screen; a generated
default view for every entity from day one.
**Avoid:** spreading one kind of rule across several tools. Each rule needs a single
home. (The page did not cover security roles; still to read.)

---

## What this changes in our plan

- **Track 1 (interaction):** decision cards and Yes / No / Undefined questions are a
  concrete answer to "how does the user specify only what matters." Monitors give us a
  first formal definition of a behavior.
- **Track 2 (compiler):** the compiler is mostly not a code generator, since Claude Code
  or Codex writes the code. Our "compiler" is the context assembler, the deterministic
  gate, the failure router and the receipt writer.
- **Track 3 (generated UX):** generated screens never carry rules; rules live on model
  entities and are enforced server-side. Permission filtering is an explicit generation
  phase. Roles are not yet researched.
- **Differentiation:** none of these systems combines an independent checker, behavior
  checks beyond tests (monitors plus evals), a per-run receipt, and runtime debugging
  tied to model IDs. That combination is still our distinct claim.

## Still to read

- Djinnlang (arXiv 2609.23954): blocked this time.
- Power Apps security roles; MPS identity and reference handling.
- Spec Growth Engine implementation (arXiv 2610.11725) and its repo.
- P's error-trace debugging page.
