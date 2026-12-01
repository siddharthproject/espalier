"""The Espalier tools for any agent that speaks MCP (Claude Code, Codex). Built from design/mcp.mmd.

One JSON-RPC message in, at most one reply out. The tools act through a backend (the project),
so the agent can compile its own work and record decisions inside its loop, instead of learning
about problems only when a round ends. A decision the agent records is never *stated*.
"""
from __future__ import annotations

import json
from typing import Any, Protocol

from espalier import choose, node

PROTOCOL_VERSION = "2025-06-18"
AGENT_ORIGINS = ("filled", "assumed", "open")

TOOLS: dict[str, dict[str, Any]] = {
    "esp_brief": {
        "description": "The current brief: what to build (or plan) and the contract the code must follow.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "esp_compile": {
        "description": "Compile the code against the designs now. Says whether it compiles, and lists every problem to fix.",
        "inputSchema": {"type": "object", "properties": {"flow": {"type": "string", "description": "one flow (default: all)"}}},
    },
    "esp_explain": {
        "description": "The user's design, and what is inside each box, by who decided it.",
        "inputSchema": {"type": "object", "properties": {"flow": {"type": "string"}}},
    },
    "esp_questions": {
        "description": "Open questions waiting for the user.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "esp_request_design_change": {
        "description": ("While building: the design can't be built as written. Say which flow, why, and the change you "
                        "need. If the user auto-accepts design changes you may edit the design now; otherwise wait for "
                        "their answer. Never work around the design."),
        "inputSchema": {"type": "object", "required": ["flow", "reason", "change"], "properties": {
            "flow": {"type": "string"}, "reason": {"type": "string", "description": "what you hit"},
            "change": {"type": "string", "description": "the design change you need"}}},
    },
    "esp_record_decision": {
        "description": ("Record a lower-level choice in a design (usually the box's inner layer). origin is filled "
                        "(an implementation detail), assumed (a guess the user would notice) or open (a question "
                        "for the user, with options). Only the user states things."),
        "inputSchema": {"type": "object", "required": ["flow", "topic", "choice"], "properties": {
            "flow": {"type": "string", "description": "flow or inner layer, e.g. checkout.charge_card"},
            "topic": {"type": "string"}, "choice": {"type": "string", "description": "your choice, or ? if open"},
            "step": {"type": "string", "description": "the step it is about (default: the whole flow)"},
            "origin": {"type": "string", "enum": list(AGENT_ORIGINS)},
            "options": {"type": "array", "items": {"type": "string"}}}},
    },
}


class Backend(Protocol):
    def brief(self) -> str: ...
    def check(self, flow: str | None) -> dict[str, Any]: ...
    def explain(self, flow: str | None) -> str: ...
    def questions(self) -> list[dict[str, Any]]: ...
    def record_decision(self, flow: str, topic: str, choice: str, step: str | None, origin: str,
                        options: list[str]) -> dict[str, Any]: ...
    def request_design_change(self, flow: str, reason: str, change: str) -> dict[str, Any]: ...


@node("mcp")
def handle(line: str, backend: Backend) -> dict | None:
    message = parse(line)
    which = kind(message)
    if which == "notification":
        return ignore(message)
    if which == "initialize":
        result = initialize(message)
    elif which == "list":
        result = list_tools(message)
    elif which == "call":
        result = call_tool(message, backend)
    else:
        return unknown(message)
    return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


@node("mcp.parse")
def parse(line: str) -> dict:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        return {"jsonrpc": "2.0", "id": None, "method": "", "invalid": "not JSON"}
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "method": "", "invalid": "not an object"}
    return message


@node("mcp.kind")
def kind(message: dict) -> str:
    method = message.get("method", "")
    if "invalid" in message:
        which = "other"
    elif "id" not in message:
        which = "notification"
    else:
        which = {"initialize": "initialize", "tools/list": "list", "tools/call": "call"}.get(method, "other")
    choose(which)
    return which


@node("mcp.initialize")
def initialize(message: dict) -> dict:
    asked = (message.get("params") or {}).get("protocolVersion")
    return {"protocolVersion": asked or PROTOCOL_VERSION, "capabilities": {"tools": {}},
            "serverInfo": {"name": "espalier", "version": "0.1"},
            "instructions": "Espalier: compile your work against the designs (esp_compile) before you finish; "
                            "record lower-level choices with esp_record_decision; never edit the user's own designs; if one can't be built as written, call esp_request_design_change."}


@node("mcp.list_tools")
def list_tools(message: dict) -> dict:
    return {"tools": [{"name": name, **spec} for name, spec in TOOLS.items()]}


@node("mcp.call_tool")
def call_tool(message: dict, backend: Backend) -> dict:
    params = message.get("params") or {}
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in TOOLS:
        return _result(f"unknown tool {name!r}; the Espalier tools are {', '.join(TOOLS)}", error=True)
    if not isinstance(args, dict):
        return _result("arguments must be an object", error=True)
    try:
        if name == "esp_brief":
            return _result(backend.brief())
        if name == "esp_compile":
            return _check_result(backend.check(args.get("flow")))
        if name == "esp_explain":
            return _result(backend.explain(args.get("flow")))
        if name == "esp_questions":
            questions = backend.questions()
            return _result(json.dumps(questions, indent=2) if questions else "No open questions.")
        if name == "esp_request_design_change":
            missing = [k for k in ("flow", "reason", "change") if not str(args.get(k) or "").strip()]
            if missing:
                return _result(f"missing {', '.join(missing)}", error=True)
            return _result(backend.request_design_change(str(args["flow"]), str(args["reason"]), str(args["change"]))["text"])
        missing = [k for k in ("flow", "topic", "choice") if not str(args.get(k) or "").strip()]
        if missing:
            return _result(f"missing {', '.join(missing)}", error=True)
        origin = str(args.get("origin") or "filled")
        note = ""
        if origin not in AGENT_ORIGINS:
            note = f" (you asked for '{origin}'; only the user states things, so it is filled)"
            origin = "filled"
        recorded = backend.record_decision(str(args["flow"]), str(args["topic"]), str(args["choice"]),
                                           args.get("step") or None, origin, [str(o) for o in args.get("options") or []])
        return _result(f"recorded: {recorded.get('text', args['topic'])} ({recorded.get('origin', origin)}){note}")
    except Exception as exc:  # noqa: BLE001 — any failure becomes an error result the agent can read
        return _result(f"{name} failed: {exc}", error=True)


def _check_result(summary: dict[str, Any]) -> dict:
    if summary.get("passed"):
        return _result("It compiles. " + summary.get("headline", ""))
    problems = "\n".join(f"- {p}" for p in summary.get("problems", [])) or summary.get("error", "")
    return _result(f"It doesn't compile. Fix these, then compile again:\n{problems}", error=False)


def _result(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


@node("mcp.ignore")
def ignore(message: dict) -> None:
    return None


@node("mcp.unknown")
def unknown(message: dict) -> dict:
    if "invalid" in message:
        error = {"code": -32700 if message["invalid"] == "not JSON" else -32600, "message": f"invalid request: {message['invalid']}"}
    else:
        error = {"code": -32601, "message": f"method not found: {message.get('method')}"}
    return {"jsonrpc": "2.0", "id": message.get("id"), "error": error}
