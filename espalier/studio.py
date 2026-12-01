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

from espalier.agents.browse import browse
from espalier.agents.files import view_file
from espalier.design import slug
from espalier.example import create_example
from espalier.recent import forget, is_project, recent_projects, remember
from espalier.design import DesignError
from espalier.workspace import Project, WorkspaceError

TOKEN = secrets.token_urlsafe(16)


class App:
    """What the studio has open: one project, or none (the welcome screen)."""

    def __init__(self, project: Project | None) -> None:
        self.project = project
        if project is not None:
            remember(project.root)

    def open(self, folder: Path) -> Project:
        root = next((f for f in [folder, *folder.parents] if is_project(f)), None)
        if root is None:
            raise WorkspaceError(f"{folder} is not an Espalier project. Create one there with New project.")
        self.project = Project(root)
        remember(root)
        return self.project


def make_handler(project: Project | None, home: str | None = None) -> type[BaseHTTPRequestHandler]:
    return type("Handler", (_Handler,), {"app": App(project), "home": home or str(Path.home())})


def serve(project: Project | None, port: int = 8770, open_browser: bool = True) -> None:
    from espalier import credentials
    credentials.apply_env()  # a saved API key reaches the agents this studio starts
    handler = make_handler(project)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Espalier studio{f' for {project.root.name}' if project else ''}: {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        from espalier import terminal
        terminal.stop_all()


class _Handler(BaseHTTPRequestHandler):
    app: App
    home: str

    @property
    def project(self) -> Project:
        if self.app.project is None:
            raise WorkspaceError("no project is open")
        return self.app.project

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — quiet
        return

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            self._send(HTTPStatus.OK, _page().replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        elif path == "/api/state":
            if self.app.project is None:
                self._json({"welcome": True, "recent": recent_projects(), "home": self.home})
            else:
                self._json({**self.project.snapshot(), "recent": recent_projects(), "home": self.home})
        elif path == "/api/term/read":
            if self.headers.get("X-Esp-Token") != TOKEN:
                self._send(HTTPStatus.FORBIDDEN, "missing token", "text/plain")
                return
            import base64
            from espalier import terminal
            q = parse_qs(urlparse(self.path).query)
            try:
                out = terminal.read((q.get("id") or [""])[0], int((q.get("since") or ["0"])[0]))
            except KeyError as exc:
                self._json({"error": str(exc), "alive": False}, HTTPStatus.GONE)
                return
            self._json({**out, "data": base64.b64encode(out["data"]).decode(), "fg": terminal.foreground((q.get("id") or [""])[0])})
        elif path == "/api/browse":
            if self.headers.get("X-Esp-Token") != TOKEN:
                self._send(HTTPStatus.FORBIDDEN, "missing token", "text/plain")
            else:
                asked = (parse_qs(urlparse(self.path).query).get("path") or [""])[0]
                self._json(asdict(browse(asked, self.home)))
        elif self.app.project is None and path.startswith(("/api/", "/receipt/", "/version/")):
            self._json({"error": "no project is open"}, HTTPStatus.CONFLICT)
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
                self._send(HTTPStatus.NOT_FOUND, "No receipt yet: compile or build first.", "text/plain")
        else:
            self._send(HTTPStatus.NOT_FOUND, "not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("X-Esp-Token") != TOKEN:
            self._send(HTTPStatus.FORBIDDEN, "missing token", "text/plain")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        parts = urlparse(self.path).path.strip("/").split("/")
        try:
            if parts[:2] == ["api", "connect"]:  # an API key, kept outside every project (see credentials.py)
                from espalier import credentials
                from espalier.workspace import Project as _P
                if body.get("forget"):
                    credentials.forget(str(body["provider"]))
                else:
                    credentials.save(str(body.get("provider") or ""), str(body.get("key") or ""))
                if body.get("agent") and self.app.project is not None:
                    self.app.project.set_config(agent=str(body["agent"]))
                _P._agent_cache = None
                self._json({"connected": credentials.connected()})
                return
            if parts[:2] == ["api", "auto-compile"]:  # compile by itself whenever the code or checks drift from the last compile
                self.app.project.set_config(auto_compile=bool(body.get("on")))
                self._json({"auto_compile": bool(body.get("on"))})
                return
            if parts[:2] == ["api", "studio-layout"]:  # box positions: studio-only, kept in .espalier/studio.json
                self._json({"studio": self.app.project.set_layout(str(body["flow"]), body.get("layout") or {})})
                return
            if parts[:2] == ["api", "design-changes"]:  # during a build: ask before the agent changes the design, or auto-accept
                if body.get("mode") in ("ask", "auto"):
                    self.app.project.set_config(design_changes=body["mode"])
                if "allow" in body:
                    if not isinstance(body["allow"], bool):
                        raise ValueError("allow must be true or false")
                    self.app.project.answer_design_request(body["allow"])
                self._json({"design_changes": {"mode": self.app.project.design_change_mode(), "request": self.app.project.design_request()}})
                return
            if parts[:2] == ["api", "agent"]:  # choose the agent, and look again whether it's ready
                from espalier.workspace import Project as _P, agent_status
                if body.get("agent") and self.app.project is not None:
                    self.app.project.set_config(agent=str(body["agent"]))
                _P._agent_cache = None
                from espalier import credentials
                self._json({a: agent_status(a) for a in ("claude", "codex", "handoff")} | {"keys": credentials.connected()})
                return
            if parts[:2] == ["api", "talk"]:  # a design or build conversation with the project's agent
                if self.app.project is None:
                    self._json({"error": "open a project first"}, HTTPStatus.CONFLICT)
                    return
                self._json(self.app.project.conversation(str(body.get("stage") or "design"), resume=bool(body.get("resume"))))
                return
            if parts[:2] == ["api", "term"]:  # the studio's terminal: works with or without a project open
                from espalier import terminal
                op = parts[2] if len(parts) > 2 else ""
                if op == "start":
                    cwd = str(self.app.project.root) if self.app.project else self.home
                    self._json({"id": terminal.start(cwd, int(body.get("cols") or 100), int(body.get("rows") or 24),
                                                     body.get("command") or None), "cwd": cwd})
                elif op == "write":
                    terminal.write(str(body["id"]), str(body.get("data") or ""))
                    self._json({})
                elif op == "resize":
                    terminal.resize(str(body["id"]), int(body["cols"]), int(body["rows"]))
                    self._json({})
                elif op == "stop":
                    terminal.stop(str(body["id"]))
                    self._json({})
                else:
                    self._json({"error": "unknown terminal action"}, HTTPStatus.NOT_FOUND)
                return
            if parts[:1] == ["api"] and parts[1:2] and parts[1] in ("open", "new", "example", "close", "forget",
                                                                 "import-preview", "import"):
                self._json(self._project_action(parts[1], body))
                return
            p = self.project
            match parts:
                case ["api", "flows"]:
                    result: Any = {"flow": p.new_flow(body["name"])}
                case ["api", "flow", flow, "text"]:
                    p.save_draft(flow, body["text"], note="edit text")
                    result = {"changes": p.changes(flow)}
                case ["api", "flow", flow, "feature"]:
                    result = {"file": p.save_feature(flow, str(body.get("text") or ""))}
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
                case ["api", "scaffold"]:
                    result = {"written": p.scaffold()}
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
                case ["api", "tests", "run"]:
                    result = {"results": p.test_run(body.get("ids") or None, level=body.get("level") or None)}
                case ["api", "tests", "save"]:
                    if body.get("id"):
                        result = {"id": p.test_update(str(body["id"]), str(body["text"]))}
                    else:
                        file = p.test_save(str(body["text"]), level=str(body.get("level") or "scratch"), name=str(body.get("name") or ""))
                        result = {"file": file}
                case ["api", "tests", "draft"]:
                    result = {"text": p.test_draft(str(body["description"]), flow=body.get("flow") or None, box=body.get("box") or None)}
                case ["api", "tests", "promote"]:
                    result = p.test_promote(str(body["id"]))
                case ["api", "tests", "keep"]:
                    result = p.test_keep(str(body["id"]))
                case ["api", "tests", "delete"]:
                    p.test_delete(str(body["id"]))
                    result = {}
                case ["api", "tests", "resolve"]:
                    result = p.test_resolve(str(body["id"]), str(body["action"]))
                case ["api", "tests", "steps"]:
                    result = p.test_steps(body.get("agent") or None)
                case ["api", "rollback"]:
                    result = {"version": p.rollback(int(body["version"]), force=bool(body.get("force"))).number}
                case _:
                    self._json({"error": "unknown request"}, HTTPStatus.NOT_FOUND)
                    return
        except (WorkspaceError, DesignError, KeyError, ValueError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:  # noqa: BLE001 — show unexpected errors in the UI
            traceback.print_exc()
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self._json(result)

    def _project_action(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        """Open, create or close a project (the welcome screen and File-style commands)."""
        if action == "close":
            self.app.project = None
            return {"closed": True}
        if action == "forget":
            forget(str(body.get("path") or ""))
            return {}
        listing = browse(str(body.get("path") or ""), self.home)
        if listing.message:  # outside home, or not a folder: the browser started from home instead
            raise WorkspaceError(listing.message)
        folder = Path(listing.path)
        if action in ("import-preview", "import"):
            from espalier.importer import analyze, apply, render_preview
            plan = analyze(folder, entry=body.get("entry") or None, flow=body.get("flow") or None)
            if action == "import-preview":
                return {"plan": plan.to_json(), "preview": render_preview(plan)}
            result = apply(plan)
            if not result["ok"]:
                raise WorkspaceError(result["message"])
            project = self.app.open(folder)
            threading.Thread(target=lambda: project.check(plan.flow), daemon=True).start()  # first compile, in the background
            return {"root": str(project.root), "name": project.root.name, "imported": result}
        if action == "open":
            if not any(is_project(f) for f in [folder, *folder.parents]) and listing.code:
                return {"importable": True, "path": str(folder)}  # code but no Espalier project: offer to import it
            project = self.app.open(folder)
        elif action == "example":
            project = create_example(folder)
            self.app.project = project
            remember(project.root)
        else:
            name = slug(str(body.get("name") or "")).replace("_", "-")
            target = folder / name if name else folder
            if is_project(target):
                raise WorkspaceError(f"{target} is already an Espalier project: open it instead")
            if target.exists() and any(target.iterdir()) and not body.get("existing"):
                raise WorkspaceError(f"{target} already has files. Tick 'use an existing folder' to start a project in it.")
            project = Project.init(target, flow=str(body.get("flow") or "main"))
            self.app.project = project
            remember(project.root)
            words = str(body.get("describe") or "").strip()
            if words:  # what it should do, in words: kept as the first research note, then drafted into the design
                project.brief_path().parent.mkdir(parents=True, exist_ok=True)
                project.brief_path().write_text(f"# What it should do\n\n{words}\n")
                try:
                    drafted = project.ask(project.flows()[0], f"Draft the first design for this: {words}")
                    return {"root": str(project.root), "name": project.root.name, "drafted": drafted.get("note") or True}
                except WorkspaceError as exc:
                    return {"root": str(project.root), "name": project.root.name, "draft_error": str(exc)}
        return {"root": str(project.root), "name": project.root.name}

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
