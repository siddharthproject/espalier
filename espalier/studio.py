"""The studio: a local web app for designing, building and rolling back an Espalier project.

    esp studio            # opens http://127.0.0.1:8770

Listens on localhost only. Every write request must carry the per-run token embedded in the
page, so other websites cannot drive it.
"""
from __future__ import annotations

import json
import secrets
import threading
import traceback
import webbrowser
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from espalier.agents.files import view_file
from espalier.design import DesignError
from espalier.workspace import Project, WorkspaceError

TOKEN = secrets.token_urlsafe(16)


def serve(project: Project, port: int = 8770, open_browser: bool = True) -> None:
    handler = type("Handler", (_Handler,), {"project": project})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Espalier studio for {project.root.name}: {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


class _Handler(BaseHTTPRequestHandler):
    project: Project

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — quiet
        return

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            self._send(HTTPStatus.OK, _page().replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._json(self.project.snapshot())
        elif path in ("/api/files", "/api/file"):
            if self.headers.get("X-Esp-Token") != TOKEN:  # file contents need the page's token, like writes
                self._send(HTTPStatus.FORBIDDEN, "missing token", "text/plain")
            elif path == "/api/files":
                self._json({"files": self.project.files(), "code": self.project.config["code"],
                            "rules": self.project.config["rules"], "harness": self.project.config["harness"],
                            "designs": self.project.config["designs"]})
            else:
                asked = (parse_qs(urlparse(self.path).query).get("path") or [""])[0]
                self._json(asdict(view_file(str(self.project.root), asked)))
        elif path.startswith("/version/"):
            parts = path.strip("/").split("/")  # version/<n>/receipt/<flow>
            if len(parts) == 4 and parts[0] == "version" and parts[1].isdigit() and parts[2] == "receipt":
                file = _receipt_file(self.project.state / "versions" / f"{int(parts[1]):04d}", unquote(parts[3]))
                if file.exists():
                    self._send(HTTPStatus.OK, file.read_text(), "text/html; charset=utf-8")
                    return
            self._send(HTTPStatus.NOT_FOUND, "No receipt was kept for that version.", "text/plain")
        elif path.startswith("/receipt/"):
            flow = unquote(path.removeprefix("/receipt/")).strip("/")
            file = _receipt_file(self.project.state / "receipts", flow)
            if file.exists():
                self._send(HTTPStatus.OK, file.read_text(), "text/html; charset=utf-8")
            else:
                self._send(HTTPStatus.NOT_FOUND, "No receipt yet: run a check or a build.", "text/plain")
        else:
            self._send(HTTPStatus.NOT_FOUND, "not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("X-Esp-Token") != TOKEN:
            self._send(HTTPStatus.FORBIDDEN, "missing token", "text/plain")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        parts = urlparse(self.path).path.strip("/").split("/")
        p = self.project
        try:
            match parts:
                case ["api", "flows"]:
                    result: Any = {"flow": p.new_flow(body["name"])}
                case ["api", "flow", flow, "text"]:
                    p.save_draft(flow, body["text"], note="edit text")
                    result = {"changes": p.changes(flow)}
                case ["api", "flow", flow, "edit"]:
                    op = body.pop("op")
                    result = {"changes": p.edit(flow, op, **body)}
                case ["api", "flow", flow, "ask"]:
                    result = p.ask(flow, body["instruction"])
                case ["api", "flow", flow, "undo"]:
                    result = {"undone": p.undo(flow)}
                case ["api", "flow", flow, "discard"]:
                    p.discard_draft(flow)
                    result = {}
                case ["api", "flow", flow, "check"]:
                    result = p.check(flow)
                case ["api", "build"]:
                    result = {"build": vars(p.start_build(body.get("mode")))}
                case ["api", "build", "check"]:
                    threading.Thread(target=p.finish_build, daemon=True).start()
                    result = {}
                case ["api", "approve"]:
                    result = {"version": p.approve(note=str(body.get("note") or ""), via="studio",
                                                   include_other=bool(body.get("include_other"))).number}
                case ["api", "reject"]:
                    result = {"build": vars(p.reject())}
                case ["api", "plan"]:
                    result = {"plan": p.start_plan(str(body.get("mode") or "mixed"), agent=body.get("agent"))}
                case ["api", "plan", "check"]:
                    result = {"plan": p.finish_plan()}
                case ["api", "answer"]:
                    result = p.answer(str(body["ref"]), choice=body.get("choice"), reject=bool(body.get("reject")),
                                      agent_decides=bool(body.get("agent")))
                case ["api", "keep"]:
                    result = p.keep(str(body["ref"]))
                case ["api", "decide"]:
                    result = p.decide(str(body["flow"]), str(body["topic"]), str(body["choice"]), step=body.get("step") or None)
                case ["api", "rollback"]:
                    result = {"version": p.rollback(int(body["version"]), force=bool(body.get("force"))).number}
                case _:
                    self._json({"error": "unknown request"}, HTTPStatus.NOT_FOUND)
                    return
        except (WorkspaceError, DesignError, KeyError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:  # noqa: BLE001 — show unexpected errors in the UI
            traceback.print_exc()
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self._json(result)

    def _json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(data, default=str), "application/json")

    def _send(self, status: HTTPStatus, body: str, content_type: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def _receipt_file(folder: Path, name: str) -> Path:
    """receipt.html of a flow, or the page of one of its inner layers (layer-<flow>.<box>.html, linked from it)."""
    name = Path(name).name
    if name.startswith("layer-") and name.endswith(".html"):
        return folder / name.removeprefix("layer-").split(".")[0] / name
    return folder / name / "receipt.html"


def _page() -> str:
    """The studio page (read on each load, so an edited page shows up on refresh)."""
    return (Path(__file__).parent / "studio.html").read_text()
