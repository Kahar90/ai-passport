import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

CREATE_NO_WINDOW = 0x08000000
PROTOCOL_VERSION = "2025-11-25"
SENSITIVE_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


class CuaError(RuntimeError):
    pass


def find_cua_driver() -> Optional[str]:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidate = os.path.join(
            local, "Programs", "Cua", "cua-driver", "bin", "cua-driver.exe"
        )
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("cua-driver")
    return found or None


def front_window() -> Optional[Dict[str, int]]:
    """The window the user is typing in, as the arguments that bring it forward."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        window, pid = user32.GetForegroundWindow(), wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    except (ImportError, AttributeError, OSError):
        return None
    return {"pid": pid.value, "window_id": window} if window and pid.value else None


def _user32() -> Any:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    return user32


def window_title(window: int) -> str:
    """The window's title, or "" when it is gone."""
    try:
        import ctypes

        user32 = _user32()
        if not user32.IsWindow(window):
            return ""
        size = user32.GetWindowTextLengthW(window) + 1
        buffer = ctypes.create_unicode_buffer(size)
        user32.GetWindowTextW(window, buffer, size)
    except (ImportError, AttributeError, OSError):
        return ""
    return buffer.value


def window_program(window: int) -> str:
    """The lower-case file stem of the program that owns the window, such as "notepad"."""
    try:
        import ctypes
        from ctypes import wintypes

        pid = wintypes.DWORD()
        _user32().GetWindowThreadProcessId(window, ctypes.byref(pid))
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
        finally:
            kernel32.CloseHandle(handle)
    except (ImportError, AttributeError, OSError):
        return ""
    return os.path.splitext(os.path.basename(buffer.value))[0].lower()


def top_windows() -> Dict[int, Tuple[int, str]]:
    """Visible windows with a title, as window id to (pid, title)."""
    found: Dict[int, Tuple[int, str]] = {}
    try:
        import ctypes
        from ctypes import wintypes

        user32 = _user32()
        user32.IsWindowVisible.argtypes = [wintypes.HWND]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(window: int, _: int) -> bool:
            if window and user32.IsWindowVisible(window):
                size = user32.GetWindowTextLengthW(window)
                if size:
                    buffer = ctypes.create_unicode_buffer(size + 1)
                    user32.GetWindowTextW(window, buffer, size + 1)
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
                    found[int(window)] = (pid.value, buffer.value)
            return True

        user32.EnumWindows(each, 0)
    except (ImportError, AttributeError, OSError):
        return {}
    return found


def show_window(window: int) -> bool:
    """Bring a window to the front, restoring it when it is minimised."""
    try:
        user32 = _user32()
        if not user32.IsWindow(window):
            return False
        if user32.IsIconic(window):
            user32.ShowWindow(window, 9)
        return bool(user32.SetForegroundWindow(window))
    except (ImportError, AttributeError, OSError):
        return False


@dataclass(frozen=True)
class ToolResult:
    text: str
    image: Optional[Tuple[str, str]]
    is_error: bool


def _error_message(error: Any) -> str:
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
        code = error.get("code")
        if code is not None:
            return f"Cua Driver error {code}"
        return "Cua Driver error"
    if isinstance(error, str) and error:
        return error
    return "Cua Driver error"


class CuaClient:
    def __init__(
        self,
        exe: str,
        *,
        popen: Any = subprocess.Popen,
        timeout: float = 30.0,
    ) -> None:
        self._exe = exe
        self._popen = popen if popen is not None else subprocess.Popen
        self._timeout = float(timeout)
        self._process: Any = None
        self._reader: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._pending: Dict[int, Dict[str, Any]] = {}
        self._next_id = 1
        self._started = False
        self._closed = False
        self._exited = False

    def _wake_pending_locked(self, error: CuaError) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for entry in pending:
            if not entry["event"].is_set():
                entry["error"] = error
                entry["event"].set()

    def start(self) -> None:
        with self._lock:
            if self._started:
                raise CuaError("already started")
            if self._closed:
                raise CuaError("closed")
            self._started = True
        if not isinstance(self._exe, str) or not self._exe.strip():
            with self._lock:
                self._started = False
            raise CuaError("controller executable is not configured")
        env = {
            name: value
            for name, value in os.environ.items()
            if not any(part in name.upper() for part in SENSITIVE_PARTS)
        }
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "env": env,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            process = self._popen([self._exe, "mcp"], **kwargs)
        except Exception as exc:
            with self._lock:
                self._started = False
            raise CuaError("could not start computer controller") from exc
        with self._lock:
            if self._closed:
                cleanup = True
            else:
                cleanup = False
                self._process = process
                self._exited = False
                reader = threading.Thread(
                    target=self._read_loop,
                    args=(process,),
                    name="cua-reader",
                    daemon=True,
                )
                self._reader = reader
        if cleanup:
            self._close_process(process)
            raise CuaError("closed")
        reader.start()
        try:
            response = self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "clientInfo": {"name": "Passport", "version": "1"},
                    "capabilities": {},
                },
                timeout=self._timeout,
            )
            if not isinstance(response, dict):
                raise CuaError("invalid initialize response")
            if response.get("error") is not None:
                raise CuaError(_error_message(response.get("error")))
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                }
            )
        except Exception:
            self.close()
            raise

    def _close_process(self, process: Any) -> None:
        stdin = getattr(process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass
        exited = False
        try:
            code = process.wait(timeout=3.0)
            if code is not None:
                exited = True
            elif getattr(process, "returncode", None) is not None:
                exited = True
        except Exception:
            exited = False
        if not exited:
            kill = getattr(process, "kill", None)
            if kill is not None:
                try:
                    kill()
                except Exception:
                    pass
            try:
                process.wait(timeout=1.0)
            except Exception:
                pass

    def _send(self, message: Dict[str, Any]) -> None:
        with self._lock:
            if self._closed:
                raise CuaError("closed")
            if self._exited:
                raise CuaError("controller exited")
            process = self._process
            if process is None:
                raise CuaError("not started")
        data = (
            json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        with self._write_lock:
            with self._lock:
                if self._closed:
                    raise CuaError("closed")
                if self._exited:
                    raise CuaError("controller exited")
            stdin = getattr(process, "stdin", None)
            if stdin is None:
                raise CuaError("controller stdin is unavailable")
            try:
                stdin.write(data)
                flush = getattr(stdin, "flush", None)
                if flush is not None:
                    flush()
            except Exception as exc:
                error = CuaError("closed" if self._closed else "controller exited")
                with self._lock:
                    self._exited = True
                    self._wake_pending_locked(error)
                raise error from exc

    def _request(
        self,
        method: str,
        params: Dict[str, Any],
        timeout: Optional[float] = None,
    ) -> Any:
        wait_timeout = self._timeout if timeout is None else float(timeout)
        with self._lock:
            if self._closed:
                raise CuaError("closed")
            if self._exited:
                raise CuaError("controller exited")
            if self._process is None:
                raise CuaError("not started")
            request_id = self._next_id
            self._next_id += 1
            event = threading.Event()
            entry: Dict[str, Any] = {
                "event": event,
                "response": None,
                "error": None,
            }
            self._pending[request_id] = entry
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        except Exception:
            with self._lock:
                self._pending.pop(request_id, None)
            raise
        if not event.wait(wait_timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise CuaError(f"timed out waiting for {method}")
        with self._lock:
            self._pending.pop(request_id, None)
            error = entry["error"]
            response = entry["response"]
        if error is not None:
            raise error
        return response

    def _read_loop(self, process: Any) -> None:
        stdout = getattr(process, "stdout", None)
        try:
            if stdout is not None:
                while True:
                    try:
                        line = stdout.readline()
                    except Exception:
                        break
                    if not line:
                        break
                    if isinstance(line, bytes):
                        try:
                            text = line.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                    else:
                        text = line
                    text = text.strip()
                    if not text:
                        continue
                    try:
                        message = json.loads(text)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(message, dict):
                        continue
                    message_id = message.get("id")
                    if isinstance(message_id, bool) or not isinstance(message_id, int):
                        continue
                    with self._lock:
                        entry = self._pending.pop(message_id, None)
                        if entry is not None:
                            entry["response"] = message
                            entry["event"].set()
        finally:
            with self._lock:
                self._exited = True
                error = CuaError("closed" if self._closed else "controller exited")
                self._wake_pending_locked(error)

    def tools(self) -> list:
        response = self._request("tools/list", {}, timeout=self._timeout)
        if not isinstance(response, dict):
            raise CuaError("invalid tools response")
        if response.get("error") is not None:
            raise CuaError(_error_message(response.get("error")))
        result = response.get("result")
        if not isinstance(result, dict):
            raise CuaError("invalid tools response")
        raw = result.get("tools")
        if not isinstance(raw, list):
            raise CuaError("invalid tools response")
        return raw

    def call(
        self,
        name: str,
        arguments: Dict[str, Any],
        timeout: Optional[float] = None,
    ) -> ToolResult:
        if not isinstance(name, str) or not name:
            raise CuaError("invalid tool name")
        if not isinstance(arguments, dict):
            raise CuaError("tool arguments must be an object")
        response = self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=timeout,
        )
        if not isinstance(response, dict):
            raise CuaError("invalid tool response")
        if response.get("error") is not None:
            return ToolResult(
                text=_error_message(response.get("error")),
                image=None,
                is_error=True,
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise CuaError("invalid tool response")
        texts: List[str] = []
        image: Optional[Tuple[str, str]] = None
        content = result.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    text = part.get("text")
                    if isinstance(text, str):
                        texts.append(text)
                elif part.get("type") == "image":
                    data = part.get("data")
                    mime = part.get("mimeType")
                    if isinstance(data, str) and isinstance(mime, str):
                        image = (mime, data)
        return ToolResult(
            text="\n".join(texts),
            image=image,
            is_error=bool(result.get("isError", False)),
        )

    def close(self) -> None:
        self._shut(force=False)

    def kill(self) -> None:
        """End the controller now, even mid-action, so a stopped task types nothing more."""
        self._shut(force=True)

    def _shut(self, force: bool) -> None:
        with self._close_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                process = self._process
                self._wake_pending_locked(CuaError("closed"))
            if process is None:
                return
            if force:
                try:
                    process.kill()
                except Exception:
                    pass
            self._close_process(process)
