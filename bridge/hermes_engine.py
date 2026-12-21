"""Optional Hermes ACP stdio engine, off by default.

Each scope (a customer or workspace) gets its own warm Hermes subprocess with an
isolated ``HERMES_HOME`` so sessions never leak between scopes. The engine speaks
JSON-RPC 2.0 line-delimited ACP over stdin/stdout and can persist and resume a
session id per scope. Raw model data is never logged here.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from bridge import config as _config

CREATE_NO_WINDOW = 0x08000000

PROTOCOL_VERSION = 1
SESSION_ID_FILE = "passport_session.id"
CONFIG_FILE = "config.yaml"

# Provider env vars that must not leak into a scope's Hermes process. The
# DeepSeek key is the one exception, because Hermes needs it to reach the model.
_STRIP_PREFIXES = ("HERMES_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_")
_STRIP_EXCEPT = {"DEEPSEEK_API_KEY"}

_SK_RE = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")
_API_KEY_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|secret|token)\b(\s*[:=]\s*)(['\"]?)([A-Za-z0-9_\-]{6,})\3"
)


class HermesError(RuntimeError):
    """Base error for the Hermes engine."""


class HermesUnavailableError(HermesError):
    """Raised when the engine is disabled or no executable can be found."""


class HermesCancelledError(HermesError):
    """Raised when a prompt is cancelled before it finishes."""


@dataclass(frozen=True)
class HermesConfig:
    enabled: bool = False
    executable: Optional[str] = None
    model: str = "deepseek-flash"
    base_url: str = "https://api.deepseek.com/v1"
    timeout: float = 65.0
    request_timeout: float = 45.0
    profiles_root: Optional[Path] = None


@dataclass(frozen=True)
class HermesReply:
    text: str
    session_id: str
    scope_id: str
    stop_reason: str
    elapsed_s: float


def find_hermes_executable(configured: Optional[str] = None) -> Optional[str]:
    """An explicit path first, then ``hermes.exe`` and ``hermes`` on PATH."""

    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(configured)
        if found:
            return found
        return None
    return shutil.which("hermes.exe") or shutil.which("hermes")


def _launcher_candidates() -> List[str]:
    """Every ``hermes`` launcher worth trying, PATH first, then LOCALAPPDATA.

    Hermes Desktop registers a WindowsApps ``hermes.exe`` alias that wins on
    PATH but has no ``installs`` folder beside it, so the LOCALAPPDATA launcher
    is always checked too.
    """

    found: List[str] = []
    on_path = shutil.which("hermes.exe") or shutil.which("hermes")
    if on_path:
        found.append(on_path)
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        candidate = Path(local_appdata) / "hermes" / "bin" / "hermes.exe"
        try:
            if candidate.is_file() and str(candidate) not in found:
                found.append(str(candidate))
        except OSError:
            pass
    return found


def _find_launcher() -> Optional[str]:
    """Locate the official ``hermes`` launcher, on PATH or in LOCALAPPDATA."""

    candidates = _launcher_candidates()
    return candidates[0] if candidates else None


def _find_package_venv(launcher: str) -> Optional[str]:
    """Find the newest package venv python beside a launcher's ``bin`` folder.

    The official launcher re-bootstraps a dependency runtime inside every
    non-default ``HERMES_HOME`` and its worker crashes, so launching the
    installed package's own venv directly is the reliable path. The venv lives
    at ``<root>\\installs\\*\\environments\\*\\venv`` and the sibling
    ``workspace\\hermes_cli\\__init__.py`` marks a usable install.
    """

    try:
        root = Path(launcher).parent.parent
    except (OSError, ValueError):
        return None
    installs = root / "installs"
    try:
        if not installs.is_dir():
            return None
    except OSError:
        return None
    best: Optional[Path] = None
    best_mtime = -1.0
    try:
        install_dirs = list(installs.glob("*"))
    except OSError:
        return None
    for install in install_dirs:
        try:
            environments = list(install.glob("environments"))
        except OSError:
            continue
        for env_root in environments:
            try:
                env_dirs = list(env_root.glob("*"))
            except OSError:
                continue
            for env in env_dirs:
                python = env / "venv" / "Scripts" / "python.exe"
                marker = env / "workspace" / "hermes_cli" / "__init__.py"
                try:
                    if not python.is_file() or not marker.is_file():
                        continue
                    mtime = python.stat().st_mtime
                except OSError:
                    continue
                if mtime > best_mtime:
                    best_mtime = mtime
                    best = python
    return str(best) if best is not None else None


def find_hermes_command(configured: Optional[str] = None) -> Optional[List[str]]:
    """Return the argv to launch Hermes ACP, or None when none is found.

    With ``configured`` set, keep the explicit-path behaviour. Otherwise find
    the official launcher and, when it has a usable package venv, run that
    venv's python directly (the launcher re-bootstraps and hangs per scope).
    """

    if configured:
        executable = find_hermes_executable(configured)
        if executable is None:
            return None
        return [executable, "acp"]
    launchers = _launcher_candidates()
    if not launchers:
        return None
    for launcher in launchers:
        python = _find_package_venv(launcher)
        if python is not None:
            return [python, "-m", "hermes_cli.main", "acp"]
    return [launchers[0], "acp"]


def redact_secrets(text: str) -> str:
    """Strip ``sk-...`` tokens and ``api_key: ...`` style values from text."""

    if not isinstance(text, str):
        return text
    text = _SK_RE.sub("sk-***", text)
    text = _API_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}***{m.group(3)}", text)
    return text


def _sanitized_env(base: Dict[str, str]) -> Dict[str, str]:
    """Drop unrelated provider keys so one scope cannot see another's secrets."""

    cleaned: Dict[str, str] = {}
    for key, value in base.items():
        if key in _STRIP_EXCEPT:
            cleaned[key] = value
            continue
        if any(key.startswith(prefix) for prefix in _STRIP_PREFIXES):
            continue
        cleaned[key] = value
    return cleaned


class HermesSession:
    """One warm ACP stdio subprocess for a single scope."""

    def __init__(
        self,
        config: HermesConfig,
        scope_id: str,
        *,
        command: List[str],
        persistent: bool = True,
        env_provider: Optional[Callable[[], Dict[str, str]]] = None,
        process_factory: Any = None,
    ) -> None:
        self.config = config
        self.scope_id = scope_id
        self.command = list(command)
        self.executable = self.command[0]
        self.persistent = persistent
        self._env_provider = env_provider
        self._process_factory = process_factory
        self._process: Any = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 0
        self._session_id: Optional[str] = None
        self._temp_dir: Optional[Path] = None
        self._home = self._resolve_home()
        self._closed = False
        self._reader_queue: Optional["queue.Queue[Any]"] = None

    def _resolve_home(self) -> Path:
        if self.persistent:
            root = self.config.profiles_root or (_config.app_dir() / "hermes_homes")
            home = Path(root) / self.scope_id
            home.mkdir(parents=True, exist_ok=True)
            return home
        self._temp_dir = Path(tempfile.mkdtemp(prefix=f"hermes-{self.scope_id}-"))
        return self._temp_dir

    @property
    def home(self) -> Path:
        return self._home

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    def ready(self) -> bool:
        """True when the session is warm and can take a prompt without starting."""

        if self._closed:
            return False
        process = self._process
        if process is None:
            return False
        try:
            if process.poll() is not None:
                return False
        except Exception:
            return False
        return self._session_id is not None

    def _session_id_path(self) -> Path:
        return self._home / SESSION_ID_FILE

    def _write_config_if_absent(self) -> None:
        target = self._home / CONFIG_FILE
        if target.exists():
            return
        mem_enabled = "true" if self.persistent else "false"
        lines = [
            "model:",
            "  provider: deepseek",
            f"  default: {self.config.model}",
            f"  base_url: {self.config.base_url}",
            "platform_toolsets:",
            "  acp: [memory, session_search]",
            "agent:",
            "  max_turns: 6",
            "  reasoning_effort: none",
            "memory:",
            f"  memory_enabled: {mem_enabled}",
            "  user_profile_enabled: false",
            "  write_approval: false",
        ]
        try:
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass

    def _load_persisted_session_id(self) -> Optional[str]:
        if not self.persistent:
            return None
        path = self._session_id_path()
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw or len(raw) > 512 or any(ch.isspace() for ch in raw):
            return None
        return raw

    def _save_session_id(self) -> None:
        if not self.persistent or not self._session_id:
            return
        try:
            self._session_id_path().write_text(self._session_id, encoding="utf-8")
        except OSError:
            pass

    def _child_env(self) -> Dict[str, str]:
        base = dict(self._env_provider() if self._env_provider else os.environ)
        env = _sanitized_env(base)
        env["HERMES_HOME"] = str(self._home)
        env["HERMES_GATEWAY_LOCK_DIR"] = str(self._home / "locks")
        env["PYTHONUTF8"] = "1"
        env["HERMES_NO_UPDATE_CHECK"] = "1"
        env["HERMES_DISABLE_TELEMETRY"] = "1"
        return env

    def _spawn(self) -> Any:
        self._write_config_if_absent()
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "env": self._child_env(),
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        factory = self._process_factory if callable(self._process_factory) else subprocess.Popen
        return factory(list(self.command), **kwargs)

    def _ensure_process(self) -> Any:
        if self._process is not None:
            try:
                if self._process.poll() is None:
                    return self._process
            except Exception:
                pass
            self._discard_process()
        self._process = self._spawn()
        self._start_reader()
        return self._process

    _READER_SENTINEL = object()

    def _start_reader(self) -> None:
        process = self._process
        if process is None:
            return
        reader_queue: "queue.Queue[Any]" = queue.Queue()
        self._reader_queue = reader_queue
        stdout = getattr(process, "stdout", None)
        if stdout is None:
            reader_queue.put(self._READER_SENTINEL)
            return

        def _run() -> None:
            try:
                while True:
                    line = stdout.readline()
                    if not line:
                        break
                    reader_queue.put(line)
            except Exception:
                pass
            finally:
                reader_queue.put(self._READER_SENTINEL)

        threading.Thread(
            target=_run,
            name=f"hermes-reader-{self.scope_id}",
            daemon=True,
        ).start()

    def _discard_process(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            process.stdin.close()
        except Exception:
            pass
        children = []
        try:
            import psutil

            pid = getattr(process, "pid", None)
            if isinstance(pid, int) and pid > 0:
                children = psutil.Process(pid).children(recursive=True)
        except Exception:
            children = []
        for child in reversed(children):
            try:
                child.terminate()
            except Exception:
                pass
        try:
            process.terminate()
        except Exception:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        for child in reversed(children):
            try:
                child.wait(timeout=3)
            except Exception:
                try:
                    child.kill()
                except Exception:
                    pass

    def _send(self, message: Dict[str, Any]) -> None:
        with self._write_lock:
            process = self._process
            if process is None:
                raise HermesError("Hermes process is not running")
            line = json.dumps(message, ensure_ascii=False)
            try:
                process.stdin.write(line + "\n")
                process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise HermesError(f"Hermes write failed: {exc}") from exc

    def _read_message(self, deadline: float) -> Dict[str, Any]:
        if self._process is None:
            raise HermesError("Hermes process is not running")
        reader_queue = self._reader_queue
        if reader_queue is None:
            raise HermesError("Hermes process is not running")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HermesError("Hermes request timed out")
            try:
                line = reader_queue.get(timeout=remaining)
            except queue.Empty:
                raise HermesError("Hermes request timed out")
            if line is self._READER_SENTINEL:
                raise HermesError("Hermes process closed its output")
            if not isinstance(line, str):
                continue
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                return message

    def _reset_after_timeout(self) -> None:
        """Discard a hung process and forget the in-memory session id.

        The persisted session id is kept so the next prompt can resume. A fresh
        process gets a fresh reader queue, so the next prompt starts cleanly.
        """

        self._session_id = None
        self._discard_process()

    def _request(self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> Dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + (timeout if timeout is not None else self.config.request_timeout)
        while True:
            try:
                message = self._read_message(deadline)
            except HermesError as exc:
                if str(exc) == "Hermes request timed out":
                    self._reset_after_timeout()
                raise
            if message.get("id") != req_id:
                continue
            if "error" in message:
                raise HermesError(f"Hermes error for {method}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def start(self) -> None:
        """Spawn the process, initialize, and open or resume a session."""

        with self._lock:
            self._start_locked()

    def start_if_needed(self) -> None:
        """Start under the session lock only when not already warm.

        Holding the lock makes the ready check and the start atomic with the
        lazy start in ``prompt``, so a warm-up never re-runs ``initialize`` or
        persists a fresh session id alongside a concurrent prompt.
        """

        with self._lock:
            if self.ready():
                return
            self._start_locked()

    def _start_locked(self) -> None:
        if self._closed:
            raise HermesError("Hermes session is closed")
        self._ensure_process()
        self._request("initialize", {"protocolVersion": PROTOCOL_VERSION}, timeout=self.config.timeout)
        if self._closed:
            raise HermesError("Hermes session is closed")
        self._open_session()

    def _open_session(self) -> None:
        workspace = self._home / "work"
        workspace.mkdir(parents=True, exist_ok=True)
        saved = self._load_persisted_session_id()
        if saved:
            try:
                result = self._request(
                    "session/resume",
                    {"sessionId": saved, "cwd": str(workspace), "mcpServers": []},
                    timeout=self.config.timeout,
                )
                self._session_id = str(result.get("sessionId") or saved)
                return
            except HermesError:
                self._session_id = None
                if self._process is None:
                    # A timed-out resume discarded the process: start a fresh one
                    # before opening a new session on it.
                    self._ensure_process()
                    self._request("initialize", {"protocolVersion": PROTOCOL_VERSION}, timeout=self.config.timeout)
        result = self._request(
            "session/new",
            {"cwd": str(workspace), "mcpServers": []},
            timeout=self.config.timeout,
        )
        session_id = result.get("sessionId") or result.get("id")
        if not session_id:
            raise HermesError("Hermes did not return a session id")
        self._session_id = str(session_id)
        self._save_session_id()

    def prompt(
        self,
        text: str,
        *,
        on_chunk: Optional[Callable[[str], None]] = None,
    ) -> HermesReply:
        with self._lock:
            if self._closed:
                raise HermesError("Hermes session is closed")
            if self._process is None or self._session_id is None:
                self._start_locked()
            started = time.monotonic()
            self._next_id += 1
            req_id = self._next_id
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": self._session_id,
                        "prompt": [{"type": "text", "text": text}],
                    },
                }
            )
            deadline = time.monotonic() + self.config.timeout
            chunks = []
            stop_reason = "end_turn"
            while True:
                try:
                    message = self._read_message(deadline)
                except HermesError as exc:
                    if str(exc) == "Hermes request timed out":
                        self._reset_after_timeout()
                    raise
                method = message.get("method")
                if method == "session/update":
                    params = message.get("params") or {}
                    update = params.get("update") or {}
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        content = update.get("content") or {}
                        piece = content.get("text") if isinstance(content, dict) else None
                        if isinstance(piece, str) and piece:
                            chunks.append(piece)
                            if on_chunk is not None:
                                on_chunk(piece)
                    continue
                if message.get("id") != req_id:
                    continue
                if "error" in message:
                    err = message.get("error") or {}
                    if isinstance(err, dict) and err.get("code") == "cancelled":
                        raise HermesCancelledError("Hermes prompt was cancelled")
                    detail = redact_secrets(str(err.get("message") or "")) if isinstance(err, dict) else ""
                    raise HermesError(f"Hermes prompt failed: {detail}" if detail else "Hermes prompt failed")
                result = message.get("result") or {}
                if isinstance(result, dict) and result.get("stopReason"):
                    stop_reason = str(result["stopReason"])
                break
            elapsed = time.monotonic() - started
            return HermesReply(
                text="".join(chunks),
                session_id=self._session_id,
                scope_id=self.scope_id,
                stop_reason=stop_reason,
                elapsed_s=elapsed,
            )

    def cancel(self) -> None:
        if self._closed or self._process is None or self._session_id is None:
            return
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self._session_id},
                }
            )
        except HermesError:
            pass

    def close(self) -> None:
        acquired = self._lock.acquire(timeout=0.05)
        if not acquired:
            # A warm-up holds the lock for the whole start. Do not block the
            # caller (scope switch or quit) on it; signal the start to abort
            # and finish the cleanup on a daemon thread once it releases.
            self._closed = True
            threading.Thread(
                target=self._close_when_idle,
                name=f"hermes-close-{self.scope_id}",
                daemon=True,
            ).start()
            return
        try:
            self._close_locked()
        finally:
            self._lock.release()

    def _close_when_idle(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        self._closed = True
        self._discard_process()
        if self._temp_dir is not None:
            target = self._temp_dir
            self._temp_dir = None

            def _remove_readonly(func: Any, path: str, _exc: Any) -> None:
                try:
                    os.chmod(path, stat.S_IWRITE)
                    func(path)
                except OSError:
                    pass

            rm_kwargs: Dict[str, Any] = (
                {"onexc": _remove_readonly}
                if sys.version_info >= (3, 12)
                else {"onerror": _remove_readonly}
            )
            deadline = time.monotonic() + 2.0
            while target.exists():
                try:
                    shutil.rmtree(target, **rm_kwargs)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        shutil.rmtree(target, ignore_errors=True)
                        break
                    time.sleep(0.1)


class HermesEngine:
    """Owns one isolated Hermes session per scope."""

    def __init__(
        self,
        config: Optional[HermesConfig] = None,
        *,
        process_factory: Any = None,
        env_provider: Optional[Callable[[], Dict[str, str]]] = None,
    ) -> None:
        self.config = config or HermesConfig()
        self._process_factory = process_factory
        self._env_provider = env_provider
        self._sessions: Dict[str, HermesSession] = {}
        self._lock = threading.Lock()
        self._warming: set = set()
        self._warming_lock = threading.Lock()
        self._enabled = bool(self.config.enabled)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    def available(self) -> bool:
        if not self._enabled:
            return False
        if callable(self._process_factory):
            return True
        env = self._env_provider() if self._env_provider else os.environ
        if not env.get("DEEPSEEK_API_KEY", "").strip():
            return False
        return find_hermes_command(self.config.executable) is not None

    def warm(self, scope_id: str, persistent: bool = True) -> None:
        """Start a scope's session on a daemon thread so the next ask is warm."""

        if not self._enabled or not self.available():
            return
        if not isinstance(scope_id, str) or not scope_id.strip():
            return
        with self._warming_lock:
            if scope_id in self._warming:
                return
            self._warming.add(scope_id)

        def _run() -> None:
            try:
                with self._lock:
                    session = self._session_for(scope_id, persistent)
                session.start_if_needed()
            except Exception as exc:
                print(f"hermes_warm_error {type(exc).__name__}", flush=True)
            finally:
                with self._warming_lock:
                    self._warming.discard(scope_id)

        thread = threading.Thread(target=_run, name=f"hermes-warm-{scope_id}", daemon=True)
        thread.start()

    def ready(self, scope_id: str) -> bool:
        """True when the scope has a warm session that can take a prompt."""

        with self._lock:
            session = self._sessions.get(scope_id)
        if session is None:
            return False
        return session.ready()

    def _command(self) -> List[str]:
        if callable(self._process_factory):
            return ["hermes", "acp"]
        command = find_hermes_command(self.config.executable)
        if command:
            return command
        raise HermesUnavailableError("Hermes executable not found")

    def _session_for(self, scope_id: str, persistent: bool) -> HermesSession:
        session = self._sessions.get(scope_id)
        if session is not None and session.persistent == persistent:
            return session
        if session is not None:
            session.close()
            del self._sessions[scope_id]
        session = HermesSession(
            self.config,
            scope_id,
            command=self._command(),
            persistent=persistent,
            env_provider=self._env_provider,
            process_factory=self._process_factory,
        )
        self._sessions[scope_id] = session
        return session

    def ask(
        self,
        scope_id: str,
        prompt: str,
        *,
        persistent: bool = True,
        on_chunk: Optional[Callable[[str], None]] = None,
    ) -> HermesReply:
        if not self._enabled:
            raise HermesUnavailableError("Hermes engine is disabled")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HermesError("Hermes prompt must be a non-empty string")
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise HermesError("Hermes scope id must be a non-empty string")
        with self._lock:
            session = self._session_for(scope_id, persistent)
        return session.prompt(prompt, on_chunk=on_chunk)

    def cancel(self, scope_id: str) -> None:
        with self._lock:
            session = self._sessions.get(scope_id)
        if session is not None:
            session.cancel()

    def reset_scope(self, scope_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(scope_id, None)
        if session is not None:
            session.close()

    def close(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()
