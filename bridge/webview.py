"""One see-through web page over a monitor, for drawings.

The window has no surface of its own: WebView2 renders the page into a
DirectComposition visual, so the page's transparency reaches the desktop. The
mouse goes through it except over the boxes the page names. It runs on its own
thread with its own message loop. A slow or broken browser never holds up the
rest of Passport.

The page comes from a folder of the app through a made-up host name. It can't
open any other address, and nothing it asks for reaches the network.

WebView2 is a COM API. This module calls it through ctypes, with the method
numbers of the public WebView2 SDK header.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import sys
import threading
import uuid
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

Rect = Tuple[int, int, int, int]

HOST = "drawing.passport.invalid"
WORKER_POLICY = (
    "default-src 'none'; script-src 'unsafe-eval'; worker-src 'none'; connect-src 'none'"
)
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}
START_SECONDS = 20.0

_IS_WINDOWS = sys.platform == "win32"


class WebViewError(RuntimeError):
    """The page can't be shown on this computer."""


def page_file(folder: Path, address: str, workers: Sequence[str] = ()) -> Tuple[int, str, bytes]:
    """Status, headers and bytes for one address of the page's own host."""
    missing = (404, "Content-Type: text/plain; charset=utf-8", b"")
    parts = urlsplit(address)
    if parts.hostname != HOST:
        return missing
    name = unquote(parts.path).lstrip("/")
    kind = TYPES.get(os.path.splitext(name)[1].lower())
    root = folder.resolve()
    try:
        path = (root / name).resolve()
        if kind is None or not path.is_relative_to(root) or not path.is_file():
            return missing
        body = path.read_bytes()
    except (OSError, ValueError):
        return missing
    headers = f"Content-Type: {kind}\r\nCache-Control: no-store"
    if name in workers:
        headers += f"\r\nContent-Security-Policy: {WORKER_POLICY}"
    return 200, headers, body


if _IS_WINDOWS:
    from ctypes import wintypes

    _HRESULT = ctypes.c_long
    _LRESULT = ctypes.c_ssize_t
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32")
    _WNDPROC = ctypes.WINFUNCTYPE(
        _LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class _GUID(ctypes.Structure):
        _fields_ = [("raw", ctypes.c_ubyte * 16)]

        @classmethod
        def of(cls, text: str) -> "_GUID":
            return cls.from_buffer_copy(uuid.UUID(text).bytes_le)

    class _WNDCLASSEX(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HANDLE),
        ]

    for _library, _name, _result, _arguments in (
        (_user32, "RegisterClassExW", wintypes.ATOM, [ctypes.POINTER(_WNDCLASSEX)]),
        (_user32, "UnregisterClassW", wintypes.BOOL, [wintypes.LPCWSTR, wintypes.HINSTANCE]),
        (
            _user32, "CreateWindowExW", wintypes.HWND,
            [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPVOID,
            ],
        ),
        (_user32, "DestroyWindow", wintypes.BOOL, [wintypes.HWND]),
        (
            _user32, "DefWindowProcW", _LRESULT,
            [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
        ),
        (
            _user32, "GetMessageW", ctypes.c_int,
            [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT],
        ),
        (_user32, "TranslateMessage", wintypes.BOOL, [ctypes.POINTER(wintypes.MSG)]),
        (_user32, "DispatchMessageW", _LRESULT, [ctypes.POINTER(wintypes.MSG)]),
        (
            _user32, "PostMessageW", wintypes.BOOL,
            [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
        ),
        (_user32, "PostQuitMessage", None, [ctypes.c_int]),
        (_user32, "ShowWindow", wintypes.BOOL, [wintypes.HWND, ctypes.c_int]),
        (
            _user32, "SetWindowPos", wintypes.BOOL,
            [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ],
        ),
        (
            _user32, "SetLayeredWindowAttributes", wintypes.BOOL,
            [wintypes.HWND, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD],
        ),
        (_user32, "SetWindowDisplayAffinity", wintypes.BOOL, [wintypes.HWND, wintypes.DWORD]),
        (_user32, "GetWindowLongPtrW", ctypes.c_ssize_t, [wintypes.HWND, ctypes.c_int]),
        (
            _user32, "SetWindowLongPtrW", ctypes.c_ssize_t,
            [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t],
        ),
        (_user32, "GetCursorPos", wintypes.BOOL, [ctypes.POINTER(wintypes.POINT)]),
        (_user32, "ScreenToClient", wintypes.BOOL, [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]),
        (_user32, "SetCapture", wintypes.HWND, [wintypes.HWND]),
        (_user32, "ReleaseCapture", wintypes.BOOL, []),
        (_user32, "SetCursor", wintypes.HANDLE, [wintypes.HANDLE]),
        (
            _user32, "SetTimer", ctypes.c_size_t,
            [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID],
        ),
        (_user32, "KillTimer", wintypes.BOOL, [wintypes.HWND, ctypes.c_size_t]),
        (_kernel32, "GetModuleHandleW", wintypes.HMODULE, [wintypes.LPCWSTR]),
        (_ole32, "CoInitializeEx", _HRESULT, [wintypes.LPVOID, wintypes.DWORD]),
        (_ole32, "CoUninitialize", None, []),
        (_ole32, "CoTaskMemFree", None, [wintypes.LPVOID]),
        (
            _ole32, "CreateStreamOnHGlobal", _HRESULT,
            [wintypes.HGLOBAL, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)],
        ),
    ):
        getattr(_library, _name).restype = _result
        getattr(_library, _name).argtypes = _arguments

    _QUERY = ctypes.WINFUNCTYPE(
        _HRESULT, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
    )
    _COUNT = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)

    def _call(pointer: int, index: int, types: Sequence[Any], *values: Any) -> int:
        """Call one COM method. Raises when it fails."""
        if not pointer:
            raise WebViewError("the page is gone")
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0]
        address = ctypes.cast(table, ctypes.POINTER(ctypes.c_void_p))[index]
        result = ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p, *types)(address)(pointer, *values)
        if result < 0:
            raise WebViewError(f"COM method {index} failed: 0x{result & 0xFFFFFFFF:08X}")
        return result

    def _pointer_from(pointer: int, index: int) -> int:
        out = ctypes.c_void_p()
        _call(pointer, index, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(out))
        return out.value or 0

    def _text_from(pointer: int, index: int) -> str:
        raw = _pointer_from(pointer, index)
        if not raw:
            return ""
        try:
            return ctypes.wstring_at(raw)
        finally:
            _ole32.CoTaskMemFree(raw)

    def _count(pointer: int, index: int) -> None:
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0]
        _COUNT(ctypes.cast(table, ctypes.POINTER(ctypes.c_void_p))[index])(pointer)

    def _release(pointer: Optional[int]) -> None:
        if pointer:
            try:
                _count(pointer, 2)
            except Exception:
                pass

    def _query(pointer: int, iid: str) -> int:
        out = ctypes.c_void_p()
        _call(
            pointer, 0, [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(_GUID.of(iid)), ctypes.byref(out),
        )
        return out.value or 0

    _IUNKNOWN = _GUID.of("00000000-0000-0000-C000-000000000046")

    class _Handler:
        """A COM object with one method, ``Invoke``. Its owner keeps it alive."""

        def __init__(self, iid: str, types: Sequence[Any], invoke: Callable[..., None]) -> None:
            known = (bytes(_IUNKNOWN.raw), bytes(_GUID.of(iid).raw))

            def query(this: int, wanted: Any, out: Any) -> int:
                if bytes(wanted.contents.raw) in known:
                    out[0] = this
                    return 0
                out[0] = None
                return ctypes.c_long(0x80004002).value

            def run(_this: int, *values: Any) -> int:
                try:
                    invoke(*values)
                except Exception:
                    pass
                return 0

            self._methods = (
                _QUERY(query), _COUNT(lambda _this: 2), _COUNT(lambda _this: 1),
                ctypes.WINFUNCTYPE(_HRESULT, ctypes.c_void_p, *types)(run),
            )
            self._table = (ctypes.c_void_p * 4)(
                *(ctypes.cast(method, ctypes.c_void_p).value for method in self._methods)
            )
            self._object = ctypes.c_void_p(ctypes.addressof(self._table))
            self.pointer = ctypes.addressof(self._object)


# Method numbers and interface ids from WebView2.h.
_IID_ENVIRONMENT3 = "80a22ae3-be7c-4ce2-afe1-5a50056cdeeb"
_IID_CONTROLLER3 = "f9614724-5d2b-41dc-aef7-73d62b51543b"
_IID_SETTINGS6 = "11cb3acd-9bc8-43b8-83bf-f40753714f87"
_IID_PAGE22 = "db75dfc7-a857-4632-a398-6969dde26c0a"
_IID_ENVIRONMENT_DONE = "4e8a3389-c9d8-4bd2-b6b5-124fee6cc14d"
_IID_CONTROLLER_DONE = "02fab84b-1428-4fb7-ad45-1b2e64736184"
_IID_ON_MESSAGE = "57213f19-00e6-49fa-8e07-898ea01ecbd2"
_IID_ON_REQUEST = "ab00b74c-15f1-4646-80e8-e76341d25d71"
_IID_ON_STARTING = "9adbe429-f36d-432b-9ddc-f8881fbd76e3"
_IID_ON_COMPLETED = "d33a35bf-1c49-4f98-93ab-006e0533fe1c"
_IID_ON_WINDOW = "d4c185fe-c81c-4989-97af-2d3fa7ab5651"
_IID_ON_FAILED = "79e0aea4-990b-42d9-aa1d-0fcc2e5bc7f1"
_IID_ON_CAPTURE = "697e05e9-3d8f-45fa-96f4-8ffe1ededaf5"
_IID_COMPOSITION_DEVICE = "C37EA93A-E7AA-450D-B16F-9746CB0407F3"

_ALL_SOURCES = 0xFFFFFFFF
_SETTINGS_OFF = (8, 10, 12, 14, 16, 18, 20, 24, 26, 28, 30, 32)

_WS_POPUP = 0x80000000
_EX_STYLE = (
    0x00200000  # no surface of its own: the composition is all there is
    | 0x00080000  # layered, with the next one: the mouse goes through
    | 0x00000020
    | 0x00000080  # not on the taskbar
    | 0x00000008  # topmost
    | 0x08000000  # never takes the focus
)
_WS_EX_TRANSPARENT = 0x00000020
_WM_WORK = 0x8001
_WM_TIMER = 0x0113
_WM_DESTROY = 0x0002
_MOUSE = {0x0200, 0x0201, 0x0202, 0x0203, 0x020A}
_POINTER_TIMER = 1
_POINTER_MS = 40


class WebPage:
    """The page on screen. Every method returns at once, from any thread.

    ``on_message`` gets each message the page sends, as a dict. ``on_failure``
    gets one line of text when the page can't start or has stopped working.
    Both run on the page's own thread.
    """

    def __init__(
        self,
        folder: Path,
        data_folder: Path,
        on_message: Callable[[Dict[str, Any]], None],
        on_failure: Callable[[str], None],
        *,
        loader: Optional[Path] = None,
        workers: Sequence[str] = (),
        hidden_from_capture: bool = True,
        title: str = "Passport drawing",
    ) -> None:
        self._folder = Path(folder)
        self._data = Path(data_folder)
        self._loader = Path(loader) if loader is not None else None
        self._on_message = on_message
        self._on_failure = on_failure
        self._workers = tuple(workers)
        self._hidden = hidden_from_capture
        self._title = title
        self._work: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._failed = False
        self._hwnd = 0
        self._kept: List[Any] = []  # COM handlers and callbacks, alive as long as the page
        self._environment = self._composition = self._controller = self._page = 0
        self._device = self._target = self._visual = 0
        self._placed: Optional[Tuple[Rect, float]] = None
        self._boxes: List[Tuple[float, float, float, float]] = []
        self._takes_mouse = False
        self._dragging = False

    # ------------------------------------------------------------ any thread

    def start(self) -> None:
        """Load the page without showing it. Later calls do nothing."""
        with self._lock:
            if self._thread is not None or self._closed:
                return
            self._thread = threading.Thread(target=self._run, name="web-page", daemon=True)
            self._thread.start()

    def show(self, rect: Rect, scale: float) -> None:
        self.start()
        self._do(lambda: self._place(rect, scale))

    def hide(self) -> None:
        self._do(self._hide)

    def post(self, message: Dict[str, Any]) -> None:
        text = json.dumps(message)
        self._do(lambda: _call(self._page, 32, [wintypes.LPCWSTR], text))

    def take_mouse(self, boxes: Iterable[Tuple[float, float, float, float]]) -> None:
        """The parts of the page (x, y, width, height in page units) that get the mouse."""
        wanted = [tuple(float(side) for side in box) for box in boxes]
        self._do(lambda: self._watch(wanted))

    def picture(self) -> "Future[bytes]":
        """The page as a PNG, transparency included."""
        result: "Future[bytes]" = Future()

        def ask() -> None:
            try:
                self._capture(result)
            except Exception as error:
                result.set_exception(error)

        if not self._do(ask):
            result.set_exception(WebViewError("the page is closed"))
        return result

    def close(self, wait: float = 3.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        self._work.put(self._shut)
        self._nudge()
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)

    def _do(self, job: Callable[[], None]) -> bool:
        with self._lock:
            if self._closed or self._failed:
                return False
        self._work.put(job)
        self._nudge()
        return True

    def _nudge(self) -> None:
        if _IS_WINDOWS and self._hwnd:
            _user32.PostMessageW(self._hwnd, _WM_WORK, 0, 0)

    # ------------------------------------------------------- the page's thread

    def _fail(self, text: str) -> None:
        with self._lock:
            if self._failed or self._closed:
                return
            self._failed = True
        try:
            self._on_failure(text)
        except Exception:
            pass

    def _run(self) -> None:
        if not _IS_WINDOWS:
            self._fail("drawings need Windows")
            return
        ready = _ole32.CoInitializeEx(None, 0x2)
        name = f"Passport.Drawing.{uuid.uuid4().hex}"
        instance = _kernel32.GetModuleHandleW(None)
        try:
            self._make_window(name, instance)
            self._make_visual()
            self._make_page()
            message = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(message))
                _user32.DispatchMessageW(ctypes.byref(message))
        except Exception as error:
            self._fail(str(error) or type(error).__name__)
        finally:
            self._let_go()
            _user32.UnregisterClassW(name, instance)
            if ready >= 0:
                _ole32.CoUninitialize()

    def _make_window(self, name: str, instance: Any) -> None:
        procedure = _WNDPROC(self._window)
        self._kept.append(procedure)
        kind = _WNDCLASSEX()
        kind.cbSize = ctypes.sizeof(_WNDCLASSEX)
        kind.lpfnWndProc = procedure
        kind.hInstance = instance
        kind.lpszClassName = name
        if not _user32.RegisterClassExW(ctypes.byref(kind)):
            raise WebViewError("no window class for the page")
        hwnd = _user32.CreateWindowExW(
            _EX_STYLE, name, self._title, _WS_POPUP, 0, 0, 1, 1, None, None, instance, None
        )
        if not hwnd:
            raise WebViewError("no window for the page")
        self._hwnd = hwnd
        _user32.SetLayeredWindowAttributes(hwnd, 0, 255, 0x2)
        if self._hidden:
            _user32.SetWindowDisplayAffinity(hwnd, 0x11)

    def _make_visual(self) -> None:
        create = ctypes.WinDLL("dcomp").DCompositionCreateDevice2
        create.restype = _HRESULT
        create.argtypes = [
            wintypes.LPVOID, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
        ]
        out = ctypes.c_void_p()
        if create(None, ctypes.byref(_GUID.of(_IID_COMPOSITION_DEVICE)), ctypes.byref(out)) < 0:
            raise WebViewError("no composition device")
        self._device = out.value or 0
        target = ctypes.c_void_p()
        _call(
            self._device, 6,
            [wintypes.HWND, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)],
            self._hwnd, True, ctypes.byref(target),
        )
        self._target = target.value or 0
        self._visual = _pointer_from(self._device, 7)
        _call(self._target, 3, [ctypes.c_void_p], self._visual)
        _call(self._device, 3, [])

    def _handler(self, iid: str, types: Sequence[Any], invoke: Callable[..., None]) -> int:
        handler = _Handler(iid, types, invoke)
        self._kept.append(handler)
        return handler.pointer

    def _make_page(self) -> None:
        if self._loader is None or not self._loader.is_file():
            raise WebViewError("WebView2Loader.dll is missing")
        library = ctypes.WinDLL(str(self._loader))
        self._kept.append(library)
        create = library.CreateCoreWebView2EnvironmentWithOptions
        create.restype = _HRESULT
        create.argtypes = [
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID, wintypes.LPVOID
        ]
        done = self._handler(
            _IID_ENVIRONMENT_DONE, [_HRESULT, ctypes.c_void_p], self._guard(self._have_environment)
        )
        self._data.mkdir(parents=True, exist_ok=True)
        result = create(None, str(self._data), None, done)
        if result < 0:
            raise WebViewError(f"WebView2 is not available: 0x{result & 0xFFFFFFFF:08X}")

    def _guard(self, step: Callable[..., None]) -> Callable[..., None]:
        """A start-up step whose failure ends the page with one line of text."""

        def run(*values: Any) -> None:
            try:
                step(*values)
            except Exception as error:
                self._fail(str(error) or type(error).__name__)

        return run

    def _have_environment(self, result: int, environment: Optional[int]) -> None:
        if result < 0 or not environment:
            raise WebViewError(f"WebView2 did not start: 0x{result & 0xFFFFFFFF:08X}")
        if self._closed:
            return
        self._environment = _query(environment, _IID_ENVIRONMENT3)
        done = self._handler(
            _IID_CONTROLLER_DONE, [_HRESULT, ctypes.c_void_p], self._guard(self._have_controller)
        )
        _call(self._environment, 9, [wintypes.HWND, ctypes.c_void_p], self._hwnd, done)

    def _have_controller(self, result: int, composition: Optional[int]) -> None:
        if result < 0 or not composition:
            raise WebViewError(f"the page did not start: 0x{result & 0xFFFFFFFF:08X}")
        _count(composition, 1)
        self._composition = composition
        self._controller = _query(composition, _IID_CONTROLLER3)
        if self._closed:
            return
        _call(composition, 4, [ctypes.c_void_p], self._visual)
        _call(self._controller, 27, [ctypes.c_uint32], 0)  # see-through
        _call(self._controller, 31, [wintypes.BOOL], False)
        plain = _pointer_from(self._controller, 25)
        try:
            self._page = _query(plain, _IID_PAGE22)
        finally:
            _release(plain)
        settings = _pointer_from(self._page, 3)
        try:
            newer = _query(settings, _IID_SETTINGS6)
            for index in _SETTINGS_OFF:
                _call(newer, index, [wintypes.BOOL], False)
            _release(newer)
        finally:
            _release(settings)
        address = f"https://{HOST}/"
        _call(
            self._page, 123, [wintypes.LPCWSTR, ctypes.c_int, wintypes.UINT],
            address + "*", 0, _ALL_SOURCES,
        )
        event = [ctypes.c_void_p, ctypes.c_void_p]
        for index, iid, invoke in (
            (55, _IID_ON_REQUEST, self._request),
            (7, _IID_ON_STARTING, self._starting),
            (15, _IID_ON_COMPLETED, self._completed),
            (44, _IID_ON_WINDOW, lambda _page, args: _call(args, 6, [wintypes.BOOL], True)),
            (25, _IID_ON_FAILED, self._process_failed),
            (34, _IID_ON_MESSAGE, self._message),
        ):
            token = ctypes.c_int64()
            _call(
                self._page, index, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int64)],
                self._handler(iid, event, invoke), ctypes.byref(token),
            )
        _call(self._page, 5, [wintypes.LPCWSTR], address + "index.html")
        self._drain()

    def _request(self, _page: int, args: int) -> None:
        request = _pointer_from(args, 3)
        try:
            address = _text_from(request, 3)
        finally:
            _release(request)
        status, headers, body = page_file(self._folder, address, self._workers)
        stream = _stream_of(body)
        response = ctypes.c_void_p()
        try:
            _call(
                self._environment, 4,
                [
                    ctypes.c_void_p, ctypes.c_int, wintypes.LPCWSTR, wintypes.LPCWSTR,
                    ctypes.POINTER(ctypes.c_void_p),
                ],
                stream, status, "OK" if status == 200 else "Not Found", headers,
                ctypes.byref(response),
            )
            _call(args, 5, [ctypes.c_void_p], response)
        finally:
            _release(response.value)
            _release(stream)

    def _starting(self, _page: int, args: int) -> None:
        if not _text_from(args, 3).startswith(f"https://{HOST}/"):
            _call(args, 8, [wintypes.BOOL], True)

    def _completed(self, _page: int, args: int) -> None:
        good = wintypes.BOOL()
        _call(args, 3, [ctypes.POINTER(wintypes.BOOL)], ctypes.byref(good))
        if not good.value:
            self._fail("the page did not load")

    def _process_failed(self, _page: int, args: int) -> None:
        kind = ctypes.c_int()
        _call(args, 3, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(kind))
        # 0 the browser, 1 the page's renderer. A graphics or helper process restarts by itself.
        if kind.value in (0, 1):
            self._fail("the page's browser stopped")

    def _message(self, _page: int, args: int) -> None:
        message = json.loads(_text_from(args, 4))
        if isinstance(message, dict):
            self._on_message(message)

    def _drain(self) -> None:
        """Run the waiting jobs, once there is a page to run them on."""
        while self._page or self._closed or self._failed:
            try:
                job = self._work.get_nowait()
            except queue.Empty:
                return
            try:
                job()
            except Exception:
                pass

    def _place(self, rect: Rect, scale: float) -> None:
        left, top, right, bottom = rect
        width, height = max(1, right - left), max(1, bottom - top)
        self._placed = (rect, scale)
        _call(self._controller, 29, [ctypes.c_double], scale)
        _call(self._controller, 6, [wintypes.RECT], wintypes.RECT(0, 0, width, height))
        _call(self._controller, 4, [wintypes.BOOL], True)
        _user32.SetWindowPos(self._hwnd, -1, left, top, width, height, 0x0010 | 0x0040)
        _call(self._device, 3, [])

    def _hide(self) -> None:
        self._placed = None
        self._watch([])
        _user32.ShowWindow(self._hwnd, 0)
        _call(self._controller, 4, [wintypes.BOOL], False)

    def _capture(self, result: "Future[bytes]") -> None:
        stream = _stream_of(b"")

        def finished(code: int) -> None:
            try:
                if code < 0:
                    raise WebViewError("no picture of the page")
                result.set_result(_bytes_of(stream))
            except Exception as error:
                result.set_exception(error)
            finally:
                _release(stream)

        # Kept until the page closes: WebView2 still uses the handler after it returns.
        _call(
            self._page, 30, [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p],
            0, stream, self._handler(_IID_ON_CAPTURE, [_HRESULT], finished),
        )

    # ---------------------------------------------------------- the mouse

    def _watch(self, boxes: List[Tuple[float, float, float, float]]) -> None:
        self._boxes = boxes
        if boxes:
            _user32.SetTimer(self._hwnd, _POINTER_TIMER, _POINTER_MS, None)
        else:
            _user32.KillTimer(self._hwnd, _POINTER_TIMER)
            self._dragging = False
            self._take(False)

    def _look_at_pointer(self) -> None:
        if self._placed is None:
            return
        (left, top, _, _), scale = self._placed
        point = wintypes.POINT()
        if not _user32.GetCursorPos(ctypes.byref(point)):
            return
        x, y = (point.x - left) / scale, (point.y - top) / scale
        over = any(bx <= x < bx + w and by <= y < by + h for bx, by, w, h in self._boxes)
        self._take(over or self._dragging)

    def _take(self, wanted: bool) -> None:
        if wanted == self._takes_mouse:
            return
        self._takes_mouse = wanted
        style = _user32.GetWindowLongPtrW(self._hwnd, -20)
        style = style & ~_WS_EX_TRANSPARENT if wanted else style | _WS_EX_TRANSPARENT
        _user32.SetWindowLongPtrW(self._hwnd, -20, style)
        if not wanted:
            self._mouse(0x02A3, 0, 0, wintypes.POINT(0, 0))

    def _mouse(self, kind: int, keys: int, data: int, point: Any) -> None:
        _call(
            self._composition, 5, [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.POINT],
            kind, keys, data & 0xFFFFFFFF, point,
        )

    def _window(self, hwnd: Any, message: int, wparam: int, lparam: int) -> int:
        try:
            if message == _WM_WORK:
                self._drain()
                return 0
            if message == _WM_TIMER:
                self._look_at_pointer()
                return 0
            if message == 0x0084:  # what is under the mouse
                return 1 if self._takes_mouse else -1
            if message == 0x0021:  # a click never takes the focus
                return 3
            if message == 0x0020 and self._takes_mouse and lparam & 0xFFFF == 1:
                cursor = _pointer_from(self._composition, 7)
                if cursor:
                    _user32.SetCursor(cursor)
                    return 1
            if message in _MOUSE and self._composition:
                point = wintypes.POINT(_signed(lparam), _signed(lparam >> 16))
                data = 0
                if message == 0x020A:
                    _user32.ScreenToClient(hwnd, ctypes.byref(point))
                    data = _signed(wparam >> 16)
                elif message == 0x0201:
                    self._dragging = True
                    _user32.SetCapture(hwnd)
                elif message == 0x0202:
                    self._dragging = False
                    _user32.ReleaseCapture()
                self._mouse(message, wparam & 0xFFFF, data, point)
                return 0
            if message == _WM_DESTROY:
                _user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return _user32.DefWindowProcW(hwnd, message, wparam, lparam)

    # ---------------------------------------------------------- the end

    def _shut(self) -> None:
        if self._hwnd:
            _user32.DestroyWindow(self._hwnd)

    def _let_go(self) -> None:
        if self._controller:
            try:
                _call(self._controller, 24, [])
            except Exception:
                pass
        for name in (
            "_page", "_controller", "_composition", "_environment", "_visual", "_target", "_device"
        ):
            pointer = getattr(self, name)
            setattr(self, name, 0)
            _release(pointer)
        hwnd, self._hwnd = self._hwnd, 0
        if hwnd:
            _user32.DestroyWindow(hwnd)


def _signed(value: int) -> int:
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def _stream_of(body: bytes) -> int:
    out = ctypes.c_void_p()
    if _ole32.CreateStreamOnHGlobal(None, True, ctypes.byref(out)) < 0 or not out.value:
        raise WebViewError("no memory for the page")
    if body:
        written = wintypes.ULONG()
        _call(
            out.value, 4, [ctypes.c_char_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)],
            body, len(body), ctypes.byref(written),
        )
        _seek(out.value, 0)
    return out.value


def _seek(stream: int, origin: int) -> int:
    place = ctypes.c_uint64()
    _call(
        stream, 5, [ctypes.c_int64, wintypes.DWORD, ctypes.POINTER(ctypes.c_uint64)],
        0, origin, ctypes.byref(place),
    )
    return place.value


def _bytes_of(stream: int) -> bytes:
    size = _seek(stream, 2)
    _seek(stream, 0)
    buffer = ctypes.create_string_buffer(size)
    read = wintypes.ULONG()
    _call(
        stream, 3, [ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)],
        buffer, size, ctypes.byref(read),
    )
    return buffer.raw[: read.value]
