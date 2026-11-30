"""The studio serves the IDE page and lets it read project files, read-only and fenced."""
from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from espalier import studio
from espalier.workspace import Project


@pytest.fixture
def server(tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    project = Project.init(tmp_path, flow="orders")
    project.save_draft("orders", "%% flow: orders\nflowchart LR\n    a[A] --> b[B]\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "orders.py").write_text('from espalier import node\n\n@node("orders.a")\ndef a():\n    return 1\n')
    (tmp_path / ".env").write_text("API_KEY=" + "sk-" + "live-1234567890abcdefghijkl\n")  # split so this file holds no key
    handler = type("Handler", (studio._Handler,), {"project": project})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", project
    httpd.shutdown()


def _get(url: str, token: bool = True):
    request = urllib.request.Request(url, headers={"X-Esp-Token": studio.TOKEN} if token else {})
    with urllib.request.urlopen(request) as response:
        return response.read().decode()


def test_page_is_the_ide_shell(server):
    base, _ = server
    page = _get(base + "/", token=False)
    assert studio.TOKEN in page and 'id="activity"' in page and 'id="ptabs"' in page and "⌘K" in page


def test_file_reading_needs_the_token_and_stays_in_the_project(server):
    base, project = server
    with pytest.raises(urllib.error.HTTPError) as no_token:
        _get(base + "/api/file?path=src/orders.py", token=False)
    assert no_token.value.code == 403
    shown = json.loads(_get(base + "/api/file?path=src/orders.py"))
    assert '@node("orders.a")' in shown["text"] and not shown["error"]
    assert "secret" in json.loads(_get(base + "/api/file?path=.env"))["error"]
    assert "outside the project" in json.loads(_get(base + "/api/file?path=../../etc/hosts"))["error"]
    listed = json.loads(_get(base + "/api/files"))
    assert "src/orders.py" in listed["files"] and "design/orders.mmd" in listed["files"]
    state = json.loads(_get(base + "/api/state", token=False))
    assert state["flows"][0]["built_text"] == ""  # nothing built yet: the diff view compares with nothing
