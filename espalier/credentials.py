"""API keys for the agents, kept outside every project.

A person can connect a model provider instead of signing in to Claude Code or Codex: the key is saved in
~/.config/espalier/credentials.json, readable only by them (mode 600), never inside a project, so it can't be
committed. When Espalier starts it puts the key in its own environment (ANTHROPIC_API_KEY, OPENAI_API_KEY) unless
one is already set, and the agents it runs (Claude Code, Codex) use it from there.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

PROVIDERS = {
    "anthropic": {"env": "ANTHROPIC_API_KEY", "name": "Anthropic", "agent": "claude", "prefix": "sk-ant-"},
    "openai": {"env": "OPENAI_API_KEY", "name": "OpenAI", "agent": "codex", "prefix": "sk-"},
}


def path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "espalier" / "credentials.json"


def _load() -> dict[str, str]:
    try:
        return json.loads(path().read_text())
    except (OSError, ValueError):
        return {}


def save(provider: str, key: str) -> None:
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}; use one of {', '.join(PROVIDERS)}")
    key = key.strip()
    if len(key) < 20 or any(c.isspace() for c in key):
        raise ValueError("that doesn't look like an API key (paste the whole key, with no spaces)")
    data = _load() | {provider: key}
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.chmod(target, 0o600)
    os.environ[PROVIDERS[provider]["env"]] = key  # this process and the agents it starts use it from now on


def forget(provider: str) -> None:
    data = _load()
    if data.pop(provider, None) is not None:
        path().write_text(json.dumps(data))
    env = PROVIDERS.get(provider, {}).get("env")
    if env and os.environ.get(env) and os.environ.get(f"_ESP_SET_{env}"):
        os.environ.pop(env, None)


def apply_env() -> None:
    """Put saved keys into the environment (never over one the person set themselves)."""
    for provider, key in _load().items():
        env = PROVIDERS.get(provider, {}).get("env")
        if env and key and not os.environ.get(env):
            os.environ[env] = key
            os.environ[f"_ESP_SET_{env}"] = "1"


def connected() -> dict[str, str]:
    """Which providers have a key, shown masked: {"anthropic": "sk-ant-…a1b2"}."""
    out = {}
    for provider, meta in PROVIDERS.items():
        key = _load().get(provider) or os.environ.get(meta["env"]) or ""
        if key:
            out[provider] = f"{key[:7]}…{key[-4:]}"
    return out
