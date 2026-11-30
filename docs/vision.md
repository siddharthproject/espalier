# Vision

## The problem

Building software has become cheap. Companies now weigh building their own CRM or internal
tool against buying one. But building is the cheap part. Maintaining it is not:
security patches, updates, bug fixes, migrations, and knowing what the system actually
does years later.

Today the jump is from hand-written code (Java, Python) straight to vibe coding. That
doesn't scale:

- **The design isn't enforced.** You agree on a design with a coding agent, but nothing
  keeps the implementation faithful to it as it keeps generating.
- **Understanding is improvised.** To see what was built, you ask the agent for diagrams
  or summaries after the fact. Everyone does this differently, and the artifacts are
  disposable and unverified.
- **Only the AI understands the system.** If that continues, systems become intractable
  for the people who own them.
- **Liability needs a human who understands.** An AI cannot be held liable. A company
  must be able to understand, verify and answer for what it runs.

## The thesis: another step up in resolution

Programming has moved up in resolution before: machine code, then assembly, then
languages like C, then high-level languages like Python. A Python programmer doesn't
read the machine code, and doesn't care whether the same program always produces
identical machine code. They care that the behavior is the same. They still understand
and control what they build, at a higher level.

AI-assisted building is the next step up, but it skipped the part that made earlier
steps work: **a trustworthy layer that defines behavior and compiles against it**. Compilers are
trusted because language semantics are precise and compilers are well tested. LLM output
has neither guarantee. So Espalier **is a compiler: a behavior compiler**. The design is the source, and compiling
deterministically verifies that the code implements the behavior it states. The implementation may differ every time it's generated. The
behavior, compiled against the model, must not.

Espalier is the intermediate layer between hand-written code and vibe coding:
- You build from a high-level design that is **formal enough to compile against**.
- The design stays **authoritative**: every change is compiled against it.
- What was built is always **explainable at the level you work at**, not only in files.

## Who it's for

Technically savvy people who no longer work at the level of files: architects,
technical founders, staff engineers, technical product managers. They design at a high
level and want control without reading every line. It is not, at least at first, for
everyone.

## Views are artifacts, generated per person

Different people understand a system through different views. An architect wants
component and flow diagrams; a product manager wants features, behaviors and status; a
security reviewer wants permissions and data flows. Today each person asks an agent to
improvise these. In Espalier they are **projections of one model**: always current,
consistent with each other, and backed by evidence.

The same applies to the product's own UI: **UX is an artifact, not hand-written code**.
Screens are generated from the model and confined to its capabilities and permissions.

## Maintenance becomes controlled, not just automatic

Once a system is formalized, much maintenance can be automated: security updates,
dependency patches, bug fixes. The point is to keep each one understandable and
approved:
- Each fix is described at the model level: which behavior was wrong, what changed,
  and that it compiles again.
- The receipt (the compiler's output) records what was verified, what was assumed, and who approved it.
- The person responsible can follow the change without reading the code.

## The enterprise case

A company should be able to build its own CRM quickly and end up with:
- verifiable evidence that it was built to spec;
- a clear record of what is governed, by whom, and under which rules;
- visibility into what needs updating, and why;
- a history of every change, readable by the people accountable for it.

That is what makes "build" a responsible choice over "buy".
