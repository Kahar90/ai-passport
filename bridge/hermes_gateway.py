"""Local Hermes gateway transport for the opt-in desktop path.

The gateway is a loopback WebSocket that the official Hermes CLI exposes. This
module discovers it with ``hermes gateway attach --json``, verifies the ready
record, opens a single ``ws://127.0.0.1`` connection, resumes one session and
submits one prompt at a time. Errors are opaque: no prompt text, key or
diagnostic detail ever leaves this module.

The public surface is synchronous. ``ask`` blocks the caller; callers that must
not block run it on their own thread. ``warm``, ``cancel`` and ``close`` never
block on the network.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from bridge.doing import doing
from bridge.hermes_command import find_hermes_command
from bridge.hermes_target import PASSPORT_CHAT

# A dropped loopback socket is handled quietly; never let the websockets
# library print its own tracebacks to stdout/stderr.
logging.getLogger("websockets").setLevel(logging.CRITICAL)

CREATE_NO_WINDOW = 0x08000000

PROTOCOL = "hermes-gateway-v1"
TICKET_PROTOCOL_PREFIX = "hermes-gateway-ticket."
RUNTIME_PROTOCOL = 1
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_SESSIONS = 64
DISCOVERY_TIMEOUT = 30.0
CONNECT_TIMEOUT = 15.0
# A question waits while Hermes starts: this many tries, unless one fails so fast
# that Hermes isn't starting at all. After STARTING_AFTER the user is told.
START_TRIES = 2
FAST_FAILURE = 5.0
STARTING_AFTER = 1.5
# How long ``gateway attach --recover`` may spend starting Hermes's gateway.
# It stays under DISCOVERY_TIMEOUT, which bounds the whole attach call.
START_TIMEOUT = 25
# No keepalive pings: Hermes's own local relay connects with ping_interval=None
# and ping_timeout=None because its event loop stalls during heavy work. The
# connection is loopback, so a dead gateway shows up as a closed socket.
RESUME_TIMEOUT = 20.0
SUBMIT_TIMEOUT = 20.0
PING_TIMEOUT = 3.0
# A chat made ahead has the model that was set in Hermes then.
SPARE_CHAT_SECONDS = 600.0
# A turn may run for minutes while Hermes works, so the wait ends only when
# Hermes goes quiet for TURN_IDLE_TIMEOUT, or after TURN_MAX_TIMEOUT in all.
TURN_IDLE_TIMEOUT = 120.0
TURN_MAX_TIMEOUT = 1200.0
# How long a cancelled turn may take to end by itself before its socket is dropped.
CANCEL_GRACE = 2.0
# How long Hermes may go on with an answer that nobody waits for any more.
REST_SECONDS = 5.0

# Provider env vars that must not leak into the discovery subprocess.
_STRIP_PREFIXES = ("HERMES_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_")
_STRIP_EXCEPT = {"DEEPSEEK_API_KEY"}


class GatewayError(RuntimeError):
    """Opaque gateway failure. Never carries prompt text or secrets."""


class GatewayCancelled(GatewayError):
    """The active turn was cancelled or interrupted."""

    cancelled = True


class GatewayRejected(GatewayError):
    """The gateway answered a request with a JSON-RPC error."""


class _GatewayDisconnected(GatewayError):
    """The loopback socket closed. Retried once with a fresh connection."""


class _ResumeRejected(GatewayRejected):
    """The gateway rejected a ``session.resume`` (the session is gone)."""


class _ChatClosed(GatewayError):
    """A chat that was open is not any more. Hermes did not take the question."""


_NOT_TEXT = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_reply(text: str) -> str:
    """One broken letter or terminal color code must not cost the whole answer."""

    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return _NOT_TEXT.sub("", text)


def _sanitized_env(base: Dict[str, str]) -> Dict[str, str]:
    """Drop provider keys and PyInstaller bootstrap vars from the child env."""

    cleaned: Dict[str, str] = {}
    for key, value in base.items():
        if key in _STRIP_EXCEPT:
            cleaned[key] = value
            continue
        if key.startswith("_PYI"):
            continue
        if any(key.startswith(prefix) for prefix in _STRIP_PREFIXES):
            continue
        cleaned[key] = value
    return cleaned


def _gateway_command(configured: Optional[str] = None) -> List[str]:
    """The argv that attaches to the user's Hermes gateway.

    ``find_hermes_command`` returns ``[... , "acp"]``; the attach form reuses
    the same launcher or package venv. ``--recover`` makes Hermes start its
    gateway, or replace a stopped one, when none is ready, so Passport never
    depends on Hermes Desktop being open.
    """

    command = find_hermes_command(configured)
    if not command:
        raise GatewayError("gateway unavailable")
    if command[-1] == "acp":
        command = command[:-1]
    return command + [
        "gateway", "attach", "--json", "--recover", "--timeout", str(START_TIMEOUT)
    ]


def _default_profile_id() -> Optional[str]:
    """The absolute ``%LOCALAPPDATA%/hermes`` default profile on this PC."""

    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        return None
    try:
        return os.path.normcase(os.path.abspath(os.path.join(local, "hermes")))
    except (OSError, ValueError):
        return None


def _same_path(left: str, right: str) -> bool:
    try:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
            os.path.abspath(right)
        )
    except (OSError, ValueError):
        return False


def _parse_ready(raw: str) -> Dict[str, Any]:
    """Parse and validate the ``gateway attach --json`` ready record.

    The record must describe the local default-profile endpoint on
    ``ws://127.0.0.1``, its client and gateway code identities must agree, and
    it must carry the session ticket subprotocol. Anything else fails closed.
    """

    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        raise GatewayError("gateway not ready")
    try:
        record = json.loads(text)
    except ValueError:
        raise GatewayError("gateway not ready")
    if not isinstance(record, dict) or record.get("state") != "ready":
        raise GatewayError("gateway not ready")

    expected_profile = _default_profile_id()
    if expected_profile is None:
        raise GatewayError("gateway not ready")

    endpoint = record.get("endpoint")
    if not isinstance(endpoint, dict):
        raise GatewayError("gateway not ready")

    profile_id = endpoint.get("profile_id")
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise GatewayError("gateway not ready")
    if not os.path.isabs(profile_id) or not _same_path(profile_id, expected_profile):
        raise GatewayError("gateway not ready")

    runtime_protocol = endpoint.get("runtime_protocol")
    if (
        isinstance(runtime_protocol, bool)
        or not isinstance(runtime_protocol, int)
        or runtime_protocol != RUNTIME_PROTOCOL
    ):
        raise GatewayError("gateway not ready")

    client_sha = record.get("client_code_sha")
    endpoint_sha = endpoint.get("code_sha")
    if (
        not isinstance(client_sha, str)
        or not client_sha.strip()
        or not isinstance(endpoint_sha, str)
        or client_sha != endpoint_sha
    ):
        raise GatewayError("gateway not ready")

    if record.get("protocol") != PROTOCOL:
        raise GatewayError("gateway not ready")

    origin = endpoint.get("api_origin")
    if not isinstance(origin, str):
        raise GatewayError("gateway not ready")
    try:
        parsed_origin = urlsplit(origin)
        port = parsed_origin.port
    except ValueError:
        raise GatewayError("gateway not ready")
    if (
        parsed_origin.scheme != "http"
        or parsed_origin.hostname != "127.0.0.1"
        or parsed_origin.path not in ("", "/")
        or parsed_origin.query
        or parsed_origin.fragment
        or port is None
        or port <= 0
        or port > 65535
    ):
        raise GatewayError("gateway not ready")

    expected_url = f"ws://127.0.0.1:{port}/api/ws"
    if record.get("url") != expected_url:
        raise GatewayError("gateway not ready")

    protocols = record.get("protocols")
    if (
        not isinstance(protocols, list)
        or not all(isinstance(item, str) and item for item in protocols)
        or protocols.count(PROTOCOL) != 1
    ):
        raise GatewayError("gateway not ready")
    tickets = [item for item in protocols if item.startswith(TICKET_PROTOCOL_PREFIX)]
    if len(tickets) != 1 or len(tickets[0]) <= len(TICKET_PROTOCOL_PREFIX):
        raise GatewayError("gateway not ready")
    ticket = record.get("ticket")
    if (
        not isinstance(ticket, str)
        or not ticket.strip()
        or tickets[0] != TICKET_PROTOCOL_PREFIX + ticket
    ):
        raise GatewayError("gateway not ready")

    return {
        "url": expected_url,
        "protocols": list(protocols),
        "profile_id": profile_id,
    }


def _model_of(session: Dict[str, Any]) -> Optional[str]:
    info = session.get("info")
    model = info.get("model") if isinstance(info, dict) else None
    return model if isinstance(model, str) and model.strip() else None


class _Connection:
    """One warm loopback WebSocket and the chats that are open on it."""

    def __init__(self, url: str, protocols: List[str], ws: Any) -> None:
        self.url = url
        self.protocols = protocols
        self.ws = ws
        # The chats that are open here, with their models. A question for one of
        # them needs no reopening, which takes Hermes half a second.
        self.chats: Dict[str, Optional[str]] = {}
        self._busy: set = set()  # chats in which a question runs, or messages were lost
        self._next_id = 0
        self._id_lock = threading.Lock()

    def next_id(self) -> int:
        with self._id_lock:
            self._next_id += 1
            return self._next_id

    def send(self, message: Dict[str, Any]) -> None:
        try:
            self.ws.send(json.dumps(message, ensure_ascii=False))
        except Exception:
            raise _GatewayDisconnected("gateway disconnected")

    def recv(self, deadline: float) -> Dict[str, Any]:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GatewayError("gateway timeout")
            try:
                raw = self.ws.recv(timeout=remaining)
            except TimeoutError:
                raise GatewayError("gateway timeout")
            except Exception:
                raise _GatewayDisconnected("gateway disconnected")
            if isinstance(raw, bytes):
                if len(raw) > MAX_MESSAGE_BYTES:
                    raise GatewayError("gateway message too large")
                try:
                    raw = raw.decode("utf-8", "replace")
                except Exception:
                    raise _GatewayDisconnected("gateway disconnected")
            if not isinstance(raw, str):
                continue
            if len(raw) > MAX_MESSAGE_BYTES:
                raise GatewayError("gateway message too large")
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if isinstance(message, dict):
                self._note(message)
                return message

    def _note(self, message: Dict[str, Any]) -> None:
        """Keep what Hermes tells about the chats, also about questions of other programs."""

        params = message.get("params")
        if message.get("method") != "event" or not isinstance(params, dict):
            return
        chat, payload = params.get("session_id"), params.get("payload")
        if chat not in self.chats:
            return
        if params.get("type") == "session.replay_gap":
            self._busy.add(chat)
        elif params.get("type") == "session.info" and isinstance(payload, dict):
            self.chats[chat] = _model_of({"info": payload}) or self.chats[chat]
            if payload.get("running") or payload.get("pending"):
                self._busy.add(chat)
            elif "running" in payload:
                self._busy.discard(chat)

    def request(
        self,
        method: str,
        params: Dict[str, Any],
        *,
        timeout: float,
    ) -> Dict[str, Any]:
        req_id = self.next_id()
        self.send(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + timeout
        while True:
            message = self.recv(deadline)
            if message.get("id") != req_id:
                continue
            if "error" in message:
                raise GatewayRejected("gateway error")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def idle(self, session_id: str) -> bool:
        """Whether Hermes is there and the chat, open on this connection, does nothing.

        Reads what came in since the last answer. Hermes sends the answer to a
        ping after everything that it sent before.
        """

        try:
            pong = self.ws.ping()
        except Exception:
            raise _GatewayDisconnected("gateway disconnected")
        end = time.monotonic() + PING_TIMEOUT
        while True:
            answered = pong.wait(0.02)
            while True:
                try:
                    self.recv(time.monotonic() + 0.001)
                except _GatewayDisconnected:
                    raise
                except GatewayError:
                    break
            if answered:
                return session_id not in self._busy
            if time.monotonic() > end:
                return False

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _is_open(conn: _Connection) -> bool:
    state = getattr(conn.ws, "state", None)
    return state is None or getattr(state, "name", state) == "OPEN" or state == 1


def _hermes_settings() -> Any:
    """Changes when the user changes a setting in Hermes, for example the model."""
    try:
        found = os.stat(os.path.join(_default_profile_id() or "", "config.yaml"))
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


@dataclass(frozen=True)
class _Spare:
    """A new chat, made while the user still types or talks."""

    conn: _Connection
    session_id: str
    stored_id: str
    settings: Any
    made: float


class DesktopGateway:
    """Synchronous, single-inflight client for the local Hermes gateway."""

    def __init__(
        self,
        configured: Optional[str] = None,
        chat_path: Optional[os.PathLike | str] = None,
    ) -> None:
        self._configured = configured
        self._chat_path = os.fspath(chat_path) if chat_path is not None else None
        self._last_chat: Dict[str, Any] = {}
        self._unsaved_chat: Optional[Dict[str, Any]] = None  # the file could not be written
        self._lock = threading.Lock()
        self._conn: Optional[_Connection] = None
        self._inflight = False
        self._turn = 0
        self._cancelled_turn = 0
        self._closed = False
        self._active_session: Optional[str] = None
        self._active_generation: Optional[Any] = None
        self._stop_id: Optional[int] = None
        self._active_admission: Optional[str] = None  # Hermes's name for our running question
        self._warm_thread: Optional[threading.Thread] = None
        self._talking = threading.Lock()  # held by the one who reads the connection
        # Reads the rest of an answer that was enough before it ended.
        self._rest: Optional[Callable[[], Any]] = None
        self._spare: Optional[_Spare] = None
        self._spare_wanted = False
        # Set when Hermes could not reload its tools as Passport started; the
        # next turn asks again.
        self._tools_reload_pending = False

    def ready(self) -> bool:
        """True only while an open connection is held. Never blocks or starts."""

        with self._lock:
            if self._closed:
                return False
            conn = self._conn
        return conn is not None and _is_open(conn)

    # -- lifecycle ---------------------------------------------------------

    def _discover(self) -> Dict[str, Any]:
        command = _gateway_command(self._configured)
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "env": _sanitized_env(dict(os.environ)),
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": DISCOVERY_TIMEOUT,
            "check": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            completed = subprocess.run(list(command), **kwargs)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise GatewayError("gateway unavailable")
        if getattr(completed, "returncode", 1) != 0:
            raise GatewayError("gateway unavailable")
        raw = getattr(completed, "stdout", "") or ""
        return _parse_ready(raw)

    def _open(self) -> _Connection:
        ready = self._discover()
        try:
            from websockets.sync.client import connect
        except Exception:
            raise GatewayError("gateway unavailable")
        try:
            ws = connect(
                ready["url"],
                subprotocols=ready["protocols"],
                proxy=None,
                origin=None,
                open_timeout=CONNECT_TIMEOUT,
                ping_interval=None,
                ping_timeout=None,
                close_timeout=2,
                max_size=MAX_MESSAGE_BYTES,
                compression=None,
            )
        except Exception:
            raise GatewayError("gateway unavailable")
        negotiated = getattr(ws, "subprotocol", None)
        if negotiated != PROTOCOL:
            try:
                ws.close()
            except Exception:
                pass
            raise GatewayError("gateway unavailable")
        return _Connection(ready["url"], ready["protocols"], ws)

    def _ensure_connection(
        self, on_state: Optional[Callable[[str], None]] = None
    ) -> _Connection:
        """The open connection, or a new one once Hermes has started.

        The work goes on in the background, so a cancelled question lets go at once
        and Hermes goes on starting for the next one.
        """

        began, told = time.monotonic(), False
        for _ in range(START_TRIES):
            try_began = time.monotonic()
            thread, joined = self._start_connecting()
            while True:
                running = thread is not None and thread.is_alive()
                with self._lock:
                    if self._closed:
                        raise GatewayError("gateway closed")
                    conn = self._conn
                    cancelled = self._inflight and self._cancelled_turn == self._turn
                if cancelled:
                    raise GatewayCancelled("gateway cancelled")
                if conn is not None and _is_open(conn):
                    if told and on_state is not None:
                        on_state("working")
                    return conn
                if not running:
                    break
                if not told and time.monotonic() - began > STARTING_AFTER:
                    told = True
                    if on_state is not None:
                        on_state("starting")
                thread.join(0.05)
            # One that connected and dropped at once is worth another try.
            if conn is None and not joined and time.monotonic() - try_began < FAST_FAILURE:
                break
        raise GatewayError("gateway unavailable")

    def warm(self) -> None:
        """Best-effort, non-blocking: open the connection on a daemon thread.

        A connection that has closed counts as none, so a dropped connection
        is replaced instead of blocking every later warm.
        """

        self._start_connecting()

    def prepare(self) -> None:
        """The user is about to ask: connect, and have a new chat ready. Never waits.

        Hermes hides a chat with nothing in it, and removes it later.
        """

        with self._lock:
            if self._closed or self._spare_wanted:
                return
            self._spare_wanted = True
        threading.Thread(target=self._prepare_run, name="hermes-gateway-prepare", daemon=True).start()

    def _prepare_run(self) -> None:
        try:
            thread, _ = self._start_connecting()
            if thread is not None:
                thread.join()
            with self._talking:
                with self._lock:
                    conn = self._conn
                    if self._closed or self._inflight or conn is None or not _is_open(conn):
                        return
                if self._good_spare(conn) is None:
                    try:
                        self._spare = self._new_chat(conn, uuid.uuid4().hex)
                    except GatewayError:
                        self._drop_connection(conn)
        finally:
            with self._lock:
                self._spare_wanted = False

    def _good_spare(self, conn: _Connection) -> Optional[_Spare]:
        spare = self._spare
        if (
            spare is None
            or spare.conn is not conn
            or time.monotonic() - spare.made > SPARE_CHAT_SECONDS
            or spare.settings != _hermes_settings()
        ):
            return None
        return spare

    def _new_chat(self, conn: _Connection, request_id: str) -> _Spare:
        settings = _hermes_settings()
        # No title: a titled create reopens the chat already holding that title.
        # Hermes names the chat after its first turn.
        result = conn.request("session.create", {"request_id": request_id}, timeout=RESUME_TIMEOUT)
        session_id, stored_id = result.get("session_id"), result.get("stored_session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise GatewayError("session create failed")
        if not isinstance(stored_id, str) or not stored_id.strip():
            raise GatewayError("session create failed")
        conn.chats[session_id] = _model_of(result)
        return _Spare(conn, session_id, stored_id, settings, time.monotonic())

    def _start_connecting(self) -> Tuple[Optional[threading.Thread], bool]:
        """The thread that connects, and whether it was at it already."""

        stale: Optional[_Connection] = None
        with self._lock:
            if self._closed:
                return None, False
            if self._conn is not None:
                if _is_open(self._conn):
                    return None, False
                stale, self._conn = self._conn, None
            if self._warm_thread is not None and self._warm_thread.is_alive():
                return self._warm_thread, True
            thread = threading.Thread(
                target=self._warm_run, name="hermes-gateway-warm", daemon=True
            )
            self._warm_thread = thread
            thread.start()
        if stale is not None:
            stale.close()
        return thread, False

    def _warm_run(self) -> None:
        try:
            conn = self._open()
        except Exception:
            return
        with self._lock:
            if self._closed or self._conn is not None:
                conn.close()
                return
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            self._closed = True
            conn = self._conn
            self._conn = None
        if conn is not None:
            conn.close()

    # -- ask ---------------------------------------------------------------

    def ask(
        self,
        session_id: str,
        text: str,
        on_chunk: Optional[Callable[[str], None]] = None,
        on_state: Optional[Callable[[str], None]] = None,
        images: Sequence[Any] = (),
        new_chat: bool = False,
        hidden: str = "",
        note: str = "",
        then: Optional[Callable[[str], Any]] = None,
        then_text: str = "",
        enough: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Resume a session, submit one prompt, and return the reply text.

        ``note`` and ``hidden`` are more for the model, which the chat does not
        show. With ``hidden``, Hermes answers without thinking first. ``then`` gets the reply and may
        return the hidden part of one more prompt, ``then_text``, whose reply is
        returned instead. It may also return both, as ``(text, hidden)``. ``enough`` is asked after each event: once it is true, the
        reply so far is returned and the rest is read in the background.

        ``images`` is a sequence of ``bridge.ask.AskImage``; each is attached
        before the prompt is submitted. ``new_chat`` applies only to
        ``PASSPORT_CHAT``: it starts a fresh Passport chat instead of resuming
        the current one. Raises ``GatewayError`` for invalid
        input, a busy client, a failed resume, a failed or cancelled turn, a
        disconnect or a timeout. Never starts a new session and never resubmits.
        """

        if not isinstance(session_id, str) or not session_id.strip():
            raise GatewayError("invalid session")
        if not isinstance(text, str) or not text.strip():
            raise GatewayError("invalid prompt")
        if len(session_id) > 512:
            raise GatewayError("invalid session")
        image_list = list(images or ())

        with self._lock:
            if self._closed:
                raise GatewayError("gateway closed")
            if self._inflight:
                raise GatewayError("gateway busy")
            self._inflight = True
            self._turn += 1
            turn = self._turn
            self._active_session = session_id
            self._active_generation = None
        talking = False
        try:
            while not talking:  # a new chat may be on its way: it is the one we need
                talking = self._talking.acquire(timeout=0.05)
                if self._cancelled_turn == turn:
                    raise GatewayCancelled("gateway cancelled")
            if session_id == PASSPORT_CHAT:
                reply = self._ask_passport(
                    text, on_chunk, on_state, image_list, new_chat=new_chat, hidden=hidden,
                    note=note, enough=enough,
                )
            else:
                reply = self._ask_locked(
                    session_id, text, on_chunk, on_state, image_list, hidden, note, enough
                )
            more = then(reply) if then is not None and self._rest is None else ""
            if not more:
                return reply
            if isinstance(more, tuple):
                then_text, more = more
            with self._lock:
                conn, chat = self._conn, self._active_session
                self._active_generation = None
            if conn is None or chat is None:
                raise GatewayError("connection lost")
            return self._submit_and_wait(
                conn, chat, then_text, on_chunk, on_state, [], more
            )
        except GatewayError as exc:
            if self._cancelled_turn == turn and not isinstance(exc, GatewayCancelled):
                raise GatewayCancelled("gateway cancelled") from exc
            raise
        finally:
            with self._lock:
                self._inflight = False
                self._active_session = None
                self._active_generation = None
                self._active_admission = None
            rest, self._rest = self._rest, None
            if rest is not None:
                threading.Thread(
                    target=self._read_rest, args=(rest,), name="hermes-gateway-rest", daemon=True
                ).start()
            elif talking:
                self._talking.release()

    def _read_rest(self, rest: Callable[[], Any]) -> None:
        """Let Hermes end its answer in peace. The next question waits for that."""

        try:
            rest()
        except GatewayError:
            pass
        finally:
            self._talking.release()

    def reload_tools(self) -> bool:
        """Ask a running Hermes to connect to its tool servers again.

        Uses a connection of its own, so a question asked meanwhile is not held
        up. Blocks for some seconds and never raises.
        """

        conn = None
        try:
            conn = self._open()
            conn.request("reload.mcp", {"confirm": True}, timeout=RESUME_TIMEOUT)
            return True
        except Exception:
            return False
        finally:
            if conn is not None:
                conn.close()

    def reload_tools_on_next_turn(self) -> None:
        """Ask Hermes to reload its tools before the next prompt is sent."""

        self._tools_reload_pending = True

    def _ask_passport(
        self,
        text: str,
        on_chunk: Optional[Callable[[str], None]],
        on_state: Optional[Callable[[str], None]],
        images: List[Any],
        *,
        new_chat: bool = False,
        hidden: str = "",
        note: str = "",
        enough: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Ask the current Passport chat, or start a new one.

        Each Passport conversation gets its own Hermes chat: ``new_chat`` starts
        one, and follow-ups resume the stored id like any other session. If the
        gateway rejects that resume (the chat was deleted), or there is no
        stored id, a chat is created and the prompt is submitted without a
        resume. A busy chat or a dropped connection raises instead, so a hiccup
        never forks a conversation into a second chat.
        """

        if new_chat:
            conn = self._conn
            spare = self._good_spare(conn) if conn is not None else None
            self._spare = None
            if spare is not None:
                try:
                    if conn.idle(spare.session_id):
                        return self._ask_new(
                            spare, text, on_chunk, on_state, images, hidden, note, enough, ahead=True
                        )
                except _GatewayDisconnected:
                    self._drop_connection(conn)
                except _ChatClosed:
                    pass
            # A new request id, so the gateway mints a new chat rather than
            # answering a retry of the previous create.
            self._write_chat_state({"version": 1, "pending": uuid.uuid4().hex})
            return self._create_and_ask(text, on_chunk, on_state, images, hidden, note, enough)
        stored = self._read_chat_state().get("session")
        if isinstance(stored, str) and stored and stored != PASSPORT_CHAT:
            try:
                return self._ask_locked(
                    stored, text, on_chunk, on_state, images, hidden, note, enough
                )
            except _ResumeRejected:
                pass
        return self._create_and_ask(text, on_chunk, on_state, images, hidden, note, enough)

    def _create_and_ask(
        self,
        text: str,
        on_chunk: Optional[Callable[[str], None]],
        on_state: Optional[Callable[[str], None]],
        images: List[Any],
        hidden: str = "",
        note: str = "",
        enough: Optional[Callable[[], bool]] = None,
    ) -> str:
        state = self._read_chat_state()
        pending = state.get("pending")
        if not isinstance(pending, str) or not pending:
            pending = uuid.uuid4().hex
            self._write_chat_state({"version": 1, "pending": pending})

        conn = self._ensure_connection(on_state)
        try:
            try:
                chat = self._new_chat(conn, pending)
            except _GatewayDisconnected:
                # Before the prompt is submitted, so a closed idle socket is
                # safe to retry once. The request_id makes the create idempotent.
                self._drop_connection(conn)
                conn = self._ensure_connection(on_state)
                chat = self._new_chat(conn, pending)
        except GatewayError:
            self._drop_connection(conn)
            raise
        return self._ask_new(chat, text, on_chunk, on_state, images, hidden, note, enough)

    def _ask_new(
        self,
        chat: _Spare,
        text: str,
        on_chunk: Optional[Callable[[str], None]],
        on_state: Optional[Callable[[str], None]],
        images: List[Any],
        hidden: str,
        note: str,
        enough: Optional[Callable[[], bool]] = None,
        ahead: bool = False,
    ) -> str:
        with self._lock:
            self._active_session = chat.session_id
            self._active_generation = None
        # Keep the chat from now on, even if this first turn fails: the next
        # ask resumes it instead of creating another one.
        self._write_chat_state({"version": 1, "session": chat.stored_id})
        return self._submit_and_wait(
            chat.conn, chat.session_id, text, on_chunk, on_state, images, hidden, note, ahead, enough
        )

    def _chat_file(self) -> Path:
        if self._chat_path is not None:
            return Path(self._chat_path)
        from bridge import config as _config

        return _config.app_dir() / "hermes_chat.json"

    def _read_chat_state(self) -> Dict[str, Any]:
        if self._unsaved_chat is not None:
            return self._unsaved_chat
        try:
            raw = self._chat_file().read_text(encoding="utf-8")
        except PermissionError:
            # Another program holds the file for a moment. Without this, a
            # follow-up would start a new chat that knows nothing of this one.
            return self._last_chat
        except (OSError, ValueError):
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict) or data.get("version") != 1:
            return {}
        return data

    def _write_chat_state(self, record: Dict[str, Any]) -> None:
        path = self._chat_file()
        self._last_chat = self._unsaved_chat = record
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=".chat-", suffix=".tmp", dir=str(path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(record, handle)
                os.replace(temp_name, path)
            except BaseException:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
            self._unsaved_chat = None
        except OSError:
            pass

    def _ask_locked(
        self,
        session_id: str,
        text: str,
        on_chunk: Optional[Callable[[str], None]],
        on_state: Optional[Callable[[str], None]],
        images: List[Any],
        hidden: str = "",
        note: str = "",
        enough: Optional[Callable[[], bool]] = None,
    ) -> str:
        conn = self._ensure_connection(on_state)

        # A chat that is still open on this connection needs no resume.
        if session_id in conn.chats:
            try:
                if conn.idle(session_id):
                    return self._submit_and_wait(
                        conn, session_id, text, on_chunk, on_state, images, hidden, note, True, enough
                    )
            except _GatewayDisconnected:
                self._drop_connection(conn)
            except _ChatClosed:
                pass
            conn = self._ensure_connection(on_state)

        # Resume the exact session; never silently create a new one. The resume
        # runs before the prompt is submitted, so a closed idle socket here is
        # safe to retry once with a fresh connection. A drop after submit is not
        # retried (that would run the same turn twice).
        try:
            try:
                result = conn.request(
                    "session.resume", {"session_id": session_id}, timeout=RESUME_TIMEOUT
                )
            except _GatewayDisconnected:
                self._drop_connection(conn)
                conn = self._ensure_connection(on_state)
                result = conn.request(
                    "session.resume", {"session_id": session_id}, timeout=RESUME_TIMEOUT
                )
        except GatewayRejected:
            self._drop_connection(conn)
            raise _ResumeRejected("session resume rejected")
        except GatewayError:
            self._drop_connection(conn)
            raise
        resumed = result.get("session_id")
        if not isinstance(resumed, str) or resumed != session_id:
            self._drop_connection(conn)
            raise GatewayError("session resume mismatch")
        if result.get("running") is True or result.get("pending"):
            raise GatewayError("session busy")
        generation = result.get("execution_generation")
        with self._lock:
            self._active_session = session_id
            self._active_generation = generation
        conn.chats[session_id] = _model_of(result)
        conn._busy.discard(session_id)

        return self._submit_and_wait(
            conn, session_id, text, on_chunk, on_state, images, hidden, note, False, enough
        )

    def _submit_and_wait(
        self,
        conn: _Connection,
        session_id: str,
        text: str,
        on_chunk: Optional[Callable[[str], None]],
        on_state: Optional[Callable[[str], None]],
        images: List[Any],
        hidden: str = "",
        note: str = "",
        ahead: bool = False,
        enough: Optional[Callable[[], bool]] = None,
    ) -> str:
        """``ahead``: the chat was opened before this question. When Hermes has closed it
        since, ``_ChatClosed`` tells that it did not take the question."""

        if self._cancelled_turn == self._turn:
            # Cancelled while the connection was still coming up.
            raise GatewayCancelled("gateway cancelled")
        with self._lock:
            self._active_session = session_id  # what cancel() stops, and what ``then`` goes on in
            self._active_admission = None
        submit_id = conn.next_id()
        whole = "\n\n".join(part for part in (text, note, hidden) if part)
        extras: Dict[str, Any] = {}
        if whole != text:
            extras["api_text"] = whole
            model = conn.chats.get(session_id)
            if hidden and model:
                # A level for this prompt only. Changing the level of the chat
                # during a turn would apply to the turn after it.
                extras["model_override"] = {"model": model, "reasoning": "none"}

        def submit() -> None:
            params = {
                "session_id": session_id,
                "submission_id": uuid.uuid4().hex,
                "text": text if extras else whole,
                **extras,
            }
            conn.send(
                {"jsonrpc": "2.0", "id": submit_id, "method": "prompt.submit", "params": params}
            )

        try:
            if self._tools_reload_pending:
                # Sent ahead of the prompt without waiting: its reply is
                # skipped like any answer that is not the submit receipt.
                self._tools_reload_pending = False
                conn.send(
                    {
                        "jsonrpc": "2.0",
                        "id": conn.next_id(),
                        "method": "reload.mcp",
                        "params": {"session_id": session_id, "confirm": True},
                    }
                )
            for image in images:
                conn.request(
                    "image.attach_bytes",
                    {
                        "session_id": session_id,
                        "content_base64": base64.b64encode(image.data).decode("ascii"),
                        "ext": "png" if image.mime == "image/png" else "jpg",
                    },
                    timeout=RESUME_TIMEOUT,
                )
        except GatewayError as exc:
            self._drop_connection(conn)
            if ahead and isinstance(exc, GatewayRejected):
                raise _ChatClosed("chat closed")
            raise
        try:
            submit()
        except GatewayError:
            self._drop_connection(conn)
            raise

        started = time.monotonic()
        deadline = started + TURN_IDLE_TIMEOUT
        last = started + TURN_MAX_TIMEOUT
        admission_id: Optional[str] = None
        submit_received = False
        waiting = False  # for the user to approve something in Hermes Desktop
        chunks: List[str] = []
        early: List[Dict[str, Any]] = []

        def wait_for_user() -> None:
            nonlocal waiting
            waiting = True
            if on_state is not None:
                on_state("waiting")

        half = ""  # an emoji can arrive in two pieces

        def handle_event(params: Dict[str, Any]) -> Optional[str]:
            nonlocal waiting, half
            event_type = params.get("type")
            payload = params.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            if event_type == "message.delta":
                waiting = False
                delta = payload.get("text")
                if isinstance(delta, str) and delta:
                    delta, half = half + delta, ""
                    if "\ud800" <= delta[-1] <= "\udbff":
                        delta, half = delta[:-1], delta[-1]
                    delta = clean_reply(delta)
                    if not delta:
                        return None
                    chunks.append(delta)
                    if on_chunk is not None:
                        on_chunk(delta)
                return None
            if event_type in (
                "approval.request",
                "clarify.request",
                "tool.needs_approval",
                "tool.approval_required",
                "approval.needed",
            ):
                wait_for_user()
                return None
            if event_type in (
                "tool.generating",
                "tool.start",
                "tool.progress",
                "tool.complete",
                "tool.call",
                "tool.started",
                "tool.running",
                "tool.use",
                "agent.step",
            ):
                waiting = False
                if on_state is not None:
                    step = ""
                    if event_type == "tool.start":
                        step = clean_reply(doing(payload.get("name"), payload.get("args")))
                    if step:
                        on_state("working", step)
                    else:
                        on_state("working")
                return None
            if event_type in ("message.complete", "turn.complete"):
                status = payload.get("status")
                outcome = payload.get("outcome")
                if status in ("error", "failed") or outcome == "error":
                    raise GatewayError("gateway error")
                if status in ("interrupted", "cancelled") or outcome == "cancelled":
                    raise GatewayCancelled("gateway cancelled")
                final = payload.get("text")
                if not isinstance(final, str):
                    final = payload.get("content")
                if isinstance(final, str):
                    if final == "" and chunks:
                        return "".join(chunks)
                    return clean_reply(final)
                return "".join(chunks)
            if event_type in ("error", "turn.error", "message.error", "session.replay_gap"):
                raise GatewayError("gateway error")
            if event_type in ("cancel", "turn.cancelled", "message.cancelled"):
                raise GatewayCancelled("gateway cancelled")
            return None

        def process_event(params: Dict[str, Any]) -> Optional[str]:
            event_admission = params.get("admission_id")
            payload = params.get("payload")
            if not event_admission and isinstance(payload, dict):
                event_admission = payload.get("admission_id")
            if admission_id is not None and event_admission and event_admission != admission_id:
                return None
            event_generation = params.get("execution_generation")
            if event_generation is not None:  # the one at resume was of the turn before
                with self._lock:
                    self._active_generation = event_generation
            return handle_event(params)

        def read(enough: Optional[Callable[[], bool]]) -> str:
            nonlocal admission_id, submit_received, submit_id, deadline
            try:
                while True:
                    # A person may take minutes to answer, so only the overall limit counts then.
                    message = conn.recv(last if waiting else deadline)
                    deadline = min(time.monotonic() + TURN_IDLE_TIMEOUT, last)
                    method = message.get("method")
                    if method != "event":
                        if message.get("id") == self._stop_id and "error" in message:
                            self._interrupt(conn, session_id)
                            continue
                        if message.get("id") == submit_id and (
                            "result" in message or "error" in message
                        ):
                            if "error" in message:
                                if ahead:
                                    raise _ChatClosed("chat closed")
                                if extras:  # a Hermes that does not know them took nothing in
                                    extras.clear()
                                    submit_id = conn.next_id()
                                    submit()
                                    continue
                                raise GatewayError("gateway error")
                            receipt = message.get("result")
                            if not isinstance(receipt, dict):
                                raise GatewayError("gateway error")
                            if receipt.get("voice_stopped") is True:
                                raise GatewayError("gateway error")
                            admission = receipt.get("admission_id")
                            if not isinstance(admission, str) or not admission:
                                raise GatewayError("gateway error")
                            receipt_status = receipt.get("status")
                            if receipt_status in ("unknown", "terminal"):
                                raise GatewayError("gateway error")
                            admission_id = admission
                            receipt_generation = receipt.get("execution_generation")
                            if receipt_generation is not None:
                                with self._lock:
                                    self._active_generation = receipt_generation
                            with self._lock:
                                self._active_admission = admission
                                late = self._cancelled_turn == self._turn
                            if late:  # Stop was pressed before Hermes had named the question
                                self._stop_turn(conn, session_id)
                            submit_received = True
                            for early_params in early:
                                final = process_event(early_params)
                                if final is not None:
                                    return final
                            early.clear()
                            continue
                        if method and message.get("id") is not None:
                            # A server-initiated request needs the desktop user's
                            # approval or answer; never approve it here.
                            wait_for_user()
                        continue
                    params = message.get("params")
                    if not isinstance(params, dict):
                        continue
                    if params.get("session_id") != session_id:
                        continue
                    if not submit_received:
                        early.append(params)
                        continue
                    final = process_event(params)
                    if final is not None:
                        return final
                    if enough is not None and enough():
                        self._rest = rest
                        return "".join(chunks)
            except GatewayError as exc:
                if isinstance(exc, GatewayCancelled):
                    raise  # Hermes itself says that it stopped: the connection is fine
                if submit_received:
                    # Stop the turn we gave up on, so the chat is not left busy
                    # (for example waiting on an approval nobody can see).
                    self._stop_turn(conn, session_id, admission_id)
                self._drop_connection(conn)
                if submit_received and str(exc) == "gateway timeout":
                    # Hermes took the question and went quiet; it is not offline.
                    raise GatewayError("turn went quiet") from exc
                if isinstance(exc, _GatewayDisconnected):
                    # Hermes quit or restarted halfway through the answer.
                    raise GatewayError("connection lost") from exc
                raise

        def rest() -> str:
            nonlocal on_chunk, on_state, deadline, last
            on_chunk = on_state = None
            deadline = last = time.monotonic() + REST_SECONDS
            return read(None)

        return read(enough)

    def _drop_connection(self, conn: _Connection) -> None:
        with self._lock:
            if self._conn is conn:
                self._conn = None
        conn.close()

    # -- cancel ------------------------------------------------------------

    def _stop_turn(
        self, conn: _Connection, session_id: str, admission: Optional[str] = None
    ) -> None:
        """Ask Hermes to stop our question, by its name: it can't touch another
        one, and it works while the question still waits in line."""

        if admission is None:
            with self._lock:
                admission = self._active_admission
        if admission is None:
            return
        self._stop_id = conn.next_id()
        self._send_quietly(
            conn, self._stop_id, "prompt.cancel",
            {"session_id": session_id, "admission_id": admission},
        )

    def _interrupt(self, conn: _Connection, session_id: str) -> None:
        """For a Hermes without ``prompt.cancel``. It refuses a generation that
        is not the running turn's."""

        with self._lock:
            generation = self._active_generation
        params: Dict[str, Any] = {"session_id": session_id, "hold_queue": True}
        if generation is not None:
            params["execution_generation"] = generation
        self._send_quietly(conn, conn.next_id(), "session.interrupt", params)

    @staticmethod
    def _send_quietly(conn: _Connection, ident: int, method: str, params: Dict[str, Any]) -> None:
        try:
            conn.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        except Exception:
            pass

    def cancel(self) -> None:
        """Non-blocking interrupt of our own active turn, if any.

        Never approves anything. If Hermes doesn't end the turn within
        ``CANCEL_GRACE``, the socket is dropped so the caller is free again.
        """

        with self._lock:
            conn = self._conn
            session_id = self._active_session
            admission = self._active_admission
            turn = self._turn
            if not self._inflight or self._cancelled_turn == turn:
                return
            self._cancelled_turn = turn
        if conn is None or session_id is None:
            return

        def _send() -> None:
            if admission is not None:  # else it is stopped as soon as Hermes has named it
                self._stop_turn(conn, session_id, admission)
            end = time.monotonic() + CANCEL_GRACE
            while time.monotonic() < end:
                with self._lock:
                    if not self._inflight or self._turn != turn:
                        return
                time.sleep(0.05)
            with self._lock:
                stuck = self._inflight and self._turn == turn
            if stuck:
                self._drop_connection(conn)

        threading.Thread(
            target=_send, name="hermes-gateway-cancel", daemon=True
        ).start()
