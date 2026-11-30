# Critique round 1 (2026-11-28)

Five critic agents reviewed the vision and design, each researching the web from one
angle: market and competition, "natural language is enough", model-driven engineering
history, enterprise buyer and liability, and a target-user practitioner.

Caveat: all five are the same underlying model with different briefs, so their
agreement is weaker evidence than five independent people. Several figures come from
vendor blogs, preprints or aggregator sites; see the sources per section.

---

## Verdict

**The idea has legs, but not in its current shape.** The broad thesis, "spec as source
of truth with an agent loop", is now a crowded and well-funded category. One part is
still open, and all five critics landed on it independently:

> An **independent, deterministic checker** of **system-level behavior** (invariants,
> especially authorization and data access, plus workflow monitors), applied both
> before merge and against **production traces**, producing an **honest receipt**
> (proved / tested / assumed) that an accountable human can read.

The parts the critics would cut or demote: the model as the *authoritative source*
over code, per-persona views as a headline feature, and generated UX. Those are either
commodity already or carry the historical failure modes of model-driven engineering.

---

## Where the five agree

1. **The checker and receipt are the product.** Every critic, including the one arguing
   that natural language is enough, concluded that an independent check gets *more*
   valuable as models improve: models don't solve the oracle problem (a CRM has no GCC
   to compare against), and agents grading their own work is unreliable.
2. **"Model as source of truth" repeats MDE history.** CASE tools, 4GLs and UML/MDA
   failed on drift, round-tripping, debugging at the model level, lock-in and
   organizational fit. LLMs remove the cost of writing generators but not those
   problems. Tessl, the best-funded spec-as-source company, appears to have moved away
   from that pitch.
3. **Ceremony kills adoption.** One Spec Kit trial produced 2,577 lines of markdown for
   689 lines of code and was about 10x slower than plain prompting. Most tickets are
   small fixes, where authoring a model first doubles review work.
4. **Authorization and data access are the sharpest wedge.** AI-written code fails
   security tests at high rates, access control is the leading failure pattern, and
   "a salesperson sees only their accounts" is exactly the kind of invariant the model
   was designed to hold. Two critics noted the overlap with the Geas project.
5. **Runtime conformance is a real gap.** Checking behavioral monitors against
   production logs (PObserve-style) for AI-built apps is something no competitor found
   is doing as a product.

## Where they disagree

- **Liability.** The "natural language" critic cites the new EU Product Liability
  Directive and the Cyber Resilience Act as real pressure. The enterprise critic argues
  both apply to products *placed on the market*, so an internal CRM is likely out of
  scope; the real exposure for internal tools is GDPR, SOX change controls, DORA/NIS2
  and SOC 2. Net: liability is a real motivator for software that is sold, and a
  compliance-evidence motivator for internal software. The vision overstates it.
- **Who buys.** Practitioner: architects would install a small plugin. Enterprise and
  market critics: the money is with the CISO or compliance owner, not architects. These
  can both hold: bottom-up adoption by engineers, paid for by security budgets.

---

## The competitive landscape (summary)

| Player | What overlaps | What's missing |
|---|---|---|
| AWS Kiro (GA May 2026) | Specs → property tests → code traceability | Per-feature specs, own IDE, no receipts |
| Augment Intent (beta Feb 2026) | Nearly our loop: living spec, external agents, verifier | Verifier is an LLM, per-task spec |
| Tessl ($125M, 2024) | Purest spec-as-source pitch | Reportedly repositioned away from it |
| GitHub Spec Kit / OpenSpec | Spec-first workflow, free, agent-agnostic | No checker |
| Retool (June 2026) | Same audience, build-vs-buy, Claude Code/Codex over MCP, governance | Governs access, not behavior |
| Power Apps Plan Designer, Agentforce Vibes | Model-first apps, UI confined to permissions | Platform lock-in, no behavior checks |
| CodeRabbit ($143M), Qodo ($70M) | Explaining and checking agent changes | Diff-centric, LLM-judged, no model |
| Axiom, Theorem, Sequent | The "proved" tier | Function level, not system level |

**Biggest threat:** Retool or Kiro adding a deterministic conformance layer, or Anthropic
and OpenAI building verification loops into their agents.

---

## What the critics found weak in the vision

- **The resolution analogy breaks in one place.** Python fully specifies behavior and
  compilers preserve meaning for every program. A partial model plus an LLM is a spec
  plus a synthesizer, and the checker only covers obligations someone wrote down. The
  analogy holds only to the extent the checker is strong.
- **"Build your own CRM" is a weak flagship.** Evidence of replacing CRMs is mostly SMBs
  and vendor marketing. A CRM is mostly integrations, data and reporting, which a
  behavior checker barely covers. Keep the CRM as dogfood and demo, not go-to-market.
- **Per-persona views will be absorbed.** Agents and platforms already generate
  diagrams and summaries on demand.
- **Hardest unsolved technical problem:** the meaning of a partial spec. A receipt
  certifies only the pinned part, and there is no defined relation yet for when two
  implementations count as "the same behavior".

---

## Recommended narrower framings

1. **Behavior gate (smallest, installable tomorrow).** A Claude Code plugin:
   - 5–20 named invariants in a `behaviors` file. Each compiles to a property test, a
     monitor over logged events, or an architecture rule.
   - A Stop hook runs only the affected checks and returns shrunk counterexamples to
     the agent.
   - A receipt (proved / tested / assumed) written into the PR.
   - A skill that *proposes* invariants from the diff for a human to accept.
   - The agent is blocked from editing the invariants file.
2. **"Terraform plan" for application semantics.** A fixed stack with a small model of
   entities, policies and workflows; a deterministic semantic diff before every change
   ("this PR widened who can read Account"); a runtime that emits model-ID events by
   construction rather than through generated instrumentation.
3. **Spec-anchored, not spec-as-source.** Code stays primary; the model is a checked
   index kept in sync by a gate. Or reverse it: derive the model from code, tests and
   traces, and show only what changed per PR.
4. **Runtime conformance as the product.** Monitors checked against production traces,
   tied back to behavior IDs: evidence after deploy, not just before merge.
5. **Compliance evidence for AI-written changes.** The receipt mapped to named controls
   (SOC 2 CC8.1, ISO 27001 A.8.32), exported to GRC tools, sold to the CISO.
   Crowded at the diff level (CodeRabbit, Qodo); the edge would be rigor and spec
   traceability.
6. **A regulated vertical** where conformance documentation already costs money today
   (medical device software, pharma validation, bank model risk).

Ideas worth keeping in view: disagreement-targeted questions (TiCoder-style) as the main
way users state intent, and an "intent ledger" that turns chat decisions into approved,
reviewable rule changes.

---

## What this means for the original vision

The core worry in the vision survives the critique: humans must stay able to understand
and verify what AI builds, and "only the AI understands it" is not acceptable. What the
critique challenges is the *mechanism*: an authored, authoritative model that everything
flows from. The evidence points toward the reverse order: start from checked behaviors
and evidence, and let a model grow out of the invariants that prove to matter.
