"""Moving a test into the compiler. Built from design/promote.mmd.

The compiler stays light: only tests that are self-contained may move in. One flow, the fake
test world (no real services), deterministic, passing, and fast. Anything else stays on demand.
Once moved, a test lives in design/<flow>.feature and is redesigned along with the design.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from espalier import choose, node
from espalier.scenarios import parse_feature, scenario_text

BUDGET_MS = 2000
REAL_TAGS = ("real", "integration", "staging", "e2e")


@dataclass
class Assessment:
    scenario_id: str
    reasons: list[str] = field(default_factory=list)
    flow: str = ""


@dataclass
class Promotion:
    scenario_id: str
    moved: bool
    destination: str = ""
    message: str = ""


@node("promote")
def promote(root: str, result: dict, designs: str = "design") -> Promotion:
    """``result`` is how the test last ran (run twice, from the scenario runner)."""
    found = assess(result)
    if fits(found):
        return move(root, result["id"], found.flow, designs)
    return refuse(found)


@node("promote.assess")
def assess(result: dict) -> Assessment:
    found = Assessment(scenario_id=result["id"])
    real = [t for t in result.get("tags", []) if t in REAL_TAGS]
    if real:
        found.reasons.append(f"it needs real services (@{real[0]}); the compiler runs only against the fake test world")
    flows = result.get("flows") or []
    if len(flows) > 1:
        found.reasons.append(f"it runs through {len(flows)} flows ({', '.join(flows)}); a compiler test covers one")
    elif not flows:
        found.reasons.append("it never ran through a flow in the design")
    if result.get("status") != "passed":
        found.reasons.append(f"it has not passed (last run: {result.get('status')})")
    if not result.get("deterministic", False):
        found.reasons.append("it gave different results when run twice")
    slowest = float(result.get("slowest_ms", result.get("ms", 0)) or 0)
    if slowest > BUDGET_MS:
        found.reasons.append(f"it took {slowest:.0f} ms; the compiler's budget is {BUDGET_MS} ms")
    found.flow = flows[0] if len(flows) == 1 else ""
    return found


@node("promote.fits")
def fits(found: Assessment) -> bool:
    ok = not found.reasons
    choose("yes" if ok else "no")
    return ok


@node("promote.move")
def move(root: str, scenario_id: str, flow: str, designs: str) -> Promotion:
    file, name = scenario_id.split("::", 1)
    source = Path(root) / file
    text = source.read_text()
    scenario = next(s for s in parse_feature(text, file) if s.name == name)
    rest = _without(text, scenario.line)
    destination = Path(root) / designs / f"{flow}.feature"
    existing = destination.read_text() if destination.exists() else f"Feature: {flow}\n"
    destination.write_text(existing.rstrip("\n") + "\n\n" + _indent(scenario_text(scenario)))
    if parse_feature(rest, file):
        source.write_text(rest)
    else:
        source.unlink()
    rel = destination.relative_to(Path(root)).as_posix()
    return Promotion(scenario_id=scenario_id, moved=True, destination=rel,
                     message=f"“{name}” is now part of the compiler ({rel}): it runs on every compile, and the build doesn't compile if it breaks.")


@node("promote.refuse")
def refuse(found: Assessment) -> Promotion:
    reasons = "; ".join(found.reasons)
    return Promotion(scenario_id=found.scenario_id, moved=False,
                     message=f"It stays on demand: {reasons}.")


def _without(text: str, scenario_line: int) -> str:
    """The feature text with the scenario starting at ``scenario_line`` (and its tag lines) taken out."""
    lines = text.splitlines()
    start = scenario_line - 1
    while start > 0 and lines[start - 1].strip().startswith("@"):
        start -= 1
    end = scenario_line
    while end < len(lines):
        stripped = lines[end].strip()
        if stripped.startswith(("Scenario:", "Example:")) or (stripped.startswith("@") and _next_is_scenario(lines, end)):
            break
        end += 1
    kept = lines[:start] + lines[end:]
    return "\n".join(kept).rstrip("\n") + "\n"


def _next_is_scenario(lines: list[str], i: int) -> bool:
    while i < len(lines) and lines[i].strip().startswith("@"):
        i += 1
    return i < len(lines) and lines[i].strip().startswith(("Scenario:", "Example:"))


def _indent(block: str) -> str:
    return "\n".join(("  " + line if line.strip() else line) for line in block.splitlines()) + "\n"
