# What compilers can teach our compiler

How conventional compilers turn source into machine code, how they know the
translation is right, and what carries over to a compiler whose "code generator" is an
LLM agent. Written from established compiler knowledge; specific papers are named so
they can be read in depth later.

---

## 1. How a compiler is structured

```
source → front end → IR → optimization passes → back end → machine code
          parse,      one shared    each pass       instruction
          type check  representation transforms IR  selection, registers
```

- **Front ends** (C, C++, Rust, Swift) each produce the **same IR** (LLVM IR). Every
  optimization and back end works on the IR, so adding a language doesn't mean
  rewriting the optimizer.
- **Progressive lowering (MLIR).** Instead of one IR, MLIR has *dialects* at different
  levels of abstraction (tensor operations, loops, memory, machine instructions) living
  in one framework. Code is lowered step by step from high-level dialects to low-level
  ones, and each step is small enough to check.
- **Verifier between passes.** LLVM runs an IR verifier that checks well-formedness
  (types match, every value is defined before use, control flow is valid). It doesn't
  prove meaning is preserved, but it catches structurally broken output immediately.
- **Debug info.** The compiler emits a side table (DWARF) mapping machine instructions
  back to source lines and variables. Debuggers work entirely through this map. When
  optimizations merge or remove code, the map becomes partial ("variable optimized
  out"), and debuggers say so.

## 2. What "translated correctly" means

- **Semantic preservation.** The compiled program must have the same *observable
  behavior* as the source: outputs, side effects, termination. Not the same
  instructions. C and C++ formalize this as the **as-if rule**: a compiler may do
  anything as long as observable behavior matches.
- **Refinement, not equality.** When the source leaves something open (evaluation order,
  unspecified values, undefined behavior), the compiled program may pick any allowed
  behavior. Correctness means: *every behavior of the target is a behavior the source
  allows.* The target may have fewer behaviors than the source, never different ones.
- This is the same reason nobody cares whether machine code is identical across
  compilers: correctness is defined on behavior, relative to a semantics.

## 3. How compilers check correctness (weakest to strongest)

| Approach | What it does | Example |
|---|---|---|
| Test suites | Thousands of programs with expected output | GCC torture tests, LLVM `lit`/FileCheck |
| Differential testing | Generate random valid programs, compile with several compilers, compare outputs | Csmith (PLDI 2011) found hundreds of GCC and LLVM bugs |
| Metamorphic testing | Change a program in ways that shouldn't change output, compare | Equivalence Modulo Inputs (EMI) |
| Runtime checking | Instrument the compiled program to catch violations as they happen | AddressSanitizer, UBSan |
| Translation validation | Don't trust the compiler; after *each* compilation, check that this output refines this input | Pnueli et al. 1998; Alive2 for LLVM optimizations (SMT-checked) |
| Verified compiler | Prove once, in a proof assistant, that the compiler preserves semantics for all programs | CompCert (Coq), CakeML |

Two notes:
- **CompCert** is the gold standard: when Csmith was run against it, the proven parts
  had no wrong-code bugs, unlike every other compiler tested. But it took years of
  expert proof work and covers one language with a fixed semantics.
- **Translation validation** was invented for compilers too complex to prove. You check
  the *result*, every time, instead of the *compiler*, once. The compiler can be
  unverified, even nondeterministic, as long as each output is validated.

---

## 4. What carries over to Semantic OS

| Compiler idea | Our equivalent |
|---|---|
| Several front ends, one IR | Diagram, behavior spec, chat and existing code all compile into one model |
| MLIR progressive lowering | Multi-resolution model: outcome → workflow → contract → implementation plan → code, each lowering a small checkable step |
| IR verifier between passes | Structural validator on the model after every edit (references resolve, types fit, no orphan nodes) |
| Observable behavior / as-if rule | Generated code is correct if its observable behavior matches the model, whatever the code looks like |
| Refinement over unspecified behavior | **The meaning of "delegated":** the implementation may choose any behavior the model allows; it may not do anything the model forbids |
| Translation validation | **Our checker.** The LLM agent cannot be verified, so each output is validated against the model, every time |
| Differential testing | Generate two implementations from the same model (or model vs. old version) and compare behavior |
| Metamorphic testing | Behavior-preserving model edits (renames, refactors) must not change checked behavior |
| Sanitizers | Runtime monitors for invariants, always on |
| Debug info (DWARF) | The node-ID map from code and runtime events back to model nodes; "optimized out" becomes "not observed" |
| Verified compiler (CompCert) | Out of reach for an LLM; possible only for small, fixed parts (e.g., a policy compiler for permission rules) |

### The key conclusion

Our compiler cannot be CompCert. An LLM can't be proven correct, and it isn't even
deterministic. **It has to be the translation-validation model:** an untrusted,
nondeterministic generator (Claude Code, Codex) plus a trusted, deterministic validator
that checks every output against the model. That is the same move compilers made when
they became too complex to prove.

This also gives us something the critique said was missing: **a precise meaning for
partial specification.** Borrowing refinement: a pinned part of the model fixes
behavior; a delegated part allows a set of behaviors; an implementation is correct if
every behavior it shows is allowed. The receipt then states, per node, how that
refinement was checked: proved, tested on N cases, monitored at runtime, or assumed.

### Where the analogy breaks

- **Compilers have a complete source semantics.** C has a standard; our model is partial
  and its semantics are still to be designed. Translation validation is only as good as
  the semantics it checks against.
- **Alive2 checks refinement with an SMT solver over small IR fragments.** Whole web
  applications with databases, networks and concurrency can't be checked that way.
  Most of our validation will be testing, differential runs and runtime monitors, which
  are evidence, not proof. The receipt must say which.
- **Compilers translate closed programs.** Our output talks to external services and
  live data, which the model can only describe as assumptions.

## 5. Suggested shape of our compiler

1. **Front ends** parse each entry format into the model; the structural validator runs.
2. **Semantic lowering (deterministic, no LLM):** from the model, derive the
   obligations each node must satisfy: properties, scenarios, monitors, permission
   rules. This is our "semantics."
3. **Implementation lowering (LLM agent):** the agent receives a scoped context bundle
   and writes code, plus the node-ID map (our debug info).
4. **Translation validation:** run the obligations against the code: static checks,
   tests, property tests, differential runs. Failures go back to the agent with
   counterexamples.
5. **Receipt:** per node, which obligations passed, by which method, under which
   assumptions.
6. **Runtime:** monitors (our sanitizers) keep validating in production, and events
   flow back to nodes through the node-ID map.

## 6. Testing without writing tests

**Worry:** LLVM's tens of thousands of tests were written by people over two decades.
If our verifier must ask an LLM to write tests, we have one LLM checking another.

**Idea:** don't write test cases. Instrument the generated code at each box's boundary,
inject inputs, observe outputs, and check them against what the model already says.

- **Inputs come from the model's types,** deterministically: every role, edge values,
  random records. This is property-based testing (QuickCheck, Hypothesis) with
  generators derived from the model, not from an LLM.
- **Each box must be a callable boundary.** The agent is required to expose every model
  node as a function or endpoint with typed inputs and outputs, and to register it in
  the node-ID map. The harness calls boundaries directly, with dependencies replaced
  by fakes, against a scratch database.
- **The hard part is the oracle:** injecting inputs is easy; knowing the right output is
  not. Oracles that need no hand-written expected values:

| Oracle | Example |
|---|---|
| Model contracts (pre/postconditions) | After "reassign", owner equals the new owner |
| Invariants | No salesperson ever reads an account not assigned to them |
| Implicit properties | No crash, no type violation, no undeclared side effect |
| Differential | Two implementations of the same model agree |
| Metamorphic | Renaming a field in the model doesn't change any behavior |
| Human examples | A few BDD scenarios for what can't be stated as a rule |

- **The suite grows by itself,** like LLVM's: every counterexample found becomes a
  saved regression case, and real production inputs recorded at box boundaries
  (redacted) become replay tests.
- **Where an LLM still helps:** proposing contracts and invariants, once, at model level.
  A human approves them. After that, checking is deterministic.

### Hierarchical annotations: the design written onto the code

Each box in the design becomes a wrapper around the code that implements it, and
wrappers nest the way the design nests. From a flowchart:

```mermaid
flowchart LR
  A[Receive reassign request] --> B[Check permission] --> C[Update owner] --> D[Emit stage event]
```

```python
@node("crm.reassign")                    # the whole flow
def handle_reassign(req):
    with node("crm.reassign.check"):     # box B
        ...
    with node("crm.reassign.update"):    # box C
        ...
    with node("crm.reassign.emit"):      # box D
        ...
```

One mechanism then serves every purpose, at every zoom level:
- **Test:** inject inputs at any wrapper, from the whole flow down to one box.
- **Verify:** contracts and invariants for each node run inside its wrapper.
- **Debug:** each wrapper records a span; spans nest, so a breakpoint, inspection or
  step-into works at whatever level you are looking at.
- **Check the design itself:** a run produces a tree of spans. Comparing that tree
  with the diagram (B happens before C, nothing skips B, no undeclared box calls C)
  checks that *the design was followed*, not only that each box behaved.

Hard parts: flows that cross async boundaries or services need context propagation
(as OpenTelemetry does); one piece of code may serve several boxes; and wrappers add
overhead, so production may need sampling.

**Guardrail:** the node-ID map is written by the agent, so it could expose a boundary
that passes every check while the real request path bypasses it. Runtime traces must
confirm that real requests actually pass through each registered boundary.

## Further reading

- Leroy, *Formal verification of a realistic compiler* (CompCert), CACM 2009
- Yang et al., *Finding and understanding bugs in C compilers* (Csmith), PLDI 2011
- Le et al., *Compiler validation via equivalence modulo inputs*, PLDI 2014
- Pnueli, Siegel, Singerman, *Translation validation*, TACAS 1998
- Lopes et al., *Alive2: bounded translation validation for LLVM*, PLDI 2021
- Lattner et al., *MLIR: scaling compiler infrastructure for domain specific
  computation*, CGO 2021
