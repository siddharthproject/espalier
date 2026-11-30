"""Does a file look like it holds a secret? Used before committing a build and before showing a file."""
from __future__ import annotations

import re
from pathlib import Path

_SECRET_CONTENT = [
    (re.compile(r"[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s@/]+@"), "a URL with a password"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "an AWS access key"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "a private key"),
    (re.compile(r"\b(sk|rk)-[A-Za-z0-9_-]{20,}"), "an API key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "a GitHub token"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "a Slack token"),
    (re.compile(r"(?i)\b(password|passwd|secret|api_?key|token)\s*[:=]\s*(['\"]?[^\s'\"]{6,})"), "a password or key assignment"),
]


_ASSIGNMENT = "a password or key assignment"


def secret_reason(path: Path, name: str) -> str:
    """Why a file looks like it holds a secret, or "" if it doesn't."""
    if _looks_secret(name):
        return "its name"
    try:
        if not path.is_file() or path.stat().st_size > 1_000_000:
            return ""
        text = path.read_text(errors="ignore")
    except OSError:
        return ""
    for pattern, what in _SECRET_CONTENT:
        for match in pattern.finditer(text):
            if what == _ASSIGNMENT and _not_a_literal(match.group(2)):
                continue
            return f"it contains {what}"
    return ""


def _not_a_literal(value: str) -> bool:
    """`TOKEN = secrets.token_urlsafe(16)`, `"__TOKEN__"`, `${API_KEY}`: code or a placeholder, not a secret."""
    if re.split(r"[)\]\[,;`]", value)[0].lower() in ("true", "false", "none", "null"):  # token=False), password: null
        return True
    value = value.strip("'\"")
    return ("(" in value or re.fullmatch(r"__\w+__", value) is not None or value[:1] in "${<"
            or re.fullmatch(r"[A-Za-z_][\w.]*", value) is not None and "." in value)


_SECRET_NAMES = (".env", ".pem", ".key", ".p12", "id_rsa", "id_ed25519", "credentials", "secret", ".netrc")


def _looks_secret(path: str) -> bool:
    name = Path(path).name.lower()
    return name.startswith(".env") or any(token in name for token in _SECRET_NAMES[1:])
