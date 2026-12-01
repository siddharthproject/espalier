"""A terminal in the studio: your own shell, in the project folder, like the one in an IDE.

The studio's server is plain HTTP (no websockets), so the page polls for output and posts keystrokes. A shell
runs on a pseudo-terminal, so full-screen programs (claude, vim, top) work. Only the studio page itself can use
it: every request needs the page's per-run token, and the server listens on 127.0.0.1 only.
"""
from __future__ import annotations

import fcntl
import os
import pty
import secrets
import signal
import struct
import termios
import threading
import time
from dataclasses import dataclass, field

KEEP = 1 << 20  # keep the last 1 MB of output for a page that reconnects


@dataclass
class Shell:
    pid: int
    fd: int
    cwd: str
    buffer: bytearray = field(default_factory=bytearray)
    start: int = 0  # offset of buffer[0] in the whole output so far
    alive: bool = True
    ready: threading.Condition = field(default_factory=threading.Condition)

    @property
    def end(self) -> int:
        return self.start + len(self.buffer)


_shells: dict[str, Shell] = {}
_lock = threading.Lock()


def start(cwd: str, cols: int = 100, rows: int = 24, command: str | None = None) -> str:
    """Start the user's login shell in ``cwd`` (optionally typing ``command`` into it). Returns its id."""
    shell = os.environ.get("SHELL") or "/bin/zsh"
    pid, fd = pty.fork()
    if pid == 0:  # the child: become the shell
        try:
            os.chdir(cwd)
        except OSError:
            pass
        env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor", "ESP_STUDIO_TERMINAL": "1"}
        os.execvpe(shell, [shell, "-l"], env)
    term = Shell(pid=pid, fd=fd, cwd=cwd)
    resize_fd(fd, cols, rows)
    tid = secrets.token_hex(6)
    with _lock:
        _shells[tid] = term
    threading.Thread(target=_pump, args=(term,), daemon=True).start()
    if command:
        threading.Timer(0.4, lambda: write(tid, command + "\r")).start()
    return tid


def _pump(term: Shell) -> None:
    while True:
        try:
            chunk = os.read(term.fd, 65536)
        except OSError:
            chunk = b""
        with term.ready:
            if not chunk:
                term.alive = False
                term.ready.notify_all()
                return
            term.buffer += chunk
            if len(term.buffer) > KEEP:
                drop = len(term.buffer) - KEEP
                del term.buffer[:drop]
                term.start += drop
            term.ready.notify_all()


def read(tid: str, since: int, wait: float = 0.8) -> dict:
    """Output after offset ``since``; waits up to ``wait`` seconds for some to arrive."""
    term = _get(tid)
    deadline = time.monotonic() + wait
    with term.ready:
        while term.end <= since and term.alive and time.monotonic() < deadline:
            term.ready.wait(max(0.0, deadline - time.monotonic()))
        begin = max(since, term.start)
        data = bytes(term.buffer[begin - term.start:])
        return {"data": data, "next": term.end, "alive": term.alive, "skipped": begin > since}


def foreground(tid: str) -> str:
    """The command running in the terminal's foreground ("claude", "node", …), or "" when it's the shell's prompt."""
    import subprocess
    term = _get(tid)
    try:
        group = os.tcgetpgrp(term.fd)
    except OSError:
        return ""
    if group == term.pid:
        return ""
    done = subprocess.run(["ps", "-o", "comm=", "-p", str(group)], capture_output=True, text=True)
    return os.path.basename(done.stdout.strip())


def write(tid: str, data: str) -> None:
    term = _get(tid)
    if term.alive:
        os.write(term.fd, data.encode())


def resize(tid: str, cols: int, rows: int) -> None:
    resize_fd(_get(tid).fd, cols, rows)


def resize_fd(fd: int, cols: int, rows: int) -> None:
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(2, rows), max(2, cols), 0, 0))
    except OSError:
        pass


def stop(tid: str) -> None:
    with _lock:
        term = _shells.pop(tid, None)
    if term is not None:
        try:
            os.kill(term.pid, signal.SIGHUP)
        except OSError:
            pass


def stop_all() -> None:
    for tid in list(_shells):
        stop(tid)


def _get(tid: str) -> Shell:
    with _lock:
        term = _shells.get(tid)
    if term is None:
        raise KeyError("that terminal has closed; open a new one")
    return term
