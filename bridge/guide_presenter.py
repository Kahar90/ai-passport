"""Read-only guide cue presentation and interruptible Ask voice.

The presenter keeps OS access lazy so importing the launcher stays light and
tests can inject every dependency.  Cue lookups run on a worker; ink is only
shown on the UI scheduler after the generation, foreground window and bounds
still match.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any, Callable, Optional, Tuple

CUE_TIMEOUT_MS = 60000
CUE_POLL_MS = 150
LOOK_AGAIN_MS = 400
Rect = Tuple[int, int, int, int]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_rect(value: Any) -> Optional[Rect]:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        return None
    values = []
    for item in value:
        if not _is_int(item):
            return None
        values.append(int(item))
    left, top, right, bottom = values
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _lazy_locate(*args: Any) -> Optional[Rect]:
    from bridge import guide_find

    return guide_find.locate(*args)


def _committed(hwnd: int) -> bool:
    """True when Enter or Tab is down or was pressed since the last look while the guided
    window is in front. Which other keys the user presses is never read, and no keyboard
    hook is installed."""

    if os.name != "nt":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    pressed = any(user32.GetAsyncKeyState(key) & 0x8001 for key in (0x0D, 0x09))
    root = lambda window: user32.GetAncestor(ctypes.c_void_p(window), 2)  # GA_ROOT
    return pressed and bool(hwnd) and root(user32.GetForegroundWindow()) == root(hwnd)


def _lazy_capture(hwnd: int) -> Optional[bytes]:
    from bridge.screen import capture_window

    shot = capture_window(hwnd)
    return shot.data if shot is not None else None


def _lazy_foreground() -> int:
    from bridge.companion import _foreground_window

    return _foreground_window()


def _lazy_window_rect(hwnd: int) -> Optional[Rect]:
    from bridge.screen import window_rect

    return window_rect(hwnd)


def _lazy_work_area(bounds: Optional[Rect] = None) -> Rect:
    from bridge.companion import _work_area_for

    return _work_area_for(bounds)


def _default_ink_factory(root: Any, scale: float) -> Any:
    from bridge.guide_ink import GuideInk

    return GuideInk(root, scale)


def _default_voice_factory() -> Any:
    from bridge.guide_voice import GuideVoice

    return GuideVoice()


def _default_focus(hwnd: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return False
        # An open dialog blocks its window, so go back to the dialog.
        user32.GetLastActivePopup.argtypes = [wintypes.HWND]
        user32.GetLastActivePopup.restype = wintypes.HWND
        hwnd = user32.GetLastActivePopup(hwnd) or hwnd
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


def _default_spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="guide-locate", daemon=True).start()


class _MouseInputWatcher:
    """Passively watch mouse presses and wheel scrolls while a cue is shown.

    The low-level hook only records a tiny click/scroll signal, always forwards
    the event with CallNextHookEx and never installs a keyboard hook or stores
    clicks after a cue ends.  The hook is live only for one cue at a time.
    """

    _MAX_EVENTS = 16

    def __init__(self) -> None:
        self._events: list = []
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._active = False
        self._hook: Any = None
        self._callback: Any = None

    def start(self) -> None:
        if os.name != "nt" or self._thread is not None:
            return
        self._active = True
        self._ready.clear()
        with self._lock:
            self._events.clear()
        thread = threading.Thread(
            target=self._run, name="guide-mouse-watch", daemon=True
        )
        self._thread = thread
        try:
            thread.start()
        except Exception:
            self._thread = None
            self._active = False
            return
        self._ready.wait(0.5)

    def _run(self) -> None:
        self._thread_id = 0
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class _Point(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            class _Mouse(ctypes.Structure):
                _fields_ = [
                    ("pt", _Point),
                    ("mouseData", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("extra", ctypes.c_void_p),
                ]

            hook_proc = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
            )
            user32.SetWindowsHookExW.argtypes = [
                ctypes.c_int,
                hook_proc,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.CallNextHookEx.restype = ctypes.c_ssize_t
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.UnhookWindowsHookEx.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = [
                ctypes.c_void_p,
                wintypes.HWND,
                wintypes.UINT,
                wintypes.UINT,
            ]
            user32.GetMessageW.restype = ctypes.c_int
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD
            kernel32.PostThreadMessageW.argtypes = [
                wintypes.DWORD,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            kernel32.PostThreadMessageW.restype = wintypes.BOOL

            self._thread_id = int(kernel32.GetCurrentThreadId())

            def proc(code: int, message: int, data: int) -> int:
                try:
                    if code >= 0 and self._active:
                        if message in (0x0201, 0x0204, 0x0207):
                            info = ctypes.cast(
                                ctypes.c_void_p(data), ctypes.POINTER(_Mouse)
                            ).contents
                            event = ("click", int(info.pt.x), int(info.pt.y))
                            with self._lock:
                                if len(self._events) < self._MAX_EVENTS:
                                    self._events.append(event)
                        elif message in (0x020A, 0x020E):
                            with self._lock:
                                if len(self._events) < self._MAX_EVENTS:
                                    self._events.append(("scroll",))
                except Exception:
                    pass
                return user32.CallNextHookEx(None, code, message, data)

            callback = hook_proc(proc)
            self._callback = callback
            hook = user32.SetWindowsHookExW(14, callback, None, 0)
            if not hook:
                return
            self._hook = hook
            self._ready.set()
            msg = wintypes.MSG()
            while self._active:
                if int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0)) <= 0:
                    break
        except Exception:
            pass
        finally:
            self._ready.set()
            hook = self._hook
            self._hook = None
            if hook:
                try:
                    ctypes.WinDLL("user32").UnhookWindowsHookEx(hook)
                except Exception:
                    pass
            self._callback = None
            self._active = False
            if self._thread is threading.current_thread():
                self._thread = None

    def drain(self) -> list:
        with self._lock:
            events = self._events
            self._events = []
        return events

    def stop(self) -> None:
        self._active = False
        with self._lock:
            self._events = []
        thread_id = self._thread_id
        if thread_id and os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW.argtypes = [
                    wintypes.DWORD,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(
                    wintypes.DWORD(thread_id),
                    0x0012,
                    wintypes.WPARAM(0),
                    wintypes.LPARAM(0),
                )
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(0.3)
        if self._thread is thread:
            self._thread = None
        self._thread_id = 0


class GuidePresenter:
    """Show one located guide cue at a time and optionally speak answers."""

    def __init__(
        self,
        root: Any = None,
        scale: float = 1.0,
        *,
        schedule: Optional[Callable[[Callable[[], None]], None]] = None,
        after: Optional[Callable[[int, Callable[[], None]], Any]] = None,
        cancel: Optional[Callable[[Any], None]] = None,
        voice_enabled: Optional[Callable[[], bool]] = None,
        ink_factory: Optional[Callable[[Any, float], Any]] = None,
        voice_factory: Optional[Callable[[], Any]] = None,
        locate: Optional[Callable[[int, str, Rect, bytes], Optional[Rect]]] = None,
        capture: Optional[Callable[[int], Optional[bytes]]] = None,
        foreground: Optional[Callable[[], int]] = None,
        window_rect: Optional[Callable[[int], Optional[Rect]]] = None,
        work_area: Optional[Callable[[Optional[Rect]], Rect]] = None,
        focus_window: Optional[Callable[[int], bool]] = None,
        watcher_factory: Optional[Callable[[], Any]] = None,
        spawn: Optional[Callable[[Callable[[], None]], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
        on_target: Optional[Callable[[Rect], None]] = None,
        on_press: Optional[Callable[[], None]] = None,
        committed: Optional[Callable[[int], bool]] = None,
        timeout_ms: int = CUE_TIMEOUT_MS,
        poll_ms: int = CUE_POLL_MS,
    ) -> None:
        self._root = root
        self._scale = float(scale or 1.0)
        self._schedule = schedule
        if after is None and root is not None:
            after = getattr(root, "after", None)
        if cancel is None and root is not None:
            cancel = getattr(root, "after_cancel", None)
        self._after = after
        self._cancel = cancel
        self._voice_enabled = voice_enabled
        self._ink_factory = ink_factory or _default_ink_factory
        self._voice_factory = voice_factory or _default_voice_factory
        self._locate = locate or _lazy_locate
        self._capture = capture or _lazy_capture
        self._foreground = foreground or _lazy_foreground
        self._window_rect = window_rect or _lazy_window_rect
        self._work_area = work_area or _lazy_work_area
        self._focus_window = focus_window or _default_focus
        self._watcher_factory = watcher_factory
        self._spawn = spawn or _default_spawn
        self._clock = clock or time.monotonic
        self._on_target = on_target if callable(on_target) else None
        self._on_press = on_press
        self._committed = committed or _committed
        self._timeout_ms = max(1, int(timeout_ms))
        self._poll_ms = max(1, int(poll_ms))
        self._lock = threading.RLock()
        self._generation = 0
        self._active: Optional[dict] = None
        self._timer: Any = None
        self._ink: Any = None
        self._ink_failed = False
        self._voice: Any = None
        self._voice_failed = False
        self._watch: Any = None
        self._closed = False

    def _ui(self, work: Callable[[], None]) -> None:
        schedule = self._schedule
        if callable(schedule):
            try:
                schedule(work)
                return
            except Exception:
                pass
        root = self._root
        if root is not None:
            try:
                root.after(0, work)
                return
            except Exception:
                pass
        work()

    def _later(self, delay_ms: int, work: Callable[[], None]) -> Any:
        after = self._after
        if not callable(after):
            return None
        try:
            return after(max(1, int(delay_ms)), work)
        except Exception:
            return None

    def _cancel_later(self, handle: Any) -> None:
        if handle is None or not callable(self._cancel):
            return
        try:
            self._cancel(handle)
        except Exception:
            pass

    def _enabled(self) -> bool:
        callback = self._voice_enabled
        if callback is None:
            return False
        try:
            if callable(callback):
                return bool(callback())
            return bool(callback)
        except Exception:
            return False

    def foreground(self) -> int:
        try:
            value = self._foreground()
        except Exception:
            return 0
        return int(value) if _is_int(value) else 0

    def active_hwnd(self) -> int:
        with self._lock:
            info = self._active
            if info is None:
                return 0
            return int(info["hwnd"])

    def _same_target(self, info: dict) -> bool:
        try:
            if self.foreground() != info["hwnd"]:
                return False
            rect = _valid_rect(self._window_rect(info["hwnd"]))
        except Exception:
            return False
        return rect == info["bounds"]

    def _current(self, token: int, info: dict) -> bool:
        with self._lock:
            return token == self._generation and self._active is info

    def _valid_now(self, token: int, info: dict) -> bool:
        if self._closed or not self._current(token, info):
            return False
        return self._same_target(info)

    @staticmethod
    def _parse_frame(frame: Any) -> Optional[Tuple[int, Rect, bytes]]:
        if not isinstance(frame, (tuple, list)) or len(frame) != 3:
            return None
        hwnd, bounds, image = frame
        if not _is_int(hwnd) or hwnd <= 0:
            return None
        rect = _valid_rect(bounds)
        if rect is None:
            return None
        if not isinstance(image, (bytes, bytearray, memoryview)):
            return None
        data = bytes(image)
        if not data:
            return None
        return int(hwnd), rect, data

    def present(
        self,
        result: Any,
        conversation: Any = None,
        caption: Optional[str] = None,
    ) -> bool:
        if self._closed:
            return False
        frame = getattr(result, "guide_frame", None)
        guide = getattr(result, "guide", None)
        if guide is None and conversation is not None:
            turns = getattr(conversation, "turns", ())
            if turns:
                guide = getattr(turns[-1], "guide", None)
        parsed = self._parse_frame(frame)
        label = getattr(guide, "label", None)
        spot = getattr(guide, "spot", None)
        listed = _valid_rect(getattr(guide, "rect", None))
        if parsed is None or not isinstance(label, str) or not (label.strip() or spot):
            self.clear_cue()
            return False
        hwnd, bounds, image = parsed
        style = getattr(guide, "style", "ring")
        if not isinstance(style, str) or not style:
            style = "ring"
        step = getattr(guide, "number", 0)
        if not _is_int(step):
            step = 0
        text = caption if isinstance(caption, str) else ""
        hint: Tuple[Any, ...] = ()
        if listed:
            hint = (((listed[0] + listed[2]) // 2, (listed[1] + listed[3]) // 2), text)
        elif spot:
            left, top, right, bottom = bounds
            near = (
                left + (right - left) * spot[0] // 1000,
                top + (bottom - top) * spot[1] // 1000,
            )
            hint = (near, text)
        self.clear_cue()
        with self._lock:
            self._generation += 1
            token = self._generation
            info = {
                "token": token,
                "hwnd": hwnd,
                "bounds": bounds,
                "label": label,
                "caption": text,
                "style": style,
                "step": int(step),
                "rect": None,
                "deadline": 0.0,
                "hint": hint,
                # A typing step starts with the click into the field and ends with one elsewhere
                # once the field shows something new.
                "typing": bool(getattr(guide, "typing", "")),
                "in_field": False,
                "image": image,
            }
            self._active = info
        return self._search(token, info, image, listed)

    def _search(
        self,
        token: int,
        info: dict,
        image: Optional[bytes] = None,
        listed: Optional[Rect] = None,
    ) -> bool:
        """Find the control and show the pointer on it. A control picked from the
        list is where the list said, unless the window has changed there since.
        The new picture for that comparison stays on this computer."""

        from bridge.screen import unchanged_at

        def work() -> None:
            try:
                if not self._valid_now(token, info):
                    self._discard_async(token, info)
                    return
                self._ensure_watcher()
                hwnd, bounds = info["hwnd"], info["bounds"]
                now = self._capture(hwnd)
                picture = now or image
                if listed and image and now and unchanged_at(image, now, bounds, listed):
                    valid: Optional[Rect] = listed
                else:
                    valid = _valid_rect(
                        picture and self._locate(hwnd, info["label"], bounds, picture, *info["hint"])
                    )
                if info.get("was") and now and valid != info["was"]:
                    # The step's picture doesn't show the field where it has moved to.
                    info["image"] = now
                if (
                    valid is None
                    or not self._inside(valid, bounds)
                    or not self._valid_now(token, info)
                ):
                    self._discard_async(token, info)
                    return
                self._ui(lambda: self._show_rect(token, info, valid))
            except Exception:
                self._discard_async(token, info)

        try:
            self._spawn(work)
        except Exception:
            self.clear_cue()
            return False
        return True

    def _look_again(self, token: int, info: dict) -> None:
        """Scrolling or clicking elsewhere in the window, such as to select cells,
        keeps the step. It can move or cover the control, so find it again."""
        with self._lock:
            if not self._current(token, info):
                return
            self._generation += 1
            token = self._generation
            info = dict(info, token=token, rect=None, was=info.get("rect"))
            self._active = info
        self._cancel_timer()
        if self._ink is not None:
            self._ink.clear()
        self._later(LOOK_AGAIN_MS, lambda: self._search(token, info))

    @staticmethod
    def _inside(rect: Rect, bounds: Rect) -> bool:
        return (
            rect[0] >= bounds[0]
            and rect[1] >= bounds[1]
            and rect[2] <= bounds[2]
            and rect[3] <= bounds[3]
        )

    def _show_rect(self, token: int, info: dict, rect: Rect) -> None:
        if not self._current(token, info):
            return
        # A press can open a dialog, which then is in front, so it counts first.
        ended_by = self._input_ends(rect)
        if ended_by in ("press", "through") and info["typing"]:
            info["in_field"] = True
        elif ended_by:
            self._end_cue(token, info, ended_by)
            return
        if not self._valid_now(token, info):
            self.clear_cue()
            return
        ink = self._ensure_ink()
        if ink is None:
            self.clear_cue()
            return
        try:
            work = _valid_rect(self._work_area(rect))
        except Exception:
            work = None
        if work is None:
            self.clear_cue()
            return
        try:
            ink.show(
                rect,
                info["caption"],
                work,
                style=info["style"],
                step=info["step"],
            )
        except Exception:
            self.clear_cue()
            return
        with self._lock:
            if not self._current(token, info):
                return
            info["rect"] = rect
            info["deadline"] = info["deadline"] or self._clock() + self._timeout_ms * (3 if info["typing"] else 1) / 1000.0
        self._ensure_watcher()
        self._notify_target(rect)
        self._cancel_timer()
        if ended_by == "through":
            self._end_cue(token, info, "away")
            return
        self._timer = self._later(
            self._poll_ms, lambda: self._on_timer(token, info)
        )

    def _discard_async(self, token: int, info: dict) -> None:
        with self._lock:
            if token != self._generation or self._active is not info:
                return
            self._generation += 1
            discard_token = self._generation
            self._active = None

        def work() -> None:
            with self._lock:
                if discard_token != self._generation:
                    return
            self._clear_now()

        self._ui(work)

    def _notify_target(self, rect: Rect) -> None:
        callback = self._on_target
        if not callable(callback):
            return
        try:
            callback(rect)
        except Exception:
            pass

    def _on_timer(self, token: int, info: dict) -> None:
        self._timer = None
        if self._closed or not self._current(token, info):
            return
        rect = info.get("rect")
        if rect is None:
            return
        if self._clock() >= info.get("deadline", 0.0):
            # Text typed without Enter, Tab or a click away still counts once the time is up, and
            # so does a click into the field or a field that moved: the next look shows what is in it.
            typed = info["typing"] and (info["in_field"] or bool(info.get("was")) or self._field_changed(info, unknown=False))
            self.clear_cue()
            if typed and self._on_press is not None:
                self._on_press()
            return
        ended_by = self._input_ends(rect)
        if ended_by:
            self._end_cue(token, info, ended_by)
            return
        # Typing into a field that already had the focus ends with Enter or Tab, without a click.
        if info["typing"] and self._committed(info["hwnd"]) and self._field_changed(info):
            self.clear_cue()
            if self._on_press is not None:
                self._on_press()
            return
        if not self._same_target(info):
            self.clear_cue()
            return
        self._timer = self._later(
            self._poll_ms, lambda: self._on_timer(token, info)
        )

    def _end_cue(self, token: int, info: dict, ended_by: str) -> None:
        if ended_by == "through":
            info["in_field"] = info["in_field"] or info["typing"]
            ended_by = "away" if info["typing"] else "press"
        if info["typing"] and ended_by == "press":
            info["in_field"] = True
            self._timer = self._later(self._poll_ms, lambda: self._on_timer(token, info))
            return
        # A click into the field can come before the watcher starts, so a field that shows
        # something new ends the step on a click away even without one seen.
        if info["typing"] and ended_by == "away" and not info["in_field"] and self._field_changed(info, unknown=False):
            ended_by = "press"
        if info["in_field"] and ended_by == "away":
            if not self._field_changed(info):
                self._timer = self._later(self._poll_ms, lambda: self._on_timer(token, info))
                return
            ended_by = "press"
        if ended_by != "press" and self._same_target(info):
            self._look_again(token, info)
            return
        self.clear_cue()
        if ended_by == "press" and self._on_press is not None:
            self._on_press()

    def _field_changed(self, info: dict, unknown: bool = True) -> bool:
        """False when the field still looks as it did in the step's picture, so nothing was typed.
        ``unknown`` when that can't be told."""

        from bridge.screen import field_changed

        image, rect = info.get("image"), info.get("rect")
        try:
            now = self._capture(info["hwnd"])
            if not (image and now and rect):
                return unknown
            return field_changed(image, now, info["bounds"], rect)
        except Exception:
            return unknown

    def _input_ends(self, rect: Rect) -> str:
        """Say what the user did since the last look: "press" for a click on the
        control, "through" for one followed by a click elsewhere, "scroll", "away"
        for a click elsewhere, or nothing."""
        watch = self._watch
        drain = getattr(watch, "drain", None)
        if not callable(drain):
            return ""
        try:
            events = list(drain() or ())
        except Exception:
            return ""
        ended_by, pressed = "", False
        for event in events:
            if not isinstance(event, (tuple, list)) or not event:
                continue
            if event[0] == "scroll":
                ended_by = ended_by or "scroll"
            elif event[0] in ("click", "press"):
                if (
                    len(event) >= 3
                    and _is_int(event[1])
                    and _is_int(event[2])
                    and rect[0] <= event[1] < rect[2]
                    and rect[1] <= event[2] < rect[3]
                ):
                    pressed = True
                elif pressed:
                    return "through"
                else:
                    ended_by = ended_by or "away"
        return "press" if pressed else ended_by

    def _ensure_watcher(self) -> None:
        if self._watch is not None:
            return
        self._start_watcher()

    def _start_watcher(self) -> None:
        self._stop_watcher()
        factory = self._watcher_factory
        if factory is None:
            if os.name != "nt":
                return
            factory = _MouseInputWatcher
        try:
            watch = factory()
            if watch is None:
                return
            start = getattr(watch, "start", None)
            if callable(start):
                start()
            self._watch = watch
        except Exception:
            self._watch = None

    def _stop_watcher(self) -> None:
        watch = self._watch
        self._watch = None
        if watch is None:
            return
        stop = getattr(watch, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass

    def _cancel_timer(self) -> None:
        handle = self._timer
        self._timer = None
        self._cancel_later(handle)

    def _ensure_ink(self) -> Any:
        if self._ink is not None:
            return self._ink
        if self._ink_failed:
            return None
        try:
            self._ink = self._ink_factory(self._root, self._scale)
        except Exception:
            self._ink_failed = True
            self._ink = None
        return self._ink

    def _clear_now(self) -> None:
        with self._lock:
            self._generation += 1
            self._active = None
        self._cancel_timer()
        self._stop_watcher()
        ink = self._ink
        if ink is not None:
            clear = getattr(ink, "clear", None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    pass

    def clear_cue(self) -> None:
        self._clear_now()

    def cancel_cue(self) -> None:
        """Invalidate any pending cue from any thread and clear ink on the UI."""

        with self._lock:
            self._generation += 1
            token = self._generation
            self._active = None
        self._stop_watcher()

        def work() -> None:
            with self._lock:
                if token != self._generation:
                    return
            self._clear_now()

        self._ui(work)

    def restore_focus(self, hwnd: Any, own_hwnds: Any = ()) -> bool:
        if self._closed or not _is_int(hwnd) or hwnd <= 0:
            return False
        if own_hwnds:
            try:
                own = {int(item) for item in own_hwnds if _is_int(item) and item > 0}
            except Exception:
                own = set()
            if not own or self.foreground() not in own:
                return False
        try:
            return bool(self._focus_window(hwnd))
        except Exception:
            return False

    def speak(self, text: Any) -> None:
        if self._closed or not self._enabled():
            return
        if not isinstance(text, str) or not text.strip():
            return
        voice = self._ensure_voice()
        if voice is None:
            return
        try:
            voice.speak(text)
        except Exception:
            pass

    def _ensure_voice(self) -> Any:
        if self._voice is not None:
            return self._voice
        if self._voice_failed:
            return None
        try:
            self._voice = self._voice_factory()
        except Exception:
            self._voice_failed = True
            self._voice = None
        return self._voice

    def stop_voice(self) -> None:
        voice = self._voice
        if voice is None:
            return
        stop = getattr(voice, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass

    def is_speaking(self) -> bool:
        voice = self._voice
        if voice is None:
            return False
        check = getattr(voice, "is_speaking", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:
            return False

    def close(self) -> None:
        self._closed = True
        self._clear_now()
        ink, self._ink = self._ink, None
        if ink is not None:
            close = getattr(ink, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self.stop_voice()
        voice, self._voice = self._voice, None
        if voice is not None:
            close = getattr(voice, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


__all__ = ["CUE_POLL_MS", "CUE_TIMEOUT_MS", "GuidePresenter"]
