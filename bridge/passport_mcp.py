"""A small local MCP server that lets Hermes ask Passport to act on the PC.

Hermes calls a tool while it writes its reply. Passport records the request
here and carries it out after the reply ends. Standard library only.
"""

from __future__ import annotations

import errno
import json
import os
import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import __version__
from .ask import MAX_TEXT_CHARS
from .config import app_dir
from .hermes_command import find_hermes_command

DEFAULT_PORT = 47821
BIND_RETRY_INTERVAL = 0.25
BIND_RETRY_SECONDS = 10.0
SPARE_PORTS = 9  # the ports after DEFAULT_PORT, for when another program keeps it
_WINDOWS_ADDR_IN_USE = 10048

KINDS = ("replace", "task", "walkthrough")
TOOLS_VERSION = 4  # raise it when the tools change, so Hermes loads them again
MAX_GOAL = 20000
MAX_BODY = 2 * 1024 * 1024  # the longest selection, with every letter as \\uXXXX
MAX_DRAIN = 2 * MAX_BODY
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"
RECORD_RESULT = "Passport will do this after your reply."
NOW_RESULT = "Passport does this now. Say only: OK"
ACTS_NOW = ("replace", "task")  # these start without waiting for the end of Hermes's reply


class HandsError(RuntimeError):
    """A tool call that cannot be recorded."""


@dataclass(frozen=True)
class Action:
    kind: str
    text: str
    background: bool = False


def _shown(text: str) -> str:
    return '"' + (text if len(text) <= 60 else text[:57] + "...") + '"'


def apply_changes(selection: str, changes: object) -> str:
    """The selected text with every change made in it, all at the same time.

    A long text with a few wrong words needs only those words from Hermes, so it
    is quick and the rest stays as it was. "At the same time" lets two names swap.
    """
    if not isinstance(changes, list) or not changes:
        raise HandsError("changes must be a list of {find, replace}")
    text = selection.replace("\r\n", "\n")
    found = []
    for change in changes:
        old = change.get("find") if isinstance(change, dict) else None
        new = change.get("replace") if isinstance(change, dict) else None
        if not isinstance(old, str) or not old.strip() or not isinstance(new, str):
            raise HandsError("every change needs find and replace, both text")
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        everywhere = change.get("all") is True
        pattern = re.escape(old)
        if everywhere:  # whole words: "Ann" is not in "Anna"
            pattern = (r"(?<!\w)" if re.match(r"\w", old) else "") + pattern
            pattern += r"(?!\w)" if re.search(r"\w\Z", old) else ""
        spots = [match.span() for match in re.finditer(pattern, text)]
        if not spots:
            raise HandsError(f"{_shown(old)} is not in the selected text. Nothing was changed")
        if len(spots) > 1 and not everywhere:
            raise HandsError(
                f"{_shown(old)} is there {len(spots)} times. Give more of the text around it, "
                "or all: true for every one. Nothing was changed"
            )
        found += [(start, end, new) for start, end in spots]
    found.sort()
    for before, after in zip(found, found[1:]):
        if after[0] < before[1]:
            raise HandsError(
                f"two changes touch {_shown(text[after[0]:after[1]])}. Nothing was changed"
            )
    parts, at = [], 0
    for start, end, new in found:
        parts += [text[at:start], new]
        at = end
    return "".join(parts) + text[at:]


class Hands:
    """Thread-safe holder of at most one open turn."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token = 0
        self._open = False
        self._allowed: frozenset = frozenset()
        self._action: Optional[Action] = None
        self._guide: Optional[Callable[[], str]] = None
        self._selection = ""

    def open_turn(
        self,
        allowed: Iterable[str],
        drawing_guide: Optional[Callable[[], str]] = None,
        selection: str = "",
    ) -> int:
        with self._lock:
            self._token += 1
            self._open = True
            self._allowed = frozenset(allowed)
            self._action = None
            self._guide = drawing_guide
            self._selection = selection
            return self._token

    def change(self, changes: object) -> str:
        """Replace the selected text by itself with ``changes`` made in it."""
        with self._lock:
            if not self._open:
                raise HandsError("no open turn")
            if "replace" not in self._allowed or not self._selection:
                raise HandsError("action not allowed in this turn")
            selection = self._selection
        return self.record("replace", apply_changes(selection, changes))

    def drawing_guide(self) -> str:
        """How to draw on the user's screen. Hermes then draws in its reply."""
        with self._lock:
            if not self._open:
                raise HandsError("no open turn")
            guide = self._guide if "drawing" in self._allowed else None
        if guide is None:
            raise HandsError("drawing not possible in this turn, so answer in words")
        try:
            return guide()
        except Exception:
            raise HandsError("drawing not possible now, so answer in words") from None

    def record(self, kind: str, text: str, background: bool = False) -> str:
        if not isinstance(text, str):
            raise HandsError("text must be a string")
        stripped = text.strip()
        if not stripped:
            raise HandsError("text is empty")
        if len(text) > (MAX_TEXT_CHARS if kind == "replace" else MAX_GOAL):
            raise HandsError("text is too long")
        with self._lock:
            if not self._open:
                raise HandsError("no open turn")
            if kind not in self._allowed:
                raise HandsError("action not allowed in this turn")
            self._action = Action(kind=kind, text=text, background=bool(background))
            return NOW_RESULT if kind in ACTS_NOW else RECORD_RESULT

    def acts_now(self) -> bool:
        """True once Hermes has given Passport something that need not wait for its reply."""
        with self._lock:
            return self._action is not None and self._action.kind in ACTS_NOW

    def close_turn(self, token: int) -> Optional[Action]:
        with self._lock:
            if not self._open or token != self._token:
                return None
            self._open = False
            action = self._action
            self._action = None
            self._allowed = frozenset()
            self._guide = None
            self._selection = ""
            return action


def _tool_defs() -> list:
    return [
        {
            "name": "replace_selection",
            "description": (
                "Replace the text the user had selected when they pressed the "
                "Passport button. Use it when the user asks you to rewrite, fix, "
                "shorten, translate or otherwise change the selected text. Give "
                "either text, the whole new text and nothing else, or changes. Use "
                "changes when most of the text stays as it is: it is much faster. "
                "Passport replaces the text after your reply."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The whole new text"},
                    "changes": {
                        "type": "array",
                        "description": "All made at the same time in the selected text",
                        "items": {
                            "type": "object",
                            "properties": {
                                "find": {
                                    "type": "string",
                                    "description": "Copied exactly, long enough to be there once",
                                },
                                "replace": {"type": "string"},
                                "all": {
                                    "type": "boolean",
                                    "description": "Every place where find is a whole word",
                                },
                            },
                            "required": ["find", "replace"],
                        },
                    },
                },
            },
        },
        {
            "name": "do_on_computer",
            "description": (
                "Carry out a task on the user's Windows PC: open apps, click, "
                "type, or change open Word, Excel or PowerPoint documents. Use it "
                "when the user asks you to do something on their computer rather "
                "than answer. Describe the whole goal in one instruction. "
                "Passport starts the task after your reply and shows its progress."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "background": {"type": "boolean"},
                },
                "required": ["goal"],
            },
        },
        {
            "name": "show_me_how",
            "description": (
                "Show the user, step by step on screen, how to do something in "
                "the app they are looking at. Use it when the user asks how to do "
                "something in an app and wants to be shown. Passport starts the "
                "walkthrough after your reply."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"goal": {"type": "string"}},
                "required": ["goal"],
            },
        },
        {
            "name": "draw_to_explain",
            "description": (
                "Explain something by drawing it on the user's screen while you "
                "talk: a hand-drawn diagram, a chart, a timeline, a molecule, or a "
                "turning 3D model of a machine, a body or a thing, cut open and "
                "labelled part by part. Use it when the user asks you to draw, "
                "sketch or show something in 3D, and when a picture explains how "
                "something works better than words. Call it before you answer, and "
                "then end your answer with only the word OK: Passport opens the "
                "drawing and asks you for it."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"topic": {"type": "string"}},
                "required": ["topic"],
            },
        },
    ]


class _BadRequest(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _rpc_error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _rpc_result(msg_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


class _Handler(BaseHTTPRequestHandler):
    server_version = "PassportMcp/1"

    def log_message(self, format, *args):  # noqa: A002 - silence default logging
        return

    def _send(self, status: int, body: bytes = b"", content_type: str = "application/json") -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"))

    def _check_origin_and_host(self) -> bool:
        port = self.server.server_address[1]
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Origin") is not None:
            self._send(403)
            return False
        host = self.headers.get("Host")
        if host not in allowed_hosts:
            self._send(403)
            return False
        return True

    def _drain(self, length: int) -> None:
        remaining = min(length, MAX_DRAIN) if length > 0 else 0
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def do_GET(self):
        if self.path.split("?")[0] != "/mcp":
            self._send(404)
            return
        if not self._check_origin_and_host():
            return
        self._send(405)

    def do_POST(self):
        # Read the body before any refusal: answering with unread bytes in the
        # socket makes Windows reset the connection before the client sees it.
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (TypeError, ValueError):
            length = -1
        if length < 0 or length > MAX_BODY:
            self._drain(length)
            self._send(413)
            return
        raw = self.rfile.read(length) if length > 0 else b""
        if self.path.split("?")[0] != "/mcp":
            self._send(404)
            return
        if not self._check_origin_and_host():
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(200, _rpc_error(None, -32700, "Parse error"))
            return
        self._dispatch(body)

    def _dispatch(self, body) -> None:
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
            self._send_json(200, _rpc_error(None, -32600, "Invalid Request"))
            return
        method = body.get("method")
        has_id = "id" in body
        msg_id = body.get("id")
        if not has_id:
            self._send(202)
            return
        if method == "initialize":
            self._send_json(200, _rpc_result(msg_id, self._initialize(body)))
        elif method == "ping":
            self._send_json(200, _rpc_result(msg_id, {}))
        elif method == "tools/list":
            self._send_json(200, _rpc_result(msg_id, {"tools": _tool_defs()}))
        elif method == "tools/call":
            self._send_json(200, self._tools_call(msg_id, body))
        else:
            self._send_json(200, _rpc_error(msg_id, -32601, "Method not found"))

    def _initialize(self, body) -> dict:
        params = body.get("params") or {}
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "passport", "version": __version__ or "0"},
        }

    def _tools_call(self, msg_id, body) -> dict:
        params = body.get("params")
        if not isinstance(params, dict):
            return _rpc_error(msg_id, -32602, "Invalid params")
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _rpc_error(msg_id, -32602, "Invalid params")
        hands: Hands = self.server.hands
        try:
            if name == "replace_selection":
                text, changes = args.get("text"), args.get("changes")
                if changes and not text:
                    result = hands.change(changes)
                elif isinstance(text, str):
                    result = hands.record("replace", text)
                else:
                    return _rpc_error(msg_id, -32602, "Invalid params")
            elif name == "do_on_computer":
                goal = args.get("goal")
                if not isinstance(goal, str):
                    return _rpc_error(msg_id, -32602, "Invalid params")
                background = args.get("background", False)
                if not isinstance(background, bool):
                    return _rpc_error(msg_id, -32602, "Invalid params")
                result = hands.record("task", goal, background)
            elif name == "show_me_how":
                goal = args.get("goal")
                if not isinstance(goal, str):
                    return _rpc_error(msg_id, -32602, "Invalid params")
                result = hands.record("walkthrough", goal)
            elif name == "draw_to_explain":
                result = hands.drawing_guide()
            else:
                return _rpc_error(msg_id, -32602, "Unknown tool")
        except HandsError as exc:
            return _rpc_result(
                msg_id,
                {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            )
        return _rpc_result(
            msg_id,
            {
                "content": [{"type": "text", "text": result}],
                "isError": False,
            },
        )


class _Server(ThreadingHTTPServer):
    # Stock HTTPServer sets SO_REUSEADDR, which on Windows lets a second
    # Passport bind the same port instead of failing.
    allow_reuse_address = False
    daemon_threads = True


def _is_address_in_use(exc: OSError) -> bool:
    """True when a bind failed only because another process holds the port."""

    if getattr(exc, "winerror", None) == _WINDOWS_ADDR_IN_USE:
        return True
    return exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1))


class PassportMcpServer:
    def __init__(self, hands: Hands, port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> None:
        self._hands = hands
        self._host = host
        self._requested_port = port
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._lock = threading.Lock()

    def start(
        self,
        *,
        retry_interval: float = BIND_RETRY_INTERVAL,
        retry_seconds: float = BIND_RETRY_SECONDS,
        spare_ports: int = SPARE_PORTS,
    ) -> None:
        """Bind the tools port, retrying while a just-exited copy still holds it.

        Without SO_REUSEADDR the bind fails with address in use until the old
        process releases the port. Retry every ``retry_interval`` for up to
        ``retry_seconds`` so a quick restart keeps Hermes's tools. When another
        program keeps the port, take the next free one: Hermes gets the address
        that ``port`` gives. Raise the first error when none is free, so the
        caller logs one ``mcp_error port``. If ``close`` runs during the retry,
        stop at once and close any late-bound socket.
        """

        deadline = time.monotonic() + retry_seconds
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                httpd = _Server((self._host, self._requested_port), _Handler)
                break
            except OSError as exc:
                if _is_address_in_use(exc) and time.monotonic() < deadline:
                    time.sleep(retry_interval)
                    continue
                httpd = self._bind_spare(spare_ports)
                if httpd is None:
                    raise
                break
        httpd.daemon_threads = True
        httpd.hands = self._hands
        with self._lock:
            if self._closed:
                try:
                    httpd.server_close()
                except Exception:
                    pass
                return
            self._httpd = httpd
            self._thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            self._thread.start()

    def _bind_spare(self, count: int) -> Optional[ThreadingHTTPServer]:
        for port in range(self._requested_port + 1, min(self._requested_port + count, 65535) + 1):
            try:
                return _Server((self._host, port), _Handler)
            except OSError:
                continue
        return None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            httpd = self._httpd
            self._httpd = None
            thread = self._thread
            self._thread = None
        if httpd is None:
            return
        # The server looks for a stop twice a second, or as soon as somebody calls.
        stopping = threading.Thread(target=httpd.shutdown, daemon=True)
        stopping.start()
        while stopping.is_alive():
            try:
                socket.create_connection(httpd.server_address[:2], timeout=0.05).close()
            except OSError:
                pass
            stopping.join(0.005)
        try:
            httpd.server_close()
        except Exception:
            pass
        if thread is not None:
            thread.join(timeout=5)

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self._requested_port
        return self._httpd.server_address[1]


def _tools_url(port: int) -> str:
    """The address Hermes gets.

    It names the tools version: Hermes only connects again, and only then lists
    the tools again, when the address in its settings has changed.
    """

    return f"http://127.0.0.1:{port}/mcp?tools={TOOLS_VERSION}"


def _marker_matches(marker: Path, url: str) -> bool:
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and raw.get("version") == TOOLS_VERSION and raw.get("url") == url


def _write_marker(marker: Path, url: str) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    temp = marker.with_suffix(marker.suffix + ".tmp")
    temp.write_text(json.dumps({"version": TOOLS_VERSION, "url": url}), encoding="utf-8")
    os.replace(temp, marker)


def register_with_hermes(port: int, *, run=subprocess.run, marker: Optional[os.PathLike | str] = None) -> bool:
    url = _tools_url(port)
    marker_path = Path(marker) if marker is not None else app_dir() / "hermes_mcp.json"
    if _marker_matches(marker_path, url):
        return True
    try:
        command = find_hermes_command()
    except Exception:
        return False
    if command is None:
        return False
    argv = list(command)
    if not argv:
        return False
    argv[-1] = "config"
    argv.extend(["set", "mcp_servers.passport.url", url])
    kwargs = {
        "timeout": 60,
        "shell": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        # Register with Hermes Desktop's own home, never a Passport scope home.
        "env": {k: v for k, v in os.environ.items() if k.upper() != "HERMES_HOME"},
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = run(argv, **kwargs)
    except Exception:
        return False
    if getattr(completed, "returncode", 1) != 0:
        return False
    try:
        _write_marker(marker_path, url)
    except OSError:
        return False
    return True
