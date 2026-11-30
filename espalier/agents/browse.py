"""Choosing a project folder from the studio. Built from design/browse.mmd.

A browser can't hand a web page a folder path, so the studio asks its own server to list folders.
It lists folder names only (never files or their contents), never hidden folders, and never
anything outside your home folder. A folder counts as a project when it has espalier.json.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from espalier import choose, node

MARKERS = ("espalier.json", "semantic-os.json")
MAX_ENTRIES = 400


@dataclass
class Folder:
    name: str
    path: str
    project: bool


@dataclass
class Listing:
    path: str  # the folder listed (resolved)
    parent: str | None  # None at the home folder
    project: bool  # is the listed folder itself a project
    code: bool = False  # does it hold Python code (in it or one level down), so it could be imported
    folders: list[Folder] = field(default_factory=list)
    message: str = ""


@node("browse")
def browse(asked: str, home: str) -> Listing:
    where = resolve(asked, home)
    if inside(where, home):
        return list_folders(where, home)
    return refuse(asked, home)


@node("browse.resolve")
def resolve(asked: str, home: str) -> str:
    base = Path(home).expanduser()
    raw = Path(asked).expanduser() if asked else base
    return os.path.realpath(raw if raw.is_absolute() else base / raw)


def _within(path: str, home: str) -> bool:
    root = os.path.realpath(Path(home).expanduser())
    return path == root or path.startswith(root + os.sep)


@node("browse.inside")
def inside(path: str, home: str) -> bool:
    ok = _within(path, home) and os.path.isdir(path)
    choose("yes" if ok else "no")
    return ok


def _is_project(path: str) -> bool:
    return any(os.path.isfile(os.path.join(path, m)) for m in MARKERS)


@node("browse.list")
def list_folders(path: str, home: str) -> Listing:
    return _listing(path, home)


def _listing(path: str, home: str) -> Listing:
    root = os.path.realpath(Path(home).expanduser())
    folders: list[Folder] = []
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except OSError:
        names = []
    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(path, name)
        real = os.path.realpath(full)
        if not os.path.isdir(real) or not _within(real, home):  # a link that leads outside home is not listed
            continue
        folders.append(Folder(name=name, path=real, project=_is_project(real)))
        if len(folders) >= MAX_ENTRIES:
            break
    parent = None if path == root else os.path.dirname(path)
    return Listing(path=path, parent=parent, project=_is_project(path), folders=folders, code=_has_code(path))


PROJECT_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")


def _has_code(path: str) -> bool:
    """Something to import: a Python file in the folder, a Python project file, or Python files in src/.
    It never looks inside other folders (that would be slow at the home folder, and some are private)."""
    try:
        names = os.listdir(path)
    except OSError:
        return False
    if any(n.endswith(".py") and os.path.isfile(os.path.join(path, n)) for n in names) or any(n in names for n in PROJECT_FILES):
        return True
    src = os.path.join(path, "src")
    try:
        return os.path.isdir(src) and any(n.endswith(".py") for n in os.listdir(src))
    except OSError:
        return False


@node("browse.refuse")
def refuse(asked: str, home: str) -> Listing:
    listing = _listing(os.path.realpath(Path(home).expanduser()), home)
    listing.message = f"{asked} is not a folder inside your home folder, so the studio started from home instead."
    return listing
