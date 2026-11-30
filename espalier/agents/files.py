"""What the studio may show from the project, read-only. Built from design/file_view.mmd.

The studio is an IDE for designs: you can read anything in the project (code, rules, tests, receipts),
but it never shows files outside the project, Espalier's own private state, or anything
that looks like a secret.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from espalier import choose, node
from espalier.leaks import secret_reason

MAX_BYTES = 400_000
STATE_DIR = ".espalier"
STATE_SHOWN = ("receipts/", "build/brief.md", "build/log.txt", "build/problems.md", "plan/brief.md", "versions/")
HIDDEN_DIRS = (".git", ".venv", "node_modules", "__pycache__")


@dataclass
class Where:
    asked: str
    path: str  # relative to the project, posix
    inside: bool
    exists: bool


@dataclass
class FileView:
    path: str
    text: str = ""
    truncated: bool = False
    size: int = 0
    error: str = ""


@node("file_view")
def view_file(root: str, asked: str) -> FileView:
    where = resolve(root, asked)
    ok, why = allowed(root, where)
    return read(root, where) if ok else refuse(where, why)


@node("file_view.resolve")
def resolve(root: str, asked: str) -> Where:
    base = Path(root).resolve()
    full = (base / asked.lstrip("/")).resolve() if not Path(asked).is_absolute() else Path(asked).resolve()
    try:
        rel = full.relative_to(base).as_posix()
    except ValueError:
        return Where(asked=asked, path=str(full), inside=False, exists=full.exists())
    return Where(asked=asked, path=rel, inside=True, exists=full.is_file())


@node("file_view.allowed")
def allowed(root: str, where: Where) -> tuple[bool, str]:
    ok, why = _judge(root, where)
    choose("yes" if ok else "no")
    return ok, why


def _judge(root: str, where: Where) -> tuple[bool, str]:
    if not where.inside:
        return False, "it is outside the project"
    parts = where.path.split("/")
    if parts[0] == STATE_DIR:
        rest = "/".join(parts[1:])
        if not rest.startswith(STATE_SHOWN) or rest.startswith("versions/") and not rest.endswith((".html", ".md")):
            return False, "that is Espalier's own state; receipts, briefs and the build log can be shown"
    elif any(p in HIDDEN_DIRS for p in parts):
        return False, "that folder is not part of the project's source"
    if not where.exists:
        return False, "there is no such file"
    why = secret_reason(Path(root).resolve() / where.path, where.path)
    if why:
        return False, f"it looks like it holds a secret ({why})"
    return True, ""


@node("file_view.read")
def read(root: str, where: Where) -> FileView:
    data = (Path(root).resolve() / where.path).read_bytes()
    text = data[:MAX_BYTES].decode("utf-8", errors="replace")
    return FileView(path=where.path, text=text, truncated=len(data) > MAX_BYTES, size=len(data))


@node("file_view.refuse")
def refuse(where: Where, why: str) -> FileView:
    return FileView(path=where.path if where.inside else where.asked, error=f"The studio won't show {where.asked}: {why}.")
