"""Stable codes for what the compiler reports, and a longer explanation for each (``esp explain E0006``).

Borrowed from rustc's ``E0xxx`` codes and ``rustc --explain``: the one-line message says what broke here;
the code names the kind of problem, stays the same across versions, and leads to a page that says why it
matters and how people usually fix it. Messages are matched by their stable wording, so adding a code never
changes what the compiler checks.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Code:
    code: str
    pattern: str  # matched against the message
    title: str
    why: str
    fix: str
    example: str = ""


CODES: list[Code] = [
    Code("E0001", r"no code is annotated|is in the design but no code", "A box with no code",
         "The design has a box, but no function or block carries its @node marker, so nothing can be verified for it.",
         "Put @node(\"<flow>.<box>\") on the function that does that step, or run `esp scaffold` for a stub.",
         '@node("refund.reject_cancelled")\ndef reject_cancelled(self, request): ...'),
    Code("E0002", r"runs in the code as a step, but it is not in the design", "Code that the design doesn't have",
         "Code is marked as a step the design doesn't contain. Either the design is missing a box or the code invents one.",
         "Add the box to the design, or remove the marker (and the behavior) from the code."),
    Code("E0003", r"annotated in more than one place", "One box, two places in the code",
         "Two functions claim the same box, so the compiler can't say which one the design describes.",
         "Keep the marker on one function; mark the other as an inner step or remove it."),
    Code("E0004", r"took the .* arrow after|is not one of its arrows|started before .* finished", "The run left the design's path",
         "A recorded run went from one box to another along an arrow the design doesn't draw, or chose a label it doesn't have.",
         "Fix the routing in the code, or draw the arrow in the design if the path is intended."),
    Code("E0005", r"can never be taken: no code in this decision chooses|but no arrow out of it is labeled",
         "A decision and its arrows don't match",
         "Read from the code alone: a decision's choose(...) labels don't cover its arrows, or name one that doesn't exist.",
         "Handle every labeled arrow in the decision's code, and label arrows exactly as the code chooses them.",
         'choose("yes" if amount <= 50000 else "no")   # arrows: |yes| and |no|'),
    Code("E0022", r"rule “check: |could not be evaluated on this run|is false on this run", "A check in the design is false",
         "A `%% check` expression from the design was false (or couldn't be evaluated) on a recorded run.",
         "Fix the code so the check holds, or correct the check in the design."),
    Code("E0006", r"rule “.*” broke in", "A rule broke",
         "A rule in the design did not hold on some recorded runs. The message shows the first counterexamples.",
         "Fix the code so the rule holds, or, if the rule is wrong, change the design (the user's call)."),
    Code("E0007", r"changes .* but no rule says what must hold after it|only its %% writes line checks it",
         "A box changes state and nothing checks what it writes",
         "Effects nobody checks are where planted bugs survive: the box could write the wrong thing and still compile.",
         "Add a rule saying what the box must write and when, or mark it `%% unchecked: <box>` on purpose."),
    Code("E0008", r"which the design does not say it writes", "A box wrote outside its declared writes",
         "The box changed part of the watched state its `%% writes` line doesn't list.",
         "Stop the stray write, or add the path to the box's `%% writes` line if the design should allow it.",
         "%% writes refund_ok: ledger, processed, orders.*.refunded_cents"),
    Code("E0009", r"outside every box", "State changed between boxes",
         "Something changed the watched state after one box finished and before the next started: behavior the design doesn't show.",
         "Move that code into a box (or add a box for it to the design)."),
    Code("E0010", r"the harness watches no state", "Nothing is watched",
         "`%% writes` lines need the harness to say what state to watch, or the compiler can't see what boxes change.",
         "Call `watch(lambda: world)` at the start of the harness's run()."),
    Code("E0011", r"never ran in .* flow runs|was never taken: no generated case", "Part of the design never ran",
         "No generated case reached this box or arrow, so nothing about it was verified.",
         "Extend the harness with a case that takes that path."),
    Code("E0012", r"different result when replayed", "Not deterministic",
         "Two recordings with the same seed (one in a fresh process) disagreed.",
         "Take randomness, time and ids from the harness's seed, or mark the box `%% nondeterministic:` on purpose."),
    Code("E0013", r"mutation gate|a planted bug got through", "A planted bug got through",
         "The compiler changed the code slightly and the compile still passed, so the checks can't tell that change apart.",
         "Follow the hint: add the missing case, or a rule on what the box must write. `esp mutate --accept` records "
         "known, harmless survivors with a reason."),
    Code("E0014", r"could not be loaded", "A check file doesn't load",
         "The harness or the rule definitions raised an error on import.", "Fix the error the message names (often an import path)."),
    Code("E0015", r"compares by identity", "Identity check on a copied value",
         "Recorded inputs, outputs and before/after state are copies, so `is` on them never holds as meant.", "Use `==`."),
    Code("E0016", r"no run changed", "Declared writes wider than the box",
         "A `%% writes` path was never changed by any run: either the line is too wide or no case reaches that write.",
         "Narrow the line, or add a case that reaches the write."),
    Code("E0017", r"never failed, even when its runs were given", "A rule that may not be able to fail",
         "Feeding the rule deliberately wrong values never made it fail.", "Make the rule check what the box produces."),
    Code("E0019", r"watch\(\.\.\.\) doesn't cover", "A box changed state nobody watches",
         "The box changed something it can reach (an attribute of self, or an argument) that isn't inside the state "
         "the harness watches, so no rule and no %% writes line could ever see the change.",
         "Add it to what the harness watches (watch(lambda: {\"world\": world, \"audit\": service.audit})), or move "
         "that state out of the box.", "self.audit.append(request.request_id)   # self.audit is not watched"),
    Code("E0020", r"but the design doesn't say this box does", "An effect the design doesn't name",
         "Once a design has `%% does` lines, each box may only have the effects it lists (network, database, files, "
         "processes, output, clock, randomness, llm). The scan found one more.",
         "Add the effect to the box's `%% does` line, or move it out of the box.", "%% does call_gateway: network"),
    Code("E0021", r"no run puts `.*` at .*the edge of", "An edge in a check that no run reached",
         "A `%% check` compares a value with a whole number; the compiler requires runs on both sides of that edge, "
         "because that is where off-by-one bugs live. These cases come from the design, not from anyone's memory.",
         "Add the two cases the message names to the harness.", "%% check positive: output == ('yes' if request.amount_cents > 0 else 'no')\n"
         "# needs runs with amount_cents 0 and 1"),
    Code("E0018", r"no harness, so nothing ran|never called the flow's entry point", "Nothing ran",
         "Without recorded runs only the static part of the compiler can say anything.",
         "Write checks/harness.py with run(cases, seed) calling the flow's entry point."),
]


def code_for(message: str) -> Code | None:
    for c in CODES:
        if re.search(c.pattern, message):
            return c
    return None


def tag(message: str) -> str:
    """``[E0006] message``: the code first, once."""
    if re.match(r"^\[E\d{4}\]", message):
        return message
    c = code_for(message)
    return f"[{c.code}] {message}" if c else message


def explain(code: str) -> str:
    c = next((x for x in CODES if x.code.lower() == code.strip().lower()), None)
    if c is None:
        known = ", ".join(x.code for x in CODES)
        return f"No code {code}. Known codes: {known}."
    out = [f"{c.code}: {c.title}", "", c.why, "", f"Fix: {c.fix}"]
    if c.example:
        out += ["", "Example:", *("    " + line for line in c.example.splitlines())]
    return "\n".join(out)
