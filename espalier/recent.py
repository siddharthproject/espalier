"""Projects you opened recently, for the studio's welcome screen (kept in ~/.espalier, outside any project)."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MARKERS = ("espalier.json", "semantic-os.json")
LIMIT = 12


def _file() -> Path:
    return Path(os.environ.get("ESPALIER_HOME") or Path.home() / ".espalier") / "recent.json"


def is_project(folder: Path) -> bool:
    return any((folder / m).is_file() for m in MARKERS)


def recent_projects() -> list[dict[str, Any]]:
    try:
        items = json.loads(_file().read_text())
    except (OSError, ValueError):
        return []
    return [i for i in items if isinstance(i, dict) and is_project(Path(i.get("path", "")))][:LIMIT]


def remember(root: Path) -> None:
    entry = {"path": str(root), "name": root.name, "opened_at": datetime.now(UTC).isoformat(timespec="seconds")}
    items = [entry] + [i for i in recent_projects() if i["path"] != str(root)]
    try:
        _file().parent.mkdir(parents=True, exist_ok=True)
        _file().write_text(json.dumps(items[:LIMIT], indent=2))
    except OSError:
        pass  # a read-only home folder must not stop the studio


def forget(path: str) -> None:
    items = [i for i in recent_projects() if i["path"] != path]
    try:
        _file().write_text(json.dumps(items, indent=2))
    except OSError:
        pass
