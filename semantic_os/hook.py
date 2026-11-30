"""Claude Code Stop hook: block the agent from finishing while the receipt fails.

Configure in ``.claude/settings.json`` of the project being built::

    {"hooks": {"Stop": [{"hooks": [{"type": "command",
      "command": "python -m semantic_os.hook check --design design/flow.mmd --code src --rules rules.py --harness harness.py"}]}]}}

On failure the hook exits with code 2 and writes the receipt's problems to stderr, which
Claude Code hands back to the agent as the reason it may not stop yet. After
``MAX_ATTEMPTS`` blocked stops in one session it lets the agent stop, so a problem the
agent cannot fix does not loop forever; the failing receipt is still on disk.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

from semantic_os import cli

MAX_ATTEMPTS = 3


def main(argv: list[str] | None = None) -> int:
    payload = _read_payload()
    args = argv if argv is not None else sys.argv[1:]
    out_dir = _out_dir(args)

    with contextlib.redirect_stdout(io.StringIO()):
        code = cli.main(args)
    if code == 0:
        _reset_attempts(payload)
        return 0

    attempts = _bump_attempts(payload)
    summary_file = out_dir / "receipt.json"
    if summary_file.exists():
        problems = "\n".join(f"- {p}" for p in json.loads(summary_file.read_text())["problems"])
    else:
        problems = "The checker did not produce a receipt (it may have crashed); run it by hand to see why."
    if attempts > MAX_ATTEMPTS:
        print(f"Semantic OS: receipt still failing after {MAX_ATTEMPTS} attempts; see {out_dir / 'receipt.md'}", file=sys.stderr)
        return 0
    print(
        "The code does not yet match its design. Fix the problems below (change the code, or tell the user if the "
        f"design or a rule looks wrong), then finish again. Full receipt: {out_dir / 'receipt.md'}\n{problems.strip()}",
        file=sys.stderr,
    )
    return 2


def _read_payload() -> dict[str, object]:
    if sys.stdin.isatty():
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _out_dir(args: list[str]) -> Path:
    if "--out" in args and args.index("--out") + 1 < len(args):
        return Path(args[args.index("--out") + 1])
    return Path("sos-out")


def _attempts_file(payload: dict[str, object]) -> Path:
    session = str(payload.get("session_id", "default"))
    return Path(tempfile.gettempdir()) / f"semantic-os-stop-{session}.count"


def _bump_attempts(payload: dict[str, object]) -> int:
    path = _attempts_file(payload)
    count = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(count))
    return count


def _reset_attempts(payload: dict[str, object]) -> None:
    _attempts_file(payload).unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
