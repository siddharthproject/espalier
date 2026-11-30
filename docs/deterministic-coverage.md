# Deterministic coverage: is everything the code does in the design?

Built 2026-11-29. Answers two questions:
- Is every box in the design built? (design → code)
- Does the code do anything the design doesn't show? (code → design)

## The checks

| Check | How | When it fails |
|---|---|---|
| **Annotation coverage** | Static scan for `node("…")` | A box has no code, a box has two, or code is annotated with a step not in the design |
| **Boundaries** (new) | Static walk of every call reachable from the flow's entry point, resolved by name | I/O (database, network, LLM, files) runs in the code *between* boxes; or clock/random/UUID/LLM calls run outside a box marked `%% nondeterministic` |
| **Unresolved calls** (new) | Same walk | Not a failure. Lists calls the walker cannot follow (a function passed in as a variable), so the gap is visible on the receipt |
| **Rules in the design** (new) | `%% rule step: text` lines vs. `@rule(...)` checks | A rule written on the design has no check implementing it |
| **Flow conformance** | Recorded runs vs. arrows | A step ran out of order, without its predecessor, or outside the flow |
| **Arrow coverage** (new) | Arrows taken in recorded runs | Not a failure. Lists designed paths no generated case reached |
| **Replay** (new) | Run the same seed twice, compare every step's output | A step not marked nondeterministic gave a different output. Says whether it was only the order or the content. Stops comparing once a declared-nondeterministic step diverges, and reports how much it could compare |

The design file says what counts as I/O and nondeterminism, and which steps may vary:

```
%% io: store.*
%% nondeterministic: analyze, post_rank
%% unordered: entity_traversal
```

There are defaults for common LLM SDKs, HTTP clients, files, subprocess, SQL, `random`, `time.time`,
`datetime.now` and `uuid4`.

## What it found on kaiju-memory

1. **With the augment and post-rank annotations removed**, the static check flags both
   without running anything. It names the store reads in `augmenter.py:24–31` and the LLM call
   at `post_ranker.py:127` as "I/O outside any step", with the call path from `retrieve`.
2. **Scoring reads the wall clock.** `scorer.py:13` uses `datetime.now()`, so the same query
   scores differently over time. Found statically. Declared in the design for now.
3. **Results depended on random IDs.** Found by replay.
   - The in-memory store returned an entity's memories by iterating a `set` of `uuid4` values
     (`graph/backend.py:117`).
   - The augmenter keeps the first `_MAX_RELATED` of them, so *which* related context reached
     the post-rank LLM was effectively random.
   - Fixed by deduplicating in insertion order: `examples/kaiju/patches/03-fix-entity-memory-order.patch`.
4. **Replay is mostly blind on kaiju today.**
   - Scoring is nondeterministic: it reads the wall clock and breaks ties with UUID bytes (`scorer.py:48`).
   - So replay can only compare run 1 of 300 before a declared-nondeterministic step diverges.
   - The receipt says exactly this, and names the step to make deterministic (inject a clock and
     a tie-breaker), rather than reporting a hollow pass.

## Limits

- Name-based call resolution over-approximates, so it can report a call that can't really
  happen. It never misses a call it can see. It does miss calls it can't see, which are
  listed as unresolved.
- Declared I/O calls are leaves: the walker doesn't look inside them.
- Static analysis covers Python only.
- Replay compares step outputs, not hidden state. A step that changes a database differently
  but returns the same value passes.
