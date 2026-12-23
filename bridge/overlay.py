"""Dark, non-activating dictation pill and its pure display model.

The pipeline publishes an immutable progress snapshot from
``bridge.progress.DictationProgress``.  This module only reads that contract on
the Tk thread; it never receives or displays transcript text.
"""

from __future__ import annotations

import ctypes
import math
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from . import controls
from .progress import OUTCOMES

if TYPE_CHECKING:
    from .progress import DictationProgress

# A2 stage-timer design colors.
BACKGROUND = "#142036"
BORDER = "#3d4a61"
TEXT = "#ffffff"
PREVIOUS = "#cfdaea"
TIMER_TRANSCRIBE = "#a4d9ff"
TIMER_POLISH = "#d4c3ff"
RECORDING = "#ff5c5c"
TIMER_RECORDING = "#ff9a9a"
OK = "#6be3b6"
WARN = "#ffd397"
SPIN_RING = "#637189"
SPIN_TRANSCRIBE = "#94d9ff"
SPIN_POLISH = "#cfadff"
SEPARATOR = "#5a687f"
BUTTON_FILL = "#243653"
BUTTON_HOVER = "#2f4568"
BUTTON_BORDER = "#4c607f"
TRANSPARENT = "#010203"

TYPED_MS = 2000
# Recovery messages stay up long enough to read the next step.
RECOVERY_MS = 4500
SPIN_FPS = 60
SPIN_MS = 1000.0 / SPIN_FPS
SPIN_PERIOD_S = 1.0
SPIN_FRAMES = 60
SPIN_FRAME_STEP_DEG = 360.0 / SPIN_FRAMES
FADE_MS = 140
FADE_FRAME_MS = 1000.0 / SPIN_FPS
FADE_FROM = 0.35
TRANSITION_MS = 150
TRANSITION_FRAME_MS = 1000.0 / SPIN_FPS
# Aliases used by callers that describe the transcribing -> polishing motion.
REVEAL_MS = TRANSITION_MS
REVEAL_FRAME_MS = TRANSITION_FRAME_MS
PROGRESS_TICK_MS = 100
SUPERSAMPLE = 4

ORIGINAL_OUTCOMES = frozenset(("fallback", "skipped", "timeout"))
RECORDING_PHASES = frozenset(("recording", "recording_edit"))
EDIT_ACTIVE_PHASES = frozenset(("edit_transcribing", "applying", "thinking"))
EDIT_DONE_PHASES = frozenset(("edited", "edit_failed"))
PHASES = frozenset(
    ("idle", "recording", "recording_edit", "transcribing", "polishing", "typed", "failed")
) | EDIT_ACTIVE_PHASES | EDIT_DONE_PHASES

# Finished voice edits: (pill label, pill hint, warning, home detail, outcome).
EDIT_RESULTS = {
    "updated": ("Updated", "", False, "Replaced the selected text.", "Updated"),
    "answered": (
        "Answer ready",
        "On screen",
        False,
        "The answer is shown on the computer.",
        "Answered",
    ),
    "copied": (
        "Edit ready",
        "Copy it from the tray",
        True,
        "The text could not be replaced. Choose Copy last edit in the tray.",
        "Ready to copy",
    ),
    "select_text": (
        "Select text first",
        "then hold \u25bc",
        True,
        "Nothing was selected. Select the text, then hold \u25bc and speak.",
        "No selection",
    ),
    "error": (
        "Edit failed",
        "Press \u25bc to retry",
        True,
        "Nothing was changed. Press \u25bc to try again.",
        "Failed",
    ),
    "hermes_offline": (
        "Hermes is offline",
        "Start Hermes Desktop, then try again",
        True,
        "Hermes is offline. Start Hermes Desktop, then try again.",
        "Hermes offline",
    ),
    "no_speech": (
        "No words heard",
        "Hold \u25bc and try again",
        True,
        "Nothing was sent. Hold \u25bc and say it again.",
        "No words",
    ),
    "hermes_failed": (
        "No answer",
        "Hermes couldn't finish. Try again",
        True,
        "Hermes couldn't finish this one. Try again.",
        "No answer",
    ),
}

OUTCOME_LABELS = {
    "empty": "Empty",
    "polished": "Polished",
    "skipped": "Skipped",
    "timeout": "Timed out",
    "fallback": "Fallback",
    "off": "Off",
}

_IS_WINDOWS = sys.platform == "win32"
_winmm: Any = None

if _IS_WINDOWS:
    from ctypes import wintypes

    try:
        _winmm = ctypes.windll.winmm
        _winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
        _winmm.timeBeginPeriod.restype = wintypes.UINT
        _winmm.timeEndPeriod.argtypes = [wintypes.UINT]
        _winmm.timeEndPeriod.restype = wintypes.UINT
    except (AttributeError, OSError):
        _winmm = None

    _user32 = ctypes.windll.user32
    _GWL_EXSTYLE = -20
    _GWLP_WNDPROC = -4
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_NOACTIVATE = 0x08000000
    _WM_MOUSEACTIVATE = 0x0021
    _MA_NOACTIVATE = 3
    _SW_SHOWNOACTIVATE = 4
    _SPI_GETWORKAREA = 0x0030
    _MONITOR_DEFAULTTOPRIMARY = 1
    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(
        _LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL

    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.SetWindowLongPtrW.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_ssize_t,
    ]
    _user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.CallWindowProcW.argtypes = [
        ctypes.c_void_p,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.CallWindowProcW.restype = _LRESULT
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.SystemParametersInfoW.argtypes = [
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    _user32.SystemParametersInfoW.restype = wintypes.BOOL


def enable_dpi_awareness() -> None:
    """Make text sharp before Tk creates its first window on Windows."""

    if not _IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def _begin_timer_period() -> bool:
    """Request 1ms Windows timer resolution for the active spinner."""

    if _winmm is None:
        return False
    try:
        return int(_winmm.timeBeginPeriod(1)) == 0
    except Exception:
        return False


def _end_timer_period() -> None:
    if _winmm is None:
        return
    try:
        _winmm.timeEndPeriod(1)
    except Exception:
        pass


@dataclass(frozen=True)
class PillView:
    """What the pill shows for one snapshot.  It contains no transcript."""

    visible: bool
    stage: str
    previous: str = ""
    label: str = ""
    timer: str = ""
    warning: bool = False
    show_skip: bool = False
    job_id: int = 0
    outcome: str = ""
    # How long a finished pill stays up; 0 keeps the standard TYPED_MS hold.
    hold_ms: int = 0


@dataclass(frozen=True)
class BreakdownView:
    """The live/last stage breakdown mirrored on the Passport window."""

    phase: str
    outcome: str
    heading: str
    total: str
    detail: str
    outcome_label: str
    transcription: str
    polishing: str
    transcription_icon: str
    polishing_icon: str
    live: bool
    transcription_label: str = "Transcription \u00b7 Local"
    polishing_label: str = "Polishing \u00b7 DeepSeek"


def _field(snapshot: Any, name: str, default: Any) -> Any:
    if snapshot is None:
        return default
    try:
        return getattr(snapshot, name, default)
    except Exception:
        return default


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number) or number < 0.0:
        return 0.0
    return number


def _seconds(value: Any) -> str:
    return f"{int(math.floor(_number(value)))}s"


def _phase(snapshot: Any) -> str:
    value = _field(snapshot, "phase", "idle")
    return value if isinstance(value, str) and value in PHASES else "idle"


def _outcome(snapshot: Any) -> str:
    value = _field(snapshot, "outcome", "")
    return value if isinstance(value, str) and value in OUTCOMES else ""


def _job_id(snapshot: Any) -> int:
    value = _field(snapshot, "job_id", 0)
    try:
        job_id = int(value)
    except (TypeError, ValueError):
        return 0
    return job_id if job_id >= 0 else 0


def pill_view(snapshot: Any) -> PillView:
    """Map a progress snapshot to the A2 pill without touching transcript text."""

    phase = _phase(snapshot)
    job_id = _job_id(snapshot)
    outcome = _outcome(snapshot)
    if phase in RECORDING_PHASES:
        return PillView(
            visible=True,
            stage=phase,
            label="Listening" if phase == "recording_edit" else "Recording",
            timer=_seconds(_field(snapshot, "total_s", 0.0)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase == "transcribing":
        return PillView(
            visible=True,
            stage="transcribing",
            label="Transcribing",
            timer=_seconds(_field(snapshot, "transcription_s", 0.0)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase == "polishing":
        return PillView(
            visible=True,
            stage="polishing",
            previous=f"Transcribed {_seconds(_field(snapshot, 'transcription_s', 0.0))}",
            label="Polishing",
            timer=_seconds(_field(snapshot, "polishing_s", 0.0)),
            show_skip=bool(_field(snapshot, "can_skip", False)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase == "edit_transcribing" and outcome == "waiting":
        return PillView(
            visible=True,
            stage="transcribing",
            label="Next in line",
            job_id=job_id,
            outcome=outcome,
        )
    if phase == "edit_transcribing":
        return PillView(
            visible=True,
            stage="transcribing",
            label="Transcribing command",
            timer=_seconds(_field(snapshot, "transcription_s", 0.0)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase in ("applying", "thinking"):
        return PillView(
            visible=True,
            stage="polishing",
            previous=f"Command {_seconds(_field(snapshot, 'transcription_s', 0.0))}",
            label="Applying edit" if phase == "applying" else "Thinking",
            timer=_seconds(_field(snapshot, "polishing_s", 0.0)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase in EDIT_DONE_PHASES:
        label, hint, warning, _detail, _name = _edit_result(outcome)
        return PillView(
            visible=True,
            stage="typed",
            label=label,
            timer=hint or f"{_seconds(_field(snapshot, 'total_s', 0.0))} total",
            warning=warning,
            job_id=job_id,
            outcome=outcome,
            hold_ms=RECOVERY_MS if warning else 0,
        )
    if phase == "typed":
        original = outcome in ORIGINAL_OUTCOMES
        return PillView(
            visible=True,
            stage="typed",
            label="Typed original" if original else "Typed",
            timer=f"{_seconds(_field(snapshot, 'total_s', 0.0))} total",
            warning=original,
            job_id=job_id,
            outcome=outcome,
        )
    return PillView(visible=False, stage=phase, job_id=job_id, outcome=outcome)


def breakdown_view(snapshot: Any) -> Optional[BreakdownView]:
    """Map a snapshot to the home-window stage breakdown and outcome."""

    phase = _phase(snapshot)
    if snapshot is None or phase == "idle":
        return None
    outcome = _outcome(snapshot)
    total = f"{_seconds(_field(snapshot, 'total_s', 0.0))} total"
    transcribed = _seconds(_field(snapshot, "transcription_s", 0.0))
    polished = _seconds(_field(snapshot, "polishing_s", 0.0))

    if phase == "recording_edit" or phase in EDIT_ACTIVE_PHASES or phase in EDIT_DONE_PHASES:
        return _edit_breakdown(phase, outcome, snapshot)
    if phase in RECORDING_PHASES:
        editing = phase == "recording_edit"
        elapsed = _seconds(_field(snapshot, "total_s", 0.0))
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Recording edit" if editing else "Recording",
            total=f"{elapsed} total",
            detail=(
                "Listening for your instruction to edit the selection."
                if editing
                else "Listening."
            ),
            outcome_label="In progress",
            transcription=elapsed,
            polishing="Not run",
            transcription_icon="recording",
            polishing_icon="off",
            live=True,
        )
    if phase == "transcribing":
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Transcribing",
            total=total,
            detail="Finishing the transcript on this PC.",
            outcome_label="In progress",
            transcription=transcribed,
            polishing="Pending",
            transcription_icon="spinner",
            polishing_icon="pending",
            live=True,
        )
    if phase == "polishing":
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Polishing",
            total=total,
            detail="Waiting for DeepSeek to return the text.",
            outcome_label="In progress",
            transcription=transcribed,
            polishing=polished,
            transcription_icon="check",
            polishing_icon="spinner",
            live=True,
        )
    if phase == "failed":
        label = OUTCOME_LABELS.get(outcome, "Failed")
        if outcome == "empty":
            detail = "No speech was typed."
        else:
            detail = "Nothing was typed."
        polished_ran = _number(_field(snapshot, "polishing_s", 0.0)) > 0.0
        if outcome == "off":
            polishing_text, polishing_icon = "Off", "off"
        elif polished_ran:
            polishing_text, polishing_icon = polished, "warning"
        else:
            polishing_text, polishing_icon = "Not run", "off"
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Last dictation",
            total=total,
            detail=detail,
            outcome_label=label,
            transcription=transcribed,
            polishing=polishing_text,
            transcription_icon="warning",
            polishing_icon=polishing_icon,
            live=False,
        )

    # phase == "typed"
    if outcome == "polished":
        detail = "Polished and typed at the cursor."
        polishing_icon = "check"
    elif outcome == "off":
        detail = "Typed without polishing."
        polishing_icon = "off"
    elif outcome == "timeout":
        detail = "Polishing timed out. Typed the original."
        polishing_icon = "warning"
    elif outcome == "skipped":
        detail = "Original used. Typed at the cursor."
        polishing_icon = "warning"
    elif outcome == "fallback":
        detail = "Polishing failed. Typed the original."
        polishing_icon = "warning"
    elif outcome == "empty":
        detail = "Nothing was typed."
        polishing_icon = "warning"
    else:
        detail = "Typed at the cursor."
        polishing_icon = "check"
    return BreakdownView(
        phase=phase,
        outcome=outcome,
        heading="Last dictation",
        total=total,
        detail=detail,
        outcome_label=OUTCOME_LABELS.get(outcome, outcome.capitalize() or "Typed"),
        transcription=transcribed,
        polishing="Off" if outcome == "off" else polished,
        transcription_icon="check",
        polishing_icon=polishing_icon,
        live=False,
    )


def _edit_result(outcome: str) -> Tuple[str, str, bool, str, str]:
    label, hint, warning, detail, name = EDIT_RESULTS.get(outcome, EDIT_RESULTS["error"])
    return label, controls.in_words(hint), warning, controls.in_words(detail), name


def _edit_breakdown(phase: str, outcome: str, snapshot: Any) -> BreakdownView:
    """Home-window rows for a voice edit: the spoken command, then the edit."""

    command = _seconds(_field(snapshot, "transcription_s", 0.0))
    applied = _seconds(_field(snapshot, "polishing_s", 0.0))
    total = f"{_seconds(_field(snapshot, 'total_s', 0.0))} total"
    labels = {
        "transcription_label": "Command \u00b7 Local",
        "polishing_label": "Request \u00b7 Hermes",
    }
    if phase == "recording_edit":
        elapsed = _seconds(_field(snapshot, "total_s", 0.0))
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Listening",
            total=f"{elapsed} total",
            detail="Listening for what you want done.",
            outcome_label="In progress",
            transcription=elapsed,
            polishing="Pending",
            transcription_icon="recording",
            polishing_icon="pending",
            live=True,
            **labels,
        )
    if phase == "edit_transcribing":
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Next in line" if outcome == "waiting" else "Transcribing command",
            total=total,
            detail=(
                "Starts when Hermes has finished your last request."
                if outcome == "waiting"
                else "Reading your instruction on this PC."
            ),
            outcome_label="In progress",
            transcription=command,
            polishing="Pending",
            transcription_icon="spinner",
            polishing_icon="pending",
            live=True,
            **labels,
        )
    if phase in ("applying", "thinking"):
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Applying edit" if phase == "applying" else "Thinking",
            total=total,
            detail=(
                "Waiting for Hermes to edit the selection."
                if phase == "applying"
                else "Hermes is working out whether to edit, answer or start a task."
            ),
            outcome_label="In progress",
            transcription=command,
            polishing=applied,
            transcription_icon="check",
            polishing_icon="spinner",
            live=True,
            **labels,
        )
    _label, _hint, warning, detail, name = _edit_result(outcome)
    command_ran = outcome != "select_text"
    edit_ran = _number(_field(snapshot, "polishing_s", 0.0)) > 0.0 or outcome in (
        "updated",
        "answered",
        "copied",
    )
    if edit_ran:
        command_icon = "check"
        edit_text, edit_icon = applied, ("warning" if warning else "check")
    else:
        command_icon = "warning" if command_ran else "off"
        edit_text, edit_icon = "Not run", "off"
    return BreakdownView(
        phase=phase,
        outcome=outcome,
        heading="Last request",
        total=total,
        detail=detail,
        outcome_label=name,
        transcription=command if command_ran else "Not run",
        polishing=edit_text,
        transcription_icon=command_icon,
        polishing_icon=edit_icon,
        live=False,
        **labels,
    )


class _WindowGuard:
    """Keep a Tk toplevel passive on Windows and restore its WndProc on close."""

    def __init__(self) -> None:
        self._entries: List[Tuple[int, Any, int]] = []
        self._handles: List[int] = []
        self._wrapper: Optional[int] = None

    @property
    def wrapper(self) -> Optional[int]:
        return self._wrapper

    def attach(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            return
        try:
            client = int(top.winfo_id())
            parent = int(_user32.GetParent(client) or 0)
        except Exception:
            return
        handles = []
        if parent:
            handles.append(parent)
            self._wrapper = parent
        else:
            self._wrapper = client
        handles.append(client)
        self._handles = handles
        for hwnd in handles:
            try:
                exstyle = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
                _user32.SetWindowLongPtrW(
                    hwnd,
                    _GWL_EXSTYLE,
                    exstyle | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST,
                )
                previous = int(_user32.GetWindowLongPtrW(hwnd, _GWLP_WNDPROC) or 0)
                if not previous:
                    continue
                previous_ref = ctypes.c_void_p(previous)

                def proc(
                    hwnd_arg: Any,
                    message: int,
                    wparam: Any,
                    lparam: Any,
                    _previous: Any = previous_ref,
                ) -> Any:
                    if message == _WM_MOUSEACTIVATE:
                        return _MA_NOACTIVATE
                    return _user32.CallWindowProcW(
                        _previous, hwnd_arg, message, wparam, lparam
                    )

                callback = _WNDPROC(proc)
                self._entries.append((hwnd, callback, previous_ref))
                return_value = _user32.SetWindowLongPtrW(
                    hwnd, _GWLP_WNDPROC, ctypes.cast(callback, ctypes.c_void_p).value
                )
                if not return_value:
                    self._entries.pop()
            except Exception:
                continue

    def show_no_activate(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            try:
                top.deiconify()
            except Exception:
                pass
            return
        hwnd = self._wrapper
        if not hwnd:
            try:
                hwnd = int(_user32.GetParent(top.winfo_id()) or top.winfo_id())
            except Exception:
                hwnd = 0
        if hwnd:
            try:
                _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
                # Keep it topmost without moving, sizing, or activating it.
                _user32.SetWindowPos(
                    hwnd,
                    -1,  # HWND_TOPMOST
                    0,
                    0,
                    0,
                    0,
                    0x0002 | 0x0001 | 0x0010 | 0x0040,
                )
            except Exception:
                pass

    def restore(self) -> None:
        if not _IS_WINDOWS:
            return
        for hwnd, _callback, previous_ref in self._entries:
            try:
                _user32.SetWindowLongPtrW(
                    hwnd, _GWLP_WNDPROC, int(previous_ref.value or 0)
                )
            except Exception:
                pass
        self._entries = []
        self._handles = []


def _work_area(top: tk.Toplevel) -> Tuple[int, int, int, int]:
    """Return the work area (left, top, right, bottom) of the active monitor.

    The active monitor is the one showing the foreground window, which is
    where the user is typing.  The overlay never takes focus, so it is never
    the foreground window itself.
    """

    if _IS_WINDOWS:
        try:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            monitor = _user32.MonitorFromWindow(
                _user32.GetForegroundWindow(), _MONITOR_DEFAULTTOPRIMARY
            )
            if monitor and _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                rect = info.rcWork
                if rect.right > rect.left and rect.bottom > rect.top:
                    return rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass
        try:
            rect = _RECT()
            if _user32.SystemParametersInfoW(
                _SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
            ):
                if rect.right > rect.left and rect.bottom > rect.top:
                    return rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass
    return 0, 0, top.winfo_screenwidth(), top.winfo_screenheight()


def _rgb(color: str) -> Tuple[int, int, int]:
    value = color.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _mix_color(start: str, end: str, amount: float) -> str:
    progress = min(1.0, max(0.0, float(amount)))
    if progress <= 0.0:
        return start
    if progress >= 1.0:
        return end
    r0, g0, b0 = _rgb(start)
    r1, g1, b1 = _rgb(end)
    red = int(round(r0 + (r1 - r0) * progress))
    green = int(round(g0 + (g1 - g0) * progress))
    blue = int(round(b0 + (b1 - b0) * progress))
    return f"#{red:02x}{green:02x}{blue:02x}"


def _spin_frame_number(elapsed: float) -> int:
    return int(math.floor(max(0.0, elapsed) * SPIN_FPS + 0.5))


def _spin_frame_index(elapsed: float) -> int:
    return _spin_frame_number(elapsed) % SPIN_FRAMES


def _spin_angle(elapsed: float) -> float:
    """Spinner angle in degrees for a monotonic time offset."""

    return _spin_frame_index(elapsed) * SPIN_FRAME_STEP_DEG


def _next_spin_delay_ms(start: float, now: float) -> int:
    """Milliseconds to the next absolute spin frame deadline, skipping misses."""

    elapsed = max(0.0, now - start)
    frame = _spin_frame_number(elapsed)
    deadline = start + (frame + 1) / SPIN_FPS
    return max(1, int(math.ceil((deadline - now) * 1000.0)))


def _next_fade_delay_ms(start: float, now: float) -> int:
    """Milliseconds to the next fade frame deadline or the fade end."""

    elapsed_ms = max(0.0, (now - start) * 1000.0)
    frame = int(math.floor(elapsed_ms * SPIN_FPS / 1000.0 + 0.5))
    end = start + FADE_MS / 1000.0
    deadline = min(end, start + (frame + 1) * FADE_FRAME_MS / 1000.0)
    return max(1, int(math.ceil((deadline - now) * 1000.0)))


def _ease_out_cubic(progress: float) -> float:
    clamped = min(1.0, max(0.0, float(progress)))
    return 1.0 - (1.0 - clamped) ** 3


def _next_transition_delay_ms(start: float, now: float) -> int:
    """Milliseconds to the next reveal frame deadline or the reveal end."""

    elapsed_ms = max(0.0, (now - start) * 1000.0)
    frame = int(math.floor(elapsed_ms * SPIN_FPS / 1000.0 + 0.5))
    end = start + TRANSITION_MS / 1000.0
    deadline = min(end, start + (frame + 1) * TRANSITION_FRAME_MS / 1000.0)
    return max(1, int(math.ceil((deadline - now) * 1000.0)))


class OverlayWindow:
    """A dark rounded pill above the taskbar that never takes focus."""

    def __init__(self, ui: Any, on_use_original: Callable[[int], bool]) -> None:
        self._ui = ui
        self._on_use_original = on_use_original
        self._top: Optional[tk.Toplevel] = None
        self._canvas: Optional[tk.Canvas] = None
        self._guard = _WindowGuard()
        self._view: Optional[PillView] = None
        # Work area of the monitor the pill sits on, fixed for one job.
        self._area: Optional[Tuple[int, int, int, int]] = None
        self._spin_after: Optional[str] = None
        self._spin_angle = 0.0
        self._spin_item: Optional[int] = None
        self._spin_color: Optional[str] = None
        self._spin_size = 0
        self._spin_start: Optional[float] = None
        self._timer_period_active = False
        self._fade_after: Optional[str] = None
        self._fade_started = 0.0
        self._transition_after: Optional[str] = None
        self._transition_started = 0.0
        self._transition_active = False
        self._transition_from: Optional[Tuple[int, int, float]] = None
        self._transition_to: Optional[Tuple[int, int, float]] = None
        self._transition_image_keys: List[Tuple[Any, ...]] = []
        self._pill_item: Optional[int] = None
        self._timer_item: Optional[int] = None
        self._label_item: Optional[int] = None
        self._stage_icon_item: Optional[int] = None
        self._prev_check_item: Optional[int] = None
        self._prev_text_item: Optional[int] = None
        self._prev_sep_item: Optional[int] = None
        self._previous_items: List[int] = []
        self._previous_original: Dict[int, Tuple[str, str]] = {}
        self._final_item_coords: Dict[int, Tuple[float, ...]] = {}
        self._transition_layout: Optional[Dict[str, Any]] = None
        self._final_button_box: Optional[Tuple[float, float, float, float]] = None
        self._button_box: Optional[Tuple[float, float, float, float]] = None
        self._button_items: List[int] = []
        self._button_bg_item: Optional[int] = None
        self._button_text_item: Optional[int] = None
        self._button_geometry: Optional[Tuple[int, int, float]] = None
        self._button_job_id: Optional[int] = None
        self._button_hover = False
        self._images: Dict[Tuple[Any, ...], Any] = {}
        self._width = 0
        self._height = 0
        self._font_stage: Optional[tkfont.Font] = None
        self._font_previous: Optional[tkfont.Font] = None
        self._font_timer: Optional[tkfont.Font] = None
        self._font_button: Optional[tkfont.Font] = None
        self._closed = False

    @property
    def visible(self) -> bool:
        return self._view is not None and self._top is not None

    @property
    def view(self) -> Optional[PillView]:
        return self._view

    @property
    def button_visible(self) -> bool:
        return bool(
            self.visible
            and self._view is not None
            and self._view.show_skip
            and self._button_box is not None
        )

    @property
    def transition_active(self) -> bool:
        return self._transition_active

    @property
    def reveal_active(self) -> bool:
        return self._transition_active

    @property
    def _reveal_after(self) -> Optional[str]:
        return self._transition_after

    @_reveal_after.setter
    def _reveal_after(self, value: Optional[str]) -> None:
        self._transition_after = value

    @property
    def _reveal_started(self) -> float:
        return self._transition_started

    @_reveal_started.setter
    def _reveal_started(self, value: float) -> None:
        self._transition_started = value

    def _ensure_window(self) -> None:
        if self._top is not None or self._closed:
            return
        px = self._ui.px
        top = tk.Toplevel(self._ui.root)
        top.withdraw()
        top.configure(bg=TRANSPARENT)
        try:
            top.overrideredirect(True)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-transparentcolor", TRANSPARENT)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-toolwindow", True)
        except tk.TclError:
            pass
        canvas = tk.Canvas(
            top,
            bg=TRANSPARENT,
            highlightthickness=0,
            borderwidth=0,
            relief="flat",
        )
        canvas.place(x=0, y=0, width=1, height=1)
        canvas.bind("<Button-1>", self._on_click)
        canvas.bind("<Motion>", self._on_motion)
        canvas.bind("<Leave>", self._on_leave)
        self._top = top
        self._canvas = canvas
        families: set = set()
        try:
            families = set(tkfont.families(root=top))
        except tk.TclError:
            pass
        if "Segoe UI Semibold" in families:
            strong_family, strong_weight = "Segoe UI Semibold", "normal"
        else:
            strong_family, strong_weight = "Segoe UI", "bold"
        self._font_stage = tkfont.Font(
            root=top, family=strong_family, size=-px(14), weight=strong_weight
        )
        self._font_previous = tkfont.Font(
            root=top, family="Segoe UI", size=-px(12), weight="normal"
        )
        self._font_timer = tkfont.Font(
            root=top, family="Segoe UI", size=-px(14), weight="normal"
        )
        self._font_button = tkfont.Font(
            root=top, family=strong_family, size=-px(12), weight=strong_weight
        )
        top.update_idletasks()
        self._guard.attach(top)

    def _cache_photo(self, key: Tuple[Any, ...], image: Any) -> Any:
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import ImageTk

        photo = ImageTk.PhotoImage(image, master=self._ui.root)
        self._images[key] = photo
        return photo

    def _pill_cache_key(
        self, width: int, height: int, radius: float
    ) -> Tuple[Any, ...]:
        border = max(1, self._ui.px(1))
        return ("pill", width, height, round(radius, 2), border)

    def _pill_photo(self, width: int, height: int, radius: float) -> Any:
        border = max(1, self._ui.px(1))
        key = self._pill_cache_key(width, height, radius)
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import Image, ImageDraw

        ss = SUPERSAMPLE
        w, h = max(1, width * ss), max(1, height * ss)
        r = max(0.0, radius * ss)
        high = Image.new("RGB", (w, h), _rgb(BORDER))
        draw = ImageDraw.Draw(high)
        inset = border * ss
        draw.rounded_rectangle(
            (inset, inset, w - 1 - inset, h - 1 - inset),
            radius=max(0.0, r - inset),
            fill=_rgb(BACKGROUND),
        )
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, w - 1, h - 1), radius=r, fill=255
        )
        small = high.resize((width, height), Image.LANCZOS)
        mask_small = mask.resize((width, height), Image.LANCZOS).point(
            lambda value: 255 if value >= 128 else 0
        )
        exterior = Image.new("RGB", (width, height), _rgb(TRANSPARENT))
        image = Image.composite(small, exterior, mask_small)
        return self._cache_photo(key, image)

    def _recording_photo(self, size: int, color: str) -> Any:
        key = ("recording", size, color)
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import Image, ImageDraw

        ss = SUPERSAMPLE
        dim = max(8, size * ss)
        image = Image.new("RGB", (dim, dim), _rgb(BACKGROUND))
        draw = ImageDraw.Draw(image)
        radius = dim * 0.28
        cx = cy = dim / 2.0
        draw.ellipse(
            (cx - radius, cy - radius, cx + radius, cy + radius),
            fill=_rgb(color),
        )
        small = image.resize((size, size), Image.LANCZOS)
        return self._cache_photo(key, small)

    def _check_photo(self, size: int, color: str) -> Any:
        key = ("check", size, color)
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import Image, ImageDraw

        ss = SUPERSAMPLE
        dim = max(8, size * ss)
        image = Image.new("RGB", (dim, dim), _rgb(BACKGROUND))
        draw = ImageDraw.Draw(image)
        stroke = max(2, self._ui.px(2)) * ss
        cx = cy = dim / 2.0
        unit = size * ss
        points = [
            (cx - unit * 0.32, cy + unit * 0.02),
            (cx - unit * 0.06, cy + unit * 0.28),
            (cx + unit * 0.38, cy - unit * 0.30),
        ]
        draw.line(points, fill=_rgb(color), width=stroke, joint="curve")
        end_radius = stroke / 2.0
        for ex, ey in (points[0], points[-1]):
            draw.ellipse(
                (ex - end_radius, ey - end_radius, ex + end_radius, ey + end_radius),
                fill=_rgb(color),
            )
        small = image.resize((size, size), Image.LANCZOS)
        return self._cache_photo(key, small)

    def _warn_photo(self, size: int, color: str) -> Any:
        key = ("warn", size, color)
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import Image, ImageDraw

        ss = SUPERSAMPLE
        dim = max(8, size * ss)
        image = Image.new("RGB", (dim, dim), _rgb(BACKGROUND))
        draw = ImageDraw.Draw(image)
        bar_width = max(2, round(size * 0.14)) * ss
        cx = dim / 2.0
        draw.rounded_rectangle(
            (cx - bar_width / 2.0, dim * 0.16, cx + bar_width / 2.0, dim * 0.62),
            radius=bar_width / 2.0,
            fill=_rgb(color),
        )
        dot_radius = bar_width * 0.62
        cy = dim * 0.83
        draw.ellipse(
            (cx - dot_radius, cy - dot_radius, cx + dot_radius, cy + dot_radius),
            fill=_rgb(color),
        )
        small = image.resize((size, size), Image.LANCZOS)
        return self._cache_photo(key, small)

    def _spinner_photo(self, size: int, color: str, angle: float) -> Any:
        step = SPIN_FRAME_STEP_DEG
        frame = int(round((angle % 360.0) / step)) % SPIN_FRAMES
        bucket = frame * step
        key = ("spinner", size, color, frame)
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import Image, ImageDraw

        ss = SUPERSAMPLE
        dim = max(8, size * ss)
        image = Image.new("RGB", (dim, dim), _rgb(BACKGROUND))
        draw = ImageDraw.Draw(image)
        stroke = max(2, self._ui.px(2)) * ss
        bbox = (0, 0, dim - 1, dim - 1)
        draw.ellipse(bbox, outline=_rgb(SPIN_RING), width=stroke)
        start = (225.0 + bucket) % 360.0
        end = start + 180.0
        if end <= 360.0:
            draw.arc(bbox, start=start, end=end, fill=_rgb(color), width=stroke)
        else:
            draw.arc(bbox, start=start, end=360.0, fill=_rgb(color), width=stroke)
            draw.arc(bbox, start=0.0, end=end - 360.0, fill=_rgb(color), width=stroke)
        small = image.resize((size, size), Image.LANCZOS)
        return self._cache_photo(key, small)

    def _button_photo(
        self, width: int, height: int, radius: float, hover: bool
    ) -> Any:
        key = ("button", width, height, round(radius, 2), hover)
        photo = self._images.get(key)
        if photo is not None:
            return photo
        from PIL import Image, ImageDraw

        ss = SUPERSAMPLE
        w, h = max(1, width * ss), max(1, height * ss)
        border = max(1, self._ui.px(1))
        fill = BUTTON_HOVER if hover else BUTTON_FILL
        high = Image.new("RGB", (w, h), _rgb(BACKGROUND))
        draw = ImageDraw.Draw(high)
        draw.rounded_rectangle(
            (0, 0, w - 1, h - 1), radius=radius * ss, fill=_rgb(BUTTON_BORDER)
        )
        inset = border * ss
        draw.rounded_rectangle(
            (inset, inset, w - 1 - inset, h - 1 - inset),
            radius=max(0.0, (radius - border) * ss),
            fill=_rgb(fill),
        )
        small = high.resize((width, height), Image.LANCZOS)
        return self._cache_photo(key, small)

    def _timer_slot_width(self, text: str) -> float:
        assert self._font_timer is not None
        parts = []
        in_digits = False
        for ch in text:
            if ch.isdigit():
                if not in_digits:
                    parts.append("88")
                    in_digits = True
            else:
                parts.append(ch)
                in_digits = False
        probe = "".join(parts)
        return float(
            max(self._font_timer.measure(text), self._font_timer.measure(probe))
        )

    @staticmethod
    def _same_chrome(previous: PillView, view: PillView) -> bool:
        return (
            previous.stage == view.stage
            and previous.previous == view.previous
            and previous.label == view.label
            and previous.warning == view.warning
            and previous.show_skip == view.show_skip
            and previous.job_id == view.job_id
            and previous.outcome == view.outcome
        )

    def _layout(self, view: PillView) -> Tuple[int, int, float]:
        px = self._ui.px
        assert self._font_stage is not None
        assert self._font_previous is not None
        assert self._font_timer is not None
        assert self._font_button is not None
        pad_x = px(18)
        pad_y = px(12)
        gap = px(12)
        stage_gap = px(9)
        previous_gap = px(7)
        icon = px(15)
        button_text = "Use original"
        button_width = self._font_button.measure(button_text) + px(20)
        button_height = px(24)

        line_height = max(
            self._font_stage.metrics("linespace"),
            self._font_timer.metrics("linespace"),
            self._font_previous.metrics("linespace"),
            button_height,
        )
        height = line_height + pad_y * 2
        width = pad_x * 2
        stage_width = icon + stage_gap + self._font_stage.measure(view.label)
        stage_width += stage_gap + self._timer_slot_width(view.timer)
        if view.previous:
            previous_width = (
                icon
                + previous_gap
                + self._font_previous.measure(view.previous)
                + px(12)
            )
            width += previous_width + px(1) + gap
        width += stage_width
        if view.show_skip:
            width += gap + button_width
        radius = height / 2.0
        return int(math.ceil(width)), int(math.ceil(height)), radius

    def _draw(self, view: PillView) -> None:
        assert self._canvas is not None
        assert self._font_stage is not None
        assert self._font_previous is not None
        assert self._font_timer is not None
        assert self._font_button is not None
        px = self._ui.px
        canvas = self._canvas
        canvas.delete("all")
        self._spin_item = None
        self._spin_color = None
        self._spin_size = 0
        self._pill_item = None
        self._timer_item = None
        self._label_item = None
        self._stage_icon_item = None
        self._prev_check_item = None
        self._prev_text_item = None
        self._prev_sep_item = None
        self._previous_items = []
        self._previous_original = {}
        self._final_item_coords = {}
        self._transition_layout = None
        self._final_button_box = None
        self._button_box = None
        self._button_items = []
        self._button_bg_item = None
        self._button_text_item = None
        self._button_geometry = None
        self._button_job_id = None

        width, height, radius = self._layout(view)
        self._width, self._height = width, height
        canvas.configure(width=width, height=height)
        canvas.place(x=0, y=0, width=width, height=height)
        self._pill_item = canvas.create_image(
            0, 0, anchor="nw", image=self._pill_photo(width, height, radius)
        )

        pad_x = px(18)
        gap = px(12)
        stage_gap = px(9)
        previous_gap = px(7)
        icon = px(15)
        center_y = height / 2.0
        x = float(pad_x)
        previous_width = 0.0

        if view.previous:
            previous_width = (
                icon
                + previous_gap
                + self._font_previous.measure(view.previous)
                + px(12)
            )
            self._prev_check_item = self._draw_check(canvas, x, center_y, icon)
            x += icon + previous_gap
            self._prev_text_item = canvas.create_text(
                x,
                center_y,
                anchor="w",
                text=view.previous,
                fill=PREVIOUS,
                font=self._font_previous,
            )
            x += self._font_previous.measure(view.previous) + px(12)
            self._prev_sep_item = canvas.create_line(
                x,
                center_y - px(8),
                x,
                center_y + px(8),
                fill=SEPARATOR,
                width=max(1, px(1)),
            )
            x += px(1) + gap

        if view.stage in ("transcribing", "polishing"):
            spin_color = (
                SPIN_TRANSCRIBE if view.stage == "transcribing" else SPIN_POLISH
            )
            self._stage_icon_item = self._draw_spinner(
                canvas, x, center_y, icon, spin_color
            )
        elif view.stage in RECORDING_PHASES:
            self._stage_icon_item = self._draw_recording(canvas, x, center_y, icon)
        elif view.warning:
            self._stage_icon_item = self._draw_warning(canvas, x, center_y, icon)
        else:
            self._stage_icon_item = self._draw_check(canvas, x, center_y, icon)
        x += icon + stage_gap

        self._label_item = canvas.create_text(
            x,
            center_y,
            anchor="w",
            text=view.label,
            fill=TEXT,
            font=self._font_stage,
        )
        x += self._font_stage.measure(view.label) + stage_gap
        timer_color = TIMER_TRANSCRIBE
        if view.stage == "polishing":
            timer_color = TIMER_POLISH
        elif view.stage in RECORDING_PHASES:
            timer_color = TIMER_RECORDING
        self._timer_item = canvas.create_text(
            x,
            center_y,
            anchor="w",
            text=view.timer,
            fill=timer_color,
            font=self._font_timer,
        )
        x += self._timer_slot_width(view.timer)

        button_width = self._font_button.measure("Use original") + px(20)
        if view.show_skip:
            x += gap
            button_height = px(24)
            y1 = center_y - button_height / 2.0
            y2 = center_y + button_height / 2.0
            radius_button = px(12)
            self._button_bg_item = canvas.create_image(
                x,
                y1,
                anchor="nw",
                image=self._button_photo(
                    button_width, button_height, radius_button, self._button_hover
                ),
            )
            self._button_items = [self._button_bg_item]
            self._button_geometry = (button_width, button_height, radius_button)
            self._button_text_item = canvas.create_text(
                x + button_width / 2.0,
                center_y,
                anchor="center",
                text="Use original",
                fill=TEXT,
                font=self._font_button,
            )
            self._button_box = (x, y1, x + button_width, y2)
            self._final_button_box = self._button_box
            self._button_job_id = view.job_id

        self._previous_items = [
            item
            for item in (
                self._prev_check_item,
                self._prev_text_item,
                self._prev_sep_item,
            )
            if item is not None
        ]
        for item in self._previous_items:
            if canvas.type(item) == "image":
                self._previous_original[item] = (
                    "image",
                    str(canvas.itemcget(item, "image")),
                )
            else:
                self._previous_original[item] = (
                    "fill",
                    str(canvas.itemcget(item, "fill")),
                )

        self._final_item_coords = {}
        for item in canvas.find_all():
            if item == self._pill_item:
                continue
            coords = canvas.coords(item)
            if coords:
                self._final_item_coords[item] = tuple(
                    float(value) for value in coords
                )

        stage_width = (
            icon
            + stage_gap
            + self._font_stage.measure(view.label)
            + stage_gap
            + self._timer_slot_width(view.timer)
        )
        self._transition_layout = {
            "stage_width": stage_width,
            "previous_footprint": (
                previous_width + px(1) if view.previous else 0.0
            ),
            "right_inset": float(
                pad_x + (gap + button_width if view.show_skip else 0)
            ),
            "pad_x": float(pad_x),
            "gap": float(gap),
            "center_y": center_y,
            "icon": float(icon),
            "previous": bool(view.previous),
        }

    def _draw_check(
        self, canvas: tk.Canvas, x: float, center_y: float, size: float
    ) -> int:
        photo = self._check_photo(max(1, int(round(size))), OK)
        return canvas.create_image(
            x + size / 2.0, center_y, image=photo, anchor="center"
        )

    def _draw_recording(
        self, canvas: tk.Canvas, x: float, center_y: float, size: float
    ) -> int:
        photo = self._recording_photo(max(1, int(round(size))), RECORDING)
        return canvas.create_image(
            x + size / 2.0, center_y, image=photo, anchor="center"
        )

    def _draw_warning(
        self, canvas: tk.Canvas, x: float, center_y: float, size: float
    ) -> int:
        photo = self._warn_photo(max(1, int(round(size))), WARN)
        return canvas.create_image(
            x + size / 2.0, center_y, image=photo, anchor="center"
        )

    def _draw_spinner(
        self,
        canvas: tk.Canvas,
        x: float,
        center_y: float,
        size: float,
        color: str,
    ) -> int:
        icon = max(1, int(round(size)))
        self._spin_size = icon
        self._spin_color = color
        angle = 0.0
        if self._spin_start is not None:
            angle = _spin_angle(time.perf_counter() - self._spin_start)
            self._spin_angle = angle
        photo = self._spinner_photo(icon, color, angle)
        self._spin_item = canvas.create_image(
            x + size / 2.0, center_y, image=photo, anchor="center"
        )
        return self._spin_item

    def _position_for(self, width: int, height: int) -> None:
        top = self._top
        if top is None:
            return
        px = self._ui.px
        if self._area is None:
            self._area = _work_area(top)
        left, top_y, right, bottom = self._area
        margin = px(14)
        x = left + max(0, (right - left - width) // 2)
        y = max(top_y, bottom - margin - height)
        top.geometry(f"{width}x{height}+{x}+{y}")

    def _position(self) -> None:
        self._position_for(self._width, self._height)

    def show(self, view: PillView) -> None:
        if self._closed:
            return
        if not view.visible:
            self.hide()
            return
        self._ensure_window()
        top = self._top
        assert top is not None
        was_mapped = False
        try:
            was_mapped = bool(top.winfo_ismapped())
        except tk.TclError:
            was_mapped = False
        if not was_mapped or (self._view is not None and self._view.job_id != view.job_id):
            # Follow the monitor the user is typing on when a new job appears.
            self._area = None
        if (
            was_mapped
            and self._view is not None
            and self._same_chrome(self._view, view)
            and self._timer_slot_width(self._view.timer) == self._timer_slot_width(view.timer)
            and self._canvas is not None
        ):
            previous = self._view
            self._view = view
            if (
                view.timer != previous.timer
                and self._timer_item is not None
            ):
                try:
                    self._canvas.itemconfigure(self._timer_item, text=view.timer)
                except tk.TclError:
                    pass
            self._sync_spin()
            return
        previous_view = self._view
        old_width, old_height = self._width, self._height
        target_width, target_height, _target_radius = self._layout(view)
        start_transition = bool(
            was_mapped
            and self._canvas is not None
            and previous_view is not None
            and previous_view.stage == "transcribing"
            and view.stage == "polishing"
            and previous_view.job_id == view.job_id
            and old_width > 0
            and old_height > 0
            and target_width >= old_width
            and target_height >= old_height
        )
        self._cancel_transition()
        if not view.show_skip or (
            self._view is not None and self._view.job_id != view.job_id
        ):
            self._button_hover = False
            if self._canvas is not None:
                try:
                    self._canvas.configure(cursor="")
                except tk.TclError:
                    pass
        self._view = view
        self._draw(view)
        if start_transition:
            self._start_transition(old_width, old_height)
        else:
            self._position()
        if not was_mapped:
            faded = self._set_alpha(FADE_FROM)
            try:
                top.deiconify()
            except tk.TclError:
                pass
            top.update_idletasks()
            self._guard.show_no_activate(top)
            if faded:
                self._start_fade()
        self._sync_spin()

    def _start_transition(self, old_width: int, old_height: int) -> None:
        if (
            self._closed
            or self._canvas is None
            or self._top is None
            or self._pill_item is None
            or old_width <= 0
            or old_height <= 0
        ):
            self._position()
            return
        self._transition_from = (
            old_width,
            old_height,
            old_height / 2.0,
        )
        self._transition_to = (
            self._width,
            self._height,
            self._height / 2.0,
        )
        self._transition_active = True
        self._transition_started = time.perf_counter()
        try:
            self._apply_transition(0.0)
        except Exception:
            self._cancel_transition(restore=True)
            return
        self._schedule_transition(self._transition_started)

    def _shift_item(self, item: int, dx: float, dy: float) -> None:
        canvas = self._canvas
        if canvas is None:
            return
        coords = self._final_item_coords.get(item)
        if not coords:
            return
        shifted = list(coords)
        for index in range(0, len(shifted), 2):
            shifted[index] += dx
            shifted[index + 1] += dy
        try:
            canvas.coords(item, *shifted)
        except tk.TclError:
            pass

    def _apply_previous_alpha(self, alpha: float, icon: float) -> None:
        canvas = self._canvas
        if canvas is None or not self._previous_items:
            return
        if alpha <= 0.0:
            for item in self._previous_items:
                try:
                    canvas.itemconfigure(item, state="hidden")
                except tk.TclError:
                    pass
            return
        icon_size = max(1, int(round(icon)))
        for item in self._previous_items:
            try:
                if item == self._prev_check_item:
                    mixed = _mix_color(BACKGROUND, OK, alpha)
                    key = ("check", icon_size, mixed)
                    existed = key in self._images
                    photo = self._check_photo(icon_size, mixed)
                    if not existed and key not in self._transition_image_keys:
                        self._transition_image_keys.append(key)
                    canvas.itemconfigure(item, image=photo, state="normal")
                elif item == self._prev_text_item:
                    canvas.itemconfigure(
                        item,
                        fill=_mix_color(BACKGROUND, PREVIOUS, alpha),
                        state="normal",
                    )
                elif item == self._prev_sep_item:
                    canvas.itemconfigure(
                        item,
                        fill=_mix_color(BACKGROUND, SEPARATOR, alpha),
                        state="normal",
                    )
            except tk.TclError:
                pass

    def _restore_transition_content(self) -> None:
        canvas = self._canvas
        if canvas is None:
            return
        for item, coords in self._final_item_coords.items():
            try:
                canvas.coords(item, *coords)
            except tk.TclError:
                pass
        for item, (kind, value) in self._previous_original.items():
            try:
                if kind == "image":
                    canvas.itemconfigure(item, image=value, state="normal")
                else:
                    canvas.itemconfigure(item, fill=value, state="normal")
            except tk.TclError:
                pass
        self._button_box = self._final_button_box

    def _apply_transition(self, progress: float) -> None:
        if (
            not self._transition_active
            or self._transition_from is None
            or self._transition_to is None
            or self._canvas is None
            or self._pill_item is None
        ):
            return
        eased = _ease_out_cubic(progress)
        w0, h0, r0 = self._transition_from
        w1, h1, r1 = self._transition_to
        low_w, high_w = sorted((w0, w1))
        low_h, high_h = sorted((h0, h1))
        width = max(low_w, min(high_w, int(round(w0 + (w1 - w0) * eased))))
        height = max(low_h, min(high_h, int(round(h0 + (h1 - h0) * eased))))
        radius = max(0.0, r0 + (r1 - r0) * eased)
        key = self._pill_cache_key(width, height, radius)
        if key not in self._transition_image_keys:
            self._transition_image_keys.append(key)
        photo = self._pill_photo(width, height, radius)
        shift_x = max(0, (self._width - width) // 2)
        shift_y = max(0, (self._height - height) // 2)
        canvas = self._canvas
        canvas.itemconfigure(self._pill_item, image=photo)
        canvas.coords(self._pill_item, shift_x, shift_y)
        canvas.place_configure(
            x=-shift_x,
            y=-shift_y,
            width=self._width,
            height=self._height,
        )
        self._position_for(width, height)

        layout = self._transition_layout
        if layout is None:
            return
        center_y = height / 2.0
        dy = (center_y - float(layout["center_y"])) + shift_y
        dx = (width - self._width) + shift_x
        right_items = (
            self._stage_icon_item,
            self._label_item,
            self._timer_item,
            self._button_bg_item,
            self._button_text_item,
        )
        for item in right_items:
            if item is not None:
                self._shift_item(item, dx, dy)
        if self._final_button_box is not None:
            bx1, by1, bx2, by2 = self._final_button_box
            self._button_box = (bx1 + dx, by1 + dy, bx2 + dx, by2 + dy)
        if layout["previous"] and self._previous_items:
            for item in self._previous_items:
                self._shift_item(item, shift_x, dy)
            active_start = (
                width
                - float(layout["right_inset"])
                - float(layout["stage_width"])
            )
            previous_edge = (
                float(layout["pad_x"]) + float(layout["previous_footprint"])
            )
            gap = float(layout["gap"])
            available = active_start - previous_edge
            if gap > 0.0:
                alpha = min(1.0, max(0.0, available / gap))
            else:
                alpha = 1.0 if available >= 0.0 else 0.0
            self._apply_previous_alpha(alpha, float(layout["icon"]))

    def _schedule_transition(self, now: float) -> None:
        delay_ms = _next_transition_delay_ms(self._transition_started, now)
        try:
            self._transition_after = self._ui.root.after(
                delay_ms, self._transition_tick
            )
        except tk.TclError:
            self._transition_after = None
            self._finish_transition()

    def _transition_tick(self) -> None:
        self._transition_after = None
        if (
            self._closed
            or not self._transition_active
            or self._view is None
            or self._top is None
            or self._canvas is None
            or self._pill_item is None
        ):
            self._cancel_transition()
            return
        now = time.perf_counter()
        elapsed_ms = max(0.0, (now - self._transition_started) * 1000.0)
        progress = min(1.0, max(0.0, elapsed_ms / TRANSITION_MS))
        try:
            self._apply_transition(progress)
        except Exception:
            self._cancel_transition(restore=True)
            return
        if progress < 1.0:
            self._schedule_transition(now)
        else:
            self._finish_transition()

    def _finish_transition(self) -> None:
        self._transition_active = False
        self._transition_from = None
        self._transition_to = None
        keys = self._transition_image_keys
        self._transition_image_keys = []
        final_key = (
            self._pill_cache_key(self._width, self._height, self._height / 2.0)
            if self._width > 0 and self._height > 0
            else None
        )
        for key in keys:
            if key != final_key:
                self._images.pop(key, None)
        self._restore_transition_content()
        if self._canvas is not None and self._pill_item is not None:
            try:
                if final_key is not None:
                    self._canvas.itemconfigure(
                        self._pill_item,
                        image=self._pill_photo(
                            self._width, self._height, self._height / 2.0
                        ),
                    )
                self._canvas.coords(self._pill_item, 0, 0)
                self._canvas.place_configure(
                    x=0,
                    y=0,
                    width=self._width,
                    height=self._height,
                )
            except tk.TclError:
                pass
        self._transition_layout = None
        self._position()

    def _cancel_transition(self, *, restore: bool = True) -> None:
        was_active = self._transition_active
        if self._transition_after is not None:
            try:
                self._ui.root.after_cancel(self._transition_after)
            except tk.TclError:
                pass
            self._transition_after = None
        self._transition_active = False
        self._transition_from = None
        self._transition_to = None
        keys = self._transition_image_keys
        self._transition_image_keys = []
        final_key = (
            self._pill_cache_key(self._width, self._height, self._height / 2.0)
            if self._width > 0 and self._height > 0
            else None
        )
        for key in keys:
            if key != final_key:
                self._images.pop(key, None)
        if (
            restore
            and was_active
            and self._canvas is not None
            and self._pill_item is not None
            and self._width > 0
            and self._height > 0
        ):
            self._restore_transition_content()
            try:
                if final_key is not None:
                    self._canvas.itemconfigure(
                        self._pill_item,
                        image=self._pill_photo(
                            self._width, self._height, self._height / 2.0
                        ),
                    )
                self._canvas.coords(self._pill_item, 0, 0)
                self._canvas.place_configure(
                    x=0,
                    y=0,
                    width=self._width,
                    height=self._height,
                )
            except tk.TclError:
                pass
            if self._top is not None:
                self._position()
        self._transition_layout = None

    def update(self, view: PillView) -> None:
        if not view.visible:
            self.hide()
            return
        self.show(view)

    def hide(self) -> None:
        self._cancel_spin()
        self._cancel_fade()
        self._cancel_transition()
        self._area = None
        self._view = None
        self._pill_item = None
        self._label_item = None
        self._stage_icon_item = None
        self._prev_check_item = None
        self._prev_text_item = None
        self._prev_sep_item = None
        self._previous_items = []
        self._previous_original = {}
        self._final_item_coords = {}
        self._transition_layout = None
        self._final_button_box = None
        self._button_box = None
        self._button_items = []
        self._button_bg_item = None
        self._button_text_item = None
        self._button_geometry = None
        self._button_job_id = None
        self._timer_item = None
        self._spin_item = None
        self._spin_color = None
        self._spin_size = 0
        self._spin_start = None
        self._button_hover = False
        if self._top is not None:
            try:
                self._top.withdraw()
            except tk.TclError:
                pass
            self._set_alpha(1.0)
        if self._canvas is not None:
            try:
                self._canvas.configure(cursor="")
            except tk.TclError:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.hide()
        self._guard.restore()
        top = self._top
        self._top = None
        self._canvas = None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass
        self._images.clear()

    def _set_alpha(self, value: float) -> bool:
        top = self._top
        if top is None:
            return False
        try:
            top.wm_attributes("-alpha", max(0.0, min(1.0, float(value))))
            return True
        except tk.TclError:
            return False

    def _start_fade(self) -> None:
        self._cancel_fade()
        self._fade_started = time.perf_counter()
        self._schedule_fade(self._fade_started)

    def _schedule_fade(self, now: float) -> None:
        delay_ms = _next_fade_delay_ms(self._fade_started, now)
        try:
            self._fade_after = self._ui.root.after(delay_ms, self._fade_tick)
        except tk.TclError:
            self._fade_after = None
            self._set_alpha(1.0)

    def _fade_tick(self) -> None:
        self._fade_after = None
        if self._closed or self._view is None or self._top is None:
            return
        now = time.perf_counter()
        elapsed_ms = (now - self._fade_started) * 1000.0
        progress = min(1.0, max(0.0, elapsed_ms / FADE_MS))
        eased = 1.0 - (1.0 - progress) ** 3
        alpha = FADE_FROM + (1.0 - FADE_FROM) * eased
        if not self._set_alpha(alpha):
            return
        if progress < 1.0:
            self._schedule_fade(now)
        else:
            self._set_alpha(1.0)

    def _cancel_fade(self) -> None:
        if self._fade_after is not None:
            try:
                self._ui.root.after_cancel(self._fade_after)
            except tk.TclError:
                pass
            self._fade_after = None

    def _refresh_spinner(self, now: float) -> bool:
        if (
            self._spin_item is None
            or self._spin_color is None
            or self._canvas is None
        ):
            return False
        if self._spin_start is None:
            self._spin_start = now
        frame = _spin_frame_index(now - self._spin_start)
        angle = frame * SPIN_FRAME_STEP_DEG
        self._spin_angle = angle
        try:
            photo = self._spinner_photo(self._spin_size, self._spin_color, angle)
            self._canvas.itemconfigure(self._spin_item, image=photo)
        except tk.TclError:
            return False
        return True

    def _spin_active(self) -> bool:
        return (
            not self._closed
            and self._view is not None
            and self._view.stage in ("transcribing", "polishing")
            and self._top is not None
            and self._spin_item is not None
        )

    def _ensure_timer_period(self) -> None:
        if self._timer_period_active:
            return
        if _begin_timer_period():
            self._timer_period_active = True

    def _stop_timer_period(self) -> None:
        active = self._timer_period_active
        self._timer_period_active = False
        if active:
            _end_timer_period()

    def _schedule_spin(self, now: float) -> None:
        if self._spin_start is None:
            return
        delay_ms = _next_spin_delay_ms(self._spin_start, now)
        self._spin_after = self._ui.root.after(delay_ms, self._spin_tick)

    def _sync_spin(self) -> None:
        if self._spin_active():
            if self._spin_start is None:
                self._spin_start = time.perf_counter()
                try:
                    refreshed = self._refresh_spinner(self._spin_start)
                except Exception:
                    refreshed = False
                if not refreshed:
                    self._cancel_spin()
                    self._spin_start = None
                    return
            self._ensure_timer_period()
            if self._spin_after is None:
                try:
                    self._schedule_spin(time.perf_counter())
                except Exception:
                    self._cancel_spin()
                    self._spin_start = None
        else:
            self._cancel_spin()
            self._spin_start = None

    def _cancel_spin(self) -> None:
        if self._spin_after is not None:
            try:
                self._ui.root.after_cancel(self._spin_after)
            except tk.TclError:
                pass
            self._spin_after = None
        self._stop_timer_period()

    def _spin_tick(self) -> None:
        self._spin_after = None
        if not self._spin_active():
            self._cancel_spin()
            return
        now = time.perf_counter()
        try:
            if not self._refresh_spinner(now):
                self._cancel_spin()
                return
            self._schedule_spin(time.perf_counter())
        except Exception:
            self._cancel_spin()

    def _on_click(self, event: Any) -> None:
        box = self._button_box
        if box is None:
            return
        if box[0] <= event.x <= box[2] and box[1] <= event.y <= box[3]:
            self.activate_skip()

    def activate_skip(self) -> bool:
        """Activate the button for the job id bound to the current drawing."""

        view = self._view
        job_id = self._button_job_id
        if view is None or not view.show_skip or job_id is None:
            return False
        if job_id != view.job_id:
            return False
        result = bool(self._on_use_original(job_id))
        return result

    def _set_button_hover(self, hover: bool) -> None:
        self._button_hover = hover
        if (
            self._button_bg_item is None
            or self._button_geometry is None
            or self._canvas is None
        ):
            return
        width, height, radius = self._button_geometry
        try:
            self._canvas.itemconfigure(
                self._button_bg_item,
                image=self._button_photo(width, height, radius, hover),
            )
        except tk.TclError:
            pass

    def _on_motion(self, event: Any) -> None:
        box = self._button_box
        inside = bool(
            box is not None
            and box[0] <= event.x <= box[2]
            and box[1] <= event.y <= box[3]
        )
        if inside != self._button_hover:
            self._set_button_hover(inside)
        if self._canvas is not None:
            cursor = "hand2" if inside else ""
            try:
                self._canvas.configure(cursor=cursor)
            except tk.TclError:
                pass

    def _on_leave(self, _event: Any) -> None:
        if self._button_hover:
            self._set_button_hover(False)
        if self._canvas is not None:
            try:
                self._canvas.configure(cursor="")
            except tk.TclError:
                pass


@dataclass(frozen=True)
class _DemoSnapshot:
    phase: str
    job_id: int
    transcription_s: float
    polishing_s: float
    total_s: float
    outcome: str
    can_skip: bool


class _DemoProgress:
    """Fake progress used by ``python -m bridge.overlay`` to preview the real UI."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._job = 1
        self._clicked_job: Optional[int] = None
        self._clicked_at: Optional[float] = None

    def snapshot(self) -> _DemoSnapshot:
        elapsed = time.monotonic() - self._started
        cycle = elapsed % 14.0
        job = self._job + int(elapsed // 14.0)
        if self._clicked_at is not None and job == self._clicked_job:
            clicked_for = time.monotonic() - self._clicked_at
            if clicked_for >= 0.6:
                return _DemoSnapshot(
                    "typed",
                    job,
                    3.0,
                    max(5.0, self._polishing_before_click(job)),
                    max(8.0, 3.0 + self._polishing_before_click(job)),
                    "skipped",
                    False,
                )
        if cycle < 3.0:
            return _DemoSnapshot(
                "transcribing", job, cycle, 0.0, cycle, "", False
            )
        polishing = cycle - 3.0
        if cycle < 10.0:
            return _DemoSnapshot(
                "polishing",
                job,
                3.0,
                polishing,
                3.0 + polishing,
                "",
                polishing >= 5.0,
            )
        return _DemoSnapshot("typed", job, 3.0, 7.0, 10.0, "polished", False)

    def _polishing_before_click(self, job: int) -> float:
        if self._clicked_job != job or self._clicked_at is None:
            return 5.0
        return max(0.0, self._clicked_at - self._started - (job - 1) * 14.0 - 3.0)

    def use_original(self, job_id: int) -> bool:
        elapsed = time.monotonic() - self._started
        current_job = self._job + int(elapsed // 14.0)
        cycle = elapsed % 14.0
        if job_id != current_job or not (8.0 <= cycle < 10.0):
            return False
        self._clicked_job = job_id
        self._clicked_at = time.monotonic()
        return True

    def reset(self) -> None:
        self._clicked_job = None
        self._clicked_at = None


def preview() -> None:
    """Open the real overlay and Passport window driven by fake progress."""

    enable_dpi_awareness()
    from .ui import HomeActions, HomeView, Ui

    progress = _DemoProgress()
    ui = Ui()
    ui.set_dictation_progress_source(lambda: progress)
    actions = HomeActions(
        set_up=lambda: None,
        retry=lambda: None,
        recover=lambda: None,
        set_start_at_signin=lambda _enabled: None,
        choose_key=lambda: None,
    )

    def update() -> None:
        snapshot = progress.snapshot()
        if snapshot.phase == "transcribing":
            title = "Transcribing\u2026"
            detail = "Turning your speech into text\u2026"
            state = "transcribing"
        elif snapshot.phase == "polishing":
            title = "Polishing\u2026"
            detail = "Waiting for DeepSeek to return the text."
            state = "transcribing"
        elif snapshot.phase == "typed":
            title = (
                "Typed original"
                if snapshot.outcome in ORIGINAL_OUTCOMES
                else "Typed"
            )
            detail = "Typed at the cursor."
            state = "ready"
        else:
            title = "Ready"
            detail = "Hold \u25b2 on the Passport and talk."
            state = "ready"
        ui.status_changed(HomeView(state=state, title=title, detail=detail))
        ui.root.after(100, update)

    ui.show_home(
        HomeView(
            state="ready",
            title="Ready",
            detail="Hold \u25b2 on the Passport and talk.",
        ),
        actions,
    )
    update()
    ui.run()


if __name__ == "__main__":
    preview()
