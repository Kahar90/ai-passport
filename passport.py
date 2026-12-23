"""Windows tray launcher for the AI Passport dictation bridge."""

from __future__ import annotations

if __name__ == "__main__":
    import sys

    from bridge import early

    _EARLY = early.begin(sys.argv[1:])  # the keys listen while the rest of this file loads

import copy
import ctypes
import faulthandler
import inspect
import os
import sys
import threading
import time
import webbrowser
from collections import deque
from ctypes import wintypes
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional, Tuple

from bridge import (
    chord, cli, config, controls, install, lifecycle, protocol, raw_config, single_instance)

if TYPE_CHECKING:
    import asyncio

    from bridge.press import Look
    from bridge.progress import DictationProgress

# Heavy modules are imported on first use so ``--version`` and second-instance
# activation stay fast. ``asyncio`` and ``vocabulary`` (which pulls in
# ``bridge.direct`` and the audio stack) load only when a session needs them.
_LAZY_MODULES = {
    "asyncio": "asyncio",
    "engine": "bridge.engine",
    "vocabulary": "bridge.vocabulary",
    "direct": "bridge.direct",
    "screen": "bridge.screen",
    "snip": "bridge.snip",
    "ask": "bridge.ask",
    "ask_panel": "bridge.ask_panel",
    "task_controller": "bridge.task_controller",
    "orb": "bridge.orb",
    "overlay": "bridge.overlay",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(module_name)
    globals()[name] = module
    return module

DEFAULT_MODE = "direct"
DEFAULT_DEVICE = "Passport Minutes"
DEFAULT_KEY = "f8"
SHUTDOWN_DEADLINE_SECONDS = 5.0
CONSOLE_ACTIONS = ("--self-test", "--list", "--diagnose", "-h", "--help", "--version")

ICON_COLOURS = {
    "disconnected": (128, 128, 128, 255),
    "ready": (46, 160, 67, 255),
    "transcribing": (245, 158, 11, 255),
    "failed": (220, 38, 38, 255),
    "edit_failed": (220, 38, 38, 255),
    "select_text": (220, 38, 38, 255),
    "elsewhere": (24, 94, 168, 255),
    "pairing": (24, 94, 168, 255),
    "not_paired": (128, 128, 128, 255),
    "bluetooth_off": (128, 128, 128, 255),
}
WAITING = "Waiting for Passport"
DETAILS = {
    "disconnected": "Press any button on the Passport to wake it. Keep it within a few metres.",
    "ready": "Hold \u25b2 on the Passport and talk. Your words are typed at the cursor.",
    "transcribing": "Turning your speech into text\u2026",
    "failed": "Your recording was kept. Choose Recover last dictation to try it again.",
    "edit_failed": "Nothing was changed.",
    "select_text": "Select the text you want to edit before speaking your instruction.",
    "elsewhere": "Press OK on the Passport and choose this computer in the list.",
    "pairing": "The Passport is waiting for a new computer. Press \u25bc on it to cancel.",
    "not_paired": "This Passport does not know this computer yet. Choose Set up Passport.",
    "bluetooth_off": "Turn on Bluetooth in Windows to use the Passport. Ask works without it.",
    "stopped": "Choose Try again to reconnect.",
}
HOTKEY_MOD_ALT = 0x0001
HOTKEY_MOD_CONTROL = 0x0002
HOTKEY_MOD_NOREPEAT = 0x4000
# Ctrl+Alt+/ : the / key is the ? key, so it reads as "ask".
HOTKEY_VK = 0xBF
HOTKEY_LABEL = "Ctrl+Alt+/"
HOTKEY_ID = 1
ESCAPE_HOTKEY_ID = 2
ESCAPE_VK = 0x1B
STARTING_TEXT = "Passport is still starting."
RECOVERING_TEXT = "Recovering your last dictation"
NOT_RECOVERED_TEXT = (
    "The recording could not be turned into text. It is still kept, so you can try again."
)
TYPING_STOPPED_TEXT = (
    "Passport stopped before your words were typed. Choose Recover last dictation."
)
CABLE_TEXT = "To talk with this PC's microphone, choose Type directly in the Advanced menu."
ASK_KEYS_TAKEN_TEXT = (
    f"Another program uses {controls.ASK_KEYS}, so Passport can't. Close it and start Passport again."
)
INTERRUPTED_TEXT = "Passport had to stop this answer. Try again."
BUSY_TEXT = "Passport is still working on your last request. Try again in a moment."
BAD_SELECTION_TEXT = "Passport can't ask about that selection. Select less text."
# A cancelled answer ends within hermes_gateway.CANCEL_GRACE; keep trying a bit longer.
RECENT_REQUESTS = 20
# Cells that were read longer ago than this may have changed since.
CELLS_FRESH_SECONDS = 20.0
CELLS_REREAD_SECONDS = 1.5
OPEN_RETRY_MS = 100
OPEN_TRIES = 40
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
DEFAULT_ICON_COLOUR = (24, 94, 168, 255)
TASKS_URL = "https://github.com/Kahar90/ai-passport/blob/main/SETUP.md#do-things-on-your-pc"
FAILURE_MESSAGES = {
    protocol.FAILED_TIMEOUT: "Minutes took too long",
    protocol.FAILED_MINUTES_NOT_FOUND: "Minutes not found",
    protocol.FAILED_FOCUS_CHANGED: "Window changed",
    protocol.FAILED_NO_SPEECH: "No speech",
    protocol.FAILED_AUDIO_ERROR: "Audio error",
    protocol.FAILED_PASTE_ERROR: "Paste error",
    protocol.FAILED_OTHER: "Something went wrong",
}


def failure_reason_text(reason: Any) -> str:
    try:
        code = int(reason)
    except (TypeError, ValueError):
        code = protocol.FAILED_OTHER
    return FAILURE_MESSAGES.get(code, FAILURE_MESSAGES[protocol.FAILED_OTHER])


def _accepts_kwarg(func: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _config_defaults() -> Tuple[Optional[str], Optional[str], bool]:
    try:
        loaded = config.load()
    except Exception:
        return None, None, False
    if loaded is None:
        return None, None, False
    mode = loaded.mode if loaded.mode in ("direct", "cable") else None
    name = loaded.name if isinstance(loaded.name, str) and loaded.name else None
    polish = getattr(loaded, "polish", False) is True
    return mode, name, polish


def with_tray_defaults(argv: List[str]) -> List[str]:
    mode, name, polish = _config_defaults()
    defaults = [
        "--fast-ac",
        "--mode",
        mode or DEFAULT_MODE,
        "--device",
        DEFAULT_DEVICE,
    ]
    if polish:
        defaults = ["--polish"] + defaults
    if name is not None:
        defaults = ["--name", name] + defaults
    return defaults + list(argv)


def route_args(argv: List[str]) -> Tuple[bool, List[str]]:
    raw = [str(item) for item in argv]
    if not raw:
        return True, []
    if "--tray" in raw:
        remaining = [item for item in raw if item != "--tray"]
        if any(item in CONSOLE_ACTIONS for item in remaining):
            return False, remaining
        return True, remaining
    return False, raw


def parse_tray_args(bridge_cli: Any, argv: List[str]) -> Any:
    return bridge_cli.build_parser().parse_args(with_tray_defaults(list(argv)))


def select_mme_cable_input(sd: Any = None) -> dict:
    from bridge.cable import query_output_devices, select_cable_device

    if sd is None:
        import sounddevice as sd  # type: ignore
    devices = query_output_devices(sd)
    return select_cable_device(devices, None)


class _ActiveSession:
    def __init__(
        self,
        bridge_cli: Any,
        args: Any,
        on_event: Callable[[str, int], None],
        on_done: Callable[[int, Optional[BaseException]], None],
        *,
        on_dictation_status: Optional[Callable[[Any], None]] = None,
        on_dictation_event: Optional[Callable[[str, int], None]] = None,
        on_edit_recovery: Optional[Callable[[str, Optional[str]], None]] = None,
        progress: Optional["DictationProgress"] = None,
        on_conversation: Any = None,
    ) -> None:
        self._bridge_cli = bridge_cli
        self._args = args
        self._on_event = on_event
        self._on_done = on_done
        self._on_dictation_status = on_dictation_status
        self._on_dictation_event = on_dictation_event
        self._on_edit_recovery = on_edit_recovery
        self._on_conversation = on_conversation
        self.progress = progress
        import asyncio

        self.loop = asyncio.new_event_loop()
        self.stop_event = asyncio.Event()
        self._stop_requested = threading.Event()
        self._task: Optional[Any] = None
        self._thread = threading.Thread(
            target=self._run, name="passport-bridge", daemon=True
        )
        self.result: Optional[int] = None
        self.error: Optional[BaseException] = None

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        import asyncio

        code = 1
        error: Optional[BaseException] = None
        asyncio.set_event_loop(self.loop)
        try:
            kwargs = {
                "stop_event": self.stop_event,
                "on_event": self._on_event,
            }
            if self._on_dictation_status is not None and _accepts_kwarg(
                self._bridge_cli._run_bridge, "on_dictation_status"
            ):
                kwargs["on_dictation_status"] = self._on_dictation_status
            if self._on_dictation_event is not None and _accepts_kwarg(
                self._bridge_cli._run_bridge, "on_dictation_event"
            ):
                kwargs["on_dictation_event"] = self._on_dictation_event
            if self._on_edit_recovery is not None and _accepts_kwarg(
                self._bridge_cli._run_bridge, "on_edit_recovery"
            ):
                kwargs["on_edit_recovery"] = self._on_edit_recovery
            if self._on_conversation is not None and _accepts_kwarg(
                self._bridge_cli._run_bridge, "on_conversation"
            ):
                kwargs["on_conversation"] = self._on_conversation
            if self.progress is not None and _accepts_kwarg(
                self._bridge_cli._run_bridge, "progress"
            ):
                kwargs["progress"] = self.progress
            task = self.loop.create_task(
                self._bridge_cli._run_bridge(self._args, **kwargs)
            )
            self._task = task
            if self._stop_requested.is_set():
                self.stop_event.set()
                task.cancel()
            code = self.loop.run_until_complete(task)
        except BaseException as exc:
            if self._stop_requested.is_set() and isinstance(exc, asyncio.CancelledError):
                code = 0  # stop() asked for this
            else:
                error = exc
        finally:
            self.result = code
            self.error = error
            try:
                self.loop.close()
            except Exception:
                pass
            try:
                self._on_done(code, error)
            except Exception:
                pass

    def stop(self, timeout: float) -> bool:
        if not self._thread.is_alive():
            return True
        self._stop_requested.set()
        task = self._task
        try:
            self.loop.call_soon_threadsafe(self.stop_event.set)
            if task is not None:
                self.loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass
        self._thread.join(timeout)
        return not self._thread.is_alive()


# What the main window adds under "Ready" for somebody who has a Passport that isn't here.
AWAY_NOTES = {
    "disconnected": "Your Passport isn't connected. Press any button on it to use it too.",
    "elsewhere": "Your Passport is in use on another computer.",
    "pairing": "Your Passport is waiting for a new computer. Press \u25bc on it to cancel.",
    "not_paired": "The Passport nearby doesn't know this computer yet. Choose Set up Passport.",
    "bluetooth_off": "Bluetooth is off, so your Passport can't connect.",
}
# The bridge keeps searching by itself, so none of these needs a retry from the user.
EVENT_STATUS = {
    "searching": (WAITING, "disconnected"),
    "connect_error": (WAITING, "disconnected"),
    "disconnected": (WAITING, "disconnected"),
    "elsewhere": ("In use on another computer", "elsewhere"),
    "pairing": ("Passport is pairing", "pairing"),
    "not_paired": ("Not set up with this computer", "not_paired"),
    "bluetooth_off": ("Bluetooth is off", "bluetooth_off"),
}


class TrayLauncher:
    """Owns at most one bridge session and switches modes by restarting it."""

    def __init__(
        self,
        bridge_cli: Any = cli,
        *,
        sounddevice_factory: Optional[Callable[[], Any]] = None,
        stop_timeout: float = 10.0,
        failed_wav_exists: Optional[Callable[[], bool]] = None,
        retry_runner: Optional[Callable[[], Any]] = None,
        on_notify: Optional[Callable[[str, str], None]] = None,
        clipboard_factory: Optional[Callable[[], Any]] = None,
        progress_factory: Optional[Callable[[], Any]] = None,
        ask_controller: Any = None,
    ) -> None:
        self._bridge_cli = bridge_cli
        self._sounddevice_factory = sounddevice_factory
        self._stop_timeout = float(stop_timeout)
        self._failed_wav_exists = failed_wav_exists
        self._retry_runner = retry_runner
        self._ask_controller = ask_controller
        self._ask = True
        self._clipboard_factory = clipboard_factory
        self._progress_factory = progress_factory
        self._op_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._edit_lock = threading.Lock()
        self._last_edit_original: Optional[str] = None
        self._last_edit_result: Optional[str] = None
        self._edit_ready = False  # this request produced an edit the user can copy
        self._hermes_code = 0  # why Hermes couldn't answer this request, or 0
        self._session: Optional[_ActiveSession] = None
        self._generation = 0
        self._args: Any = None
        self._mode = DEFAULT_MODE
        self._status = "Stopped"
        self._state = "stopped"
        # The Bluetooth link, "connected" or a key of AWAY_NOTES. It is one way to talk
        # to Passport, and the keyboard is another, so it isn't Passport's own state.
        self._link = "disconnected"
        self.passport_known = False  # a Passport has connected to this PC before
        self._on_passport_known: Callable[[], None] = lambda: None
        self._needs_retry = False
        self._failure_reason: Optional[int] = None
        self._polishing = False
        self._progress: Optional["DictationProgress"] = None
        self._on_change: Optional[Callable[[], None]] = None
        self._on_notify = on_notify
        self._retry_lock = threading.Lock()
        self._retry_in_progress = False
        self._retry_thread: Optional[threading.Thread] = None

    def set_on_change(self, callback: Optional[Callable[[], None]]) -> None:
        with self._state_lock:
            self._on_change = callback

    def set_on_notify(self, callback: Optional[Callable[[str, str], None]]) -> None:
        with self._state_lock:
            self._on_notify = callback

    def set_on_passport_known(self, callback: Callable[[], None]) -> None:
        with self._state_lock:
            self._on_passport_known = callback

    def _ready_without_passport(self) -> bool:
        return self._session is not None and self._state in AWAY_NOTES and controls.usable()

    @property
    def status(self) -> str:
        with self._state_lock:
            return "Ready" if self._ready_without_passport() else self._status

    @property
    def state(self) -> str:
        with self._state_lock:
            return "ready" if self._ready_without_passport() else self._state

    @property
    def icon_colour(self) -> Tuple[int, int, int, int]:
        return ICON_COLOURS.get(self.state, ICON_COLOURS["disconnected"])

    @property
    def icon_color(self) -> Tuple[int, int, int, int]:
        return self.icon_colour

    @property
    def detail(self) -> str:
        state = self.state
        if state == "ready":
            text = controls.ready_text() or DETAILS["ready"]
            with self._state_lock:
                away = AWAY_NOTES.get(self._link, "") if self.passport_known else ""
            return f"{text}\n{away}" if away else text
        if state == "failed" and not self.has_saved_wav():
            return "Nothing was typed. " + controls.say_again()
        if state == "edit_failed":
            with self._edit_lock:
                if self._edit_ready:
                    return "The text could not be replaced. Choose Copy last edit in the tray menu."
        return DETAILS.get(state, "")

    @property
    def needs_retry(self) -> bool:
        with self._state_lock:
            return self._needs_retry

    @property
    def mode(self) -> str:
        with self._state_lock:
            return self._mode

    @property
    def polish(self) -> bool:
        args = self._args
        return bool(getattr(args, "polish", False)) if args is not None else False

    @property
    def ask(self) -> bool:
        with self._state_lock:
            return bool(self._ask)

    @property
    def can_copy_last_edit(self) -> bool:
        with self._edit_lock:
            return bool(self._last_edit_result)

    @property
    def can_copy_original(self) -> bool:
        with self._edit_lock:
            return bool(self._last_edit_original)

    @property
    def active(self) -> bool:
        with self._state_lock:
            return self._session is not None

    @property
    def dictation_progress(self) -> Optional["DictationProgress"]:
        with self._state_lock:
            return self._progress

    @property
    def progress(self) -> Optional["DictationProgress"]:
        return self.dictation_progress

    def _new_progress(self) -> Optional["DictationProgress"]:
        factory = self._progress_factory
        if factory is None:
            try:
                from bridge.progress import DictationProgress
            except Exception:
                return None
            factory = DictationProgress
        try:
            return factory()
        except Exception:
            return None

    @staticmethod
    def _reset_progress(progress: Optional["DictationProgress"]) -> None:
        if progress is None:
            return
        try:
            progress.reset()
        except Exception:
            pass

    @property
    def recovering(self) -> bool:
        with self._retry_lock:
            return self._retry_in_progress

    @property
    def can_retry_last(self) -> bool:
        return self.has_saved_wav()

    def has_saved_wav(self) -> bool:
        if self._failed_wav_exists is not None:
            try:
                return bool(self._failed_wav_exists())
            except Exception:
                return False
        try:
            from bridge.direct import latest_failed_wav

            return latest_failed_wav() is not None
        except Exception:
            return False

    def _notify_change(self) -> None:
        callback = self._on_change
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def _notify(self, message: str, title: str = "Passport") -> None:
        with self._state_lock:
            callback = self._on_notify
        if callback is not None:
            try:
                callback(message, title)
            except Exception:
                pass

    def _set_status(
        self,
        text: str,
        needs_retry: Optional[bool] = None,
        *,
        generation: Optional[int] = None,
        state: str = "disconnected",
    ) -> None:
        with self._state_lock:
            if generation is not None and generation != self._generation:
                return
            self._status = text
            self._state = state
            if needs_retry is not None:
                self._needs_retry = bool(needs_retry)
        self._notify_change()

    def _make_event_handler(self, generation: int, mode: str) -> Callable[[str, int], None]:
        def handler(name: str, number: int) -> None:
            print(f"event {name} {number}")
            if name == "connected":
                with self._state_lock:
                    if generation != self._generation:
                        return
                    self._link = "connected"
                    controls.update(device=True)
                    new, self.passport_known = not self.passport_known, True
                    self._needs_retry = False
                    if self._state == "transcribing":
                        pass  # the PC heard something before the Passport came back
                    elif self._failure_reason is not None:
                        self._state = "failed"
                        self._status = (
                            f"Failed: {failure_reason_text(self._failure_reason)}"
                        )
                    else:
                        self._state = "ready"
                        self._status = "Ready"
                if new:
                    self._on_passport_known()
                self._notify_change()
            elif name in EVENT_STATUS:
                text, state = EVENT_STATUS[name]
                with self._state_lock:
                    if generation != self._generation:
                        return
                    self._link = state
                    controls.update(device=False)
                    # Without the Passport, work from the keyboard goes on and so does its news.
                    keep = controls.usable() and self._state in (
                        "transcribing", "failed", "edit_failed", "select_text")
                if keep:
                    self._notify_change()
                else:
                    self._set_status(text, False, generation=generation, state=state)

        return handler

    def _make_dictation_handler(
        self, generation: int
    ) -> Callable[[Any], None]:
        def handler(status: Any) -> None:
            self.handle_dictation_status(status, generation=generation)

        return handler

    def _make_dictation_event_handler(
        self, generation: int
    ) -> Callable[[str, int], None]:
        def handler(event: str, number: int) -> None:
            if (event == "recording" or event == "recording_edit"
                    or event == "task_stop_press"):
                self._interrupt_ask_voice()
            if event == "recording_lost":
                self._recording_lost(bool(number), generation)
            if event == "typing_stopped" and self.has_saved_wav():
                self._notify(TYPING_STOPPED_TEXT)
            if event == "press_refused":
                self._notify(BUSY_TEXT)
            if event == "hermes_waiting":
                self._needs_ok(generation)
            if event == "hermes_unavailable":
                with self._state_lock:
                    if generation == self._generation:
                        self._hermes_code = int(number)
            if event == "cancelled":
                # A cancelled job sends the device no status, so nothing else ends it here.
                self._finish_request("Ready", generation)
            wake = False
            with self._state_lock:
                if generation != self._generation:
                    return
                if event.startswith("recording"):
                    self._polishing = False
                    wake = True
                elif event != "polishing" or self._state != "transcribing":
                    self._polishing = False
                    return
                else:
                    self._polishing = True
                    self._status = "Polishing\u2026"
            if wake or event == "polishing":
                self._notify_change()

        return handler

    def _make_edit_recovery_handler(
        self, generation: int
    ) -> Callable[[str, Optional[str]], None]:
        def handler(original: str, result: Optional[str]) -> None:
            self.handle_edit_recovery(original, result, generation=generation)

        return handler

    def handle_edit_recovery(
        self,
        original: Optional[str],
        result: Optional[str],
        *,
        generation: Optional[int] = None,
    ) -> None:
        if generation is not None and generation != self._generation:
            return
        changed = False
        with self._edit_lock:
            if isinstance(original, str) and original:
                if self._last_edit_original != original or (
                    result is None and self._last_edit_result is not None
                ):
                    changed = True
                self._last_edit_original = original
                if result is None:
                    self._last_edit_result = None
            if isinstance(result, str) and result:
                self._edit_ready = True
                if self._last_edit_result != result:
                    changed = True
                self._last_edit_result = result
        if changed:
            self._notify_change()

    def _copy_edit_text(self, text: Optional[str], message: str) -> bool:
        if not isinstance(text, str) or not text:
            return False
        try:
            if self._clipboard_factory is not None:
                clipboard = self._clipboard_factory()
            else:
                from bridge.direct import WindowsClipboard

                clipboard = WindowsClipboard()
            clipboard.set_text(text)
        except Exception:
            self._notify("Could not copy to the clipboard.")
            return False
        self._notify(message)
        return True

    def copy_last_edit(self) -> bool:
        with self._edit_lock:
            text = self._last_edit_result
        return self._copy_edit_text(text, "Last edit copied, paste with Ctrl+V")

    def copy_original(self) -> bool:
        with self._edit_lock:
            text = self._last_edit_original
        return self._copy_edit_text(text, "Original text copied, paste with Ctrl+V")

    def _recording_lost(self, kept: bool, generation: int) -> None:
        """Tell the user that the link dropped while they were talking."""
        with self._state_lock:
            if generation != self._generation:
                return
        self._notify_change()
        self._notify(
            "Passport lost the connection while you were talking. "
            + (
                "Your words up to then were kept. Choose Recover last dictation."
                if kept
                else "Nothing was sent. Say it again."
            )
        )

    def _needs_ok(self, generation: int) -> None:
        """Hermes stopped to ask for permission, which only its own window can give."""
        with self._state_lock:
            if generation != self._generation:
                return
            self._status = "Hermes needs your OK"
        self._notify_change()
        self._notify("Hermes needs your OK. Open Hermes Desktop to answer.")

    def _edit_failure(self, reason: Any = 0) -> Tuple[str, str]:
        """The status and the notice for a request that failed."""
        if reason == protocol.FAILED_NO_SPEECH:
            return "No words heard", controls.unheard()
        from bridge.hermes_asker import failure_text, is_offline

        code = self._hermes_code
        if code:
            status = "Hermes is offline" if is_offline(code) else "No answer"
            return status, failure_text(code)
        with self._edit_lock:
            edited = self._edit_ready
        if edited:
            return (
                "Edit failed",
                "Edit failed. Choose Copy last edit or Copy original in the tray.",
            )
        return "No answer", "Passport couldn't finish that. Nothing was changed. Try again."

    def _finish_request(self, text: str, generation: Optional[int]) -> None:
        """Leave "Editing\u2026" or "Transcribing\u2026" when a job ends with nothing typed.

        Any other state is newer than the job, such as a lost connection, and stays.
        """
        with self._state_lock:
            if generation is not None and generation != self._generation:
                return
            if self._state != "transcribing":
                return
            self._polishing = False
            self._state = "ready"
            self._status = text
        self._notify_change()

    def handle_dictation_status(
        self, status: Any, *, generation: Optional[int] = None
    ) -> None:
        if status is None:
            return
        try:
            code = status.code
            value = status.value
        except Exception:
            return
        if code == protocol.STATUS_TRANSCRIBING:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                if self._polishing:
                    return
                self._failure_reason = None
                self._state = "transcribing"
                self._status = "Transcribing\u2026"
            self._notify_change()
        elif code == protocol.STATUS_EDITING:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "transcribing"
                self._status = "Editing\u2026"
                self._hermes_code = 0
            if self._ask_controller is not None:
                self._ask_controller.failure_shown = False
            with self._edit_lock:
                self._edit_ready = False
            self._notify_change()
        elif code == protocol.STATUS_UPDATED:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "ready"
                self._status = "Updated"
            self._notify_change()
        elif code == protocol.STATUS_ANSWERED:
            self._finish_request("Answered", generation)
        elif code == protocol.STATUS_TASK_WORKING:
            # The task card shows the work from here on.
            self._finish_request("Ready", generation)
        elif code == protocol.STATUS_SELECT_TEXT_FIRST:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "select_text"
                self._status = "Select text first"
            self._notify_change()
            self._notify(
                "Select the text to edit before speaking your instruction."
            )
        elif code == protocol.STATUS_EDIT_FAILED:
            text, notice = self._edit_failure(value)
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "edit_failed"
                self._status = text
            self._notify_change()
            # The pill already says that it heard nothing. The panel shows the rest.
            shown = getattr(self._ask_controller, "failure_shown", False) is True
            if not shown and value != protocol.FAILED_NO_SPEECH:
                self._notify(notice)
        elif code == protocol.STATUS_READY_TO_COPY:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "ready"
                self._status = "Ready to copy"
            self._notify_change()
            self._notify("Edit ready. Choose Copy last edit in the tray.")
        elif code == protocol.STATUS_TYPED:
            try:
                chars = int(value)
            except (TypeError, ValueError):
                chars = 0
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "ready"
                self._status = f"Typed {chars:,} characters"
            self._notify_change()
        elif code == protocol.STATUS_SENT:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "ready"
                self._status = "Sent"
            self._notify_change()
        elif code == protocol.STATUS_FAILED:
            try:
                reason = int(value)
            except (TypeError, ValueError):
                reason = protocol.FAILED_OTHER
            text = f"Failed: {failure_reason_text(reason)}"
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = reason
                self._state = "failed"
                self._status = text
            self._notify_change()
            self._notify(
                f"{text}. Your audio could not be kept. Say it again."
                if not self.has_saved_wav()
                else "Passport heard no words. If you did talk, choose Recover last dictation."
                if reason == protocol.FAILED_NO_SPEECH
                else f"{text}. Your audio was kept. Choose Recover last dictation to try again."
            )

    def on_dictation_status(self, status: Any) -> None:
        self.handle_dictation_status(status)

    def _run_default_retry(self) -> Any:
        from bridge.direct import (
            MinutesPolisher,
            MinutesTranscriber,
            WindowsClipboard,
            find_minutes_exe,
            retry_latest_failed_wav,
        )

        args = self._args
        exe = find_minutes_exe(getattr(args, "minutes_exe", None))
        timeout = getattr(args, "timeout", None)
        if timeout is None:
            transcriber = MinutesTranscriber(exe)
        else:
            transcriber = MinutesTranscriber(exe, timeout=timeout)
        if self.polish:
            transcriber = _PolishingTranscriber(transcriber, MinutesPolisher(exe))
        return retry_latest_failed_wav(transcriber, WindowsClipboard())

    def _retry_worker(self) -> None:
        success = False
        try:
            runner = self._retry_runner or self._run_default_retry
            success = bool(runner())
            message = "Text copied, paste with Ctrl+V" if success else NOT_RECOVERED_TEXT
        except Exception as exc:
            success = False
            message = (
                "There are no words in that recording."
                if getattr(exc, "no_speech", False)
                else NOT_RECOVERED_TEXT
            )
        finally:
            with self._retry_lock:
                self._retry_in_progress = False
                self._retry_thread = None
        if success:
            with self._state_lock:
                self._failure_reason = None
                if self._state == "failed":
                    self._state = "ready"
                    self._status = "Copied. Paste with Ctrl+V"
        self._notify_change()
        self._notify(message)

    def retry_last_dictation(self) -> bool:
        with self._retry_lock:
            if self._retry_in_progress:
                return False
            if not self.has_saved_wav():
                return False
            self._retry_in_progress = True
        thread = threading.Thread(
            target=self._retry_worker, name="passport-retry", daemon=True
        )
        with self._retry_lock:
            self._retry_thread = thread
        try:
            thread.start()
        except Exception:
            with self._retry_lock:
                self._retry_in_progress = False
                self._retry_thread = None
            return False
        self._notify_change()
        return True

    def _make_done_handler(
        self,
        generation: int,
        progress: Optional["DictationProgress"] = None,
    ) -> Callable[[int, Optional[BaseException]], None]:
        def handler(code: int, error: Optional[BaseException]) -> None:
            print(f"session_end code {code} error {type(error).__name__ if error else 'none'}")
            with self._state_lock:
                if generation != self._generation:
                    return
                self._session = None
                self._status = "Stopped"
                self._state = "stopped"
                self._needs_retry = True
                self._link = "disconnected"
                controls.update(device=False)
            self._reset_progress(progress)
            self._notify_change()

        return handler

    def _stop_current(self) -> bool:
        with self._state_lock:
            session = self._session
            progress = self._progress
            self._generation += 1
        if session is None:
            self._reset_progress(progress)
            return True
        try:
            if not session.stop(self._stop_timeout):
                self._set_status("Passport did not stop", True, state="stopped")
                return False
            with self._state_lock:
                if self._session is session:
                    self._session = None
            return True
        finally:
            self._reset_progress(getattr(session, "progress", None))

    def _prepare_cable(self, args: Any) -> bool:
        try:
            if getattr(args, "audio_device", None) is None:
                sd = self._sounddevice_factory() if self._sounddevice_factory else None
                chosen = select_mme_cable_input(sd)
                args.audio_device = str(chosen["index"])
            if not getattr(args, "key", None):
                args.key = DEFAULT_KEY
            return True
        except Exception:
            return False

    def _launch(self, base_args: Any, mode: str) -> bool:
        args = base_args
        args.mode = mode
        if mode == "cable" and not self._prepare_cable(args):
            with self._state_lock:
                self._mode = mode
                self._status = "VB-Cable is not installed"
                self._state = "stopped"
                self._needs_retry = True
            self._notify_change()
            return False
        progress = self._new_progress()
        with self._state_lock:
            self._mode = mode
            self._generation += 1
            generation = self._generation
            self._progress = progress
            self._status = WAITING
            self._state = self._link = "disconnected"
            controls.update(device=False)
            self._needs_retry = False
            self._polishing = False
        self._notify_change()
        session = _ActiveSession(
            self._bridge_cli,
            args,
            self._make_event_handler(generation, mode),
            self._make_done_handler(generation, progress),
            on_dictation_status=self._make_dictation_handler(generation),
            on_dictation_event=self._make_dictation_event_handler(generation),
            on_edit_recovery=self._make_edit_recovery_handler(generation),
            progress=progress,
            on_conversation=self._ask_controller,
        )
        with self._state_lock:
            self._session = session
        try:
            session.start()
        except Exception as exc:
            with self._state_lock:
                if self._session is session:
                    self._session = None
                self._status = "Passport did not start"
                self._state = "stopped"
                self._needs_retry = True
            self._reset_progress(progress)
            self._notify_change()
            return False
        return True

    def start(self, args: Any, mode: Optional[str] = None) -> bool:
        if mode is not None and mode not in ("direct", "cable"):
            raise ValueError("mode must be 'direct' or 'cable'")
        target = mode or (getattr(args, "mode", None) if args is not None else None) or DEFAULT_MODE
        if target not in ("direct", "cable"):
            raise ValueError("mode must be 'direct' or 'cable'")
        if args is None:
            return False
        with self._op_lock:
            if not self._stop_current():
                return False
            self._args = copy.copy(args)
            return self._launch(self._args, target)

    def retry(self) -> bool:
        with self._op_lock:
            if self._args is None:
                return False
            if not self._stop_current():
                return False
            return self._launch(self._args, self._mode)

    def switch_mode(self, mode: str) -> bool:
        if mode not in ("direct", "cable"):
            raise ValueError("mode must be 'direct' or 'cable'")
        with self._op_lock:
            if not self._stop_current():
                return False
            if self._args is None:
                return False
            return self._launch(self._args, mode)

    def toggle_mode(self) -> bool:
        with self._op_lock:
            target = "cable" if self._mode == "direct" else "direct"
            return self.switch_mode(target)

    def set_polish(self, enabled: bool) -> bool:
        """Update the shared args so the running session sees it on the next dictation.

        No restart and no Bluetooth reconnect are needed to change polishing.
        """

        with self._op_lock:
            if self._args is None:
                return False
            self._args.polish = bool(enabled)
            return True

    def set_ask(self, enabled: bool) -> bool:
        with self._state_lock:
            self._ask = bool(enabled)
        if not self._ask:
            self._interrupt_ask_voice()
        return True

    def set_ask_controller(self, controller: Any) -> None:
        with self._state_lock:
            self._ask_controller = controller

    def _interrupt_ask_voice(self) -> None:
        controller = self._ask_controller
        if controller is None:
            return
        hush = getattr(controller, "hush", None)
        if callable(hush):
            try:
                hush()
            except Exception:
                pass

    def stop(self) -> bool:
        with self._op_lock:
            stopped = self._stop_current()
            if stopped:
                self._set_status("Stopped", False, state="stopped")
            return stopped


def create_icon_image(pil_module: Any = None, colour: Any = None) -> Any:
    if pil_module is None:
        from PIL import Image, ImageDraw
    else:
        Image, ImageDraw = pil_module
    if colour is None:
        fill = DEFAULT_ICON_COLOUR
    elif isinstance(colour, str):
        if colour not in ICON_COLOURS:
            raise ValueError("unknown tray colour state")
        fill = ICON_COLOURS[colour]
    else:
        fill = tuple(colour)
        if len(fill) != 4:
            raise ValueError("colour must be an RGBA tuple")
        fill = tuple(int(channel) for channel in fill)
        if any(channel < 0 or channel > 255 for channel in fill):
            raise ValueError("colour channels must be between 0 and 255")
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=fill)
    draw.rounded_rectangle((27, 15, 37, 41), radius=5, fill=(255, 255, 255, 255))
    draw.arc((18, 23, 46, 51), start=0, end=180, fill=(255, 255, 255, 255), width=4)
    draw.line((32, 48, 32, 56), fill=(255, 255, 255, 255), width=4)
    draw.line((23, 57, 41, 57), fill=(255, 255, 255, 255), width=4)
    return image


def needs_setup() -> bool:
    try:
        return config.load() is None
    except Exception:
        return True


def _load_ask_flag(key: str) -> bool:
    return config.read_raw().get(key) is not False


def load_ask() -> bool:
    return _load_ask_flag("ask")


def load_ask_speak() -> bool:
    return config.read_raw().get("ask_speak") is True


def load_computer_use() -> Optional[bool]:
    data = config.read_raw()
    value = data.get("task_access")
    if isinstance(value, bool):
        return value
    # Before 0.8.0 the saved yes covered clicks only, and each task asked about files and
    # commands. That yes is asked for once more. A no stays a no.
    return False if data.get("computer_use") is False else None


def save_ask(enabled: bool) -> None:
    config.set_key("ask", bool(enabled))


def load_dictation_key() -> str:
    return raw_config.dictation_key(config.read_raw())


def save_dictation_key(key: str) -> None:
    config.set_key("dictation_key", key)


def load_passport_known() -> bool:
    return config.read_raw().get("passport_known") is True


def save_passport_known() -> None:
    config.set_key("passport_known", True)


def save_ask_speak(enabled: bool) -> None:
    config.set_key("ask_speak", bool(enabled))


def hermes_desktop_installed() -> bool:
    try:
        from bridge.hermes_command import find_hermes_command

        return find_hermes_command() is not None
    except Exception:
        return False


def save_computer_use(enabled: bool) -> None:
    config.set_key("task_access", bool(enabled))


def load_default_skills() -> Dict[str, str]:
    from bridge import skills

    result: Dict[str, str] = dict(skills.DEFAULT_APP_SKILLS)
    saved = config.read_raw().get("default_skills")
    if not isinstance(saved, dict):
        return result
    for app in skills.SKILL_APPS:
        value = saved.get(app)
        if isinstance(value, str):
            result[app] = value
    return result


def save_default_skill(app: str, skill_name: str) -> None:
    from bridge import skills

    if app not in skills.SKILL_APPS:
        raise ValueError(f"invalid skill app: {app!r}")
    saved = config.read_raw().get("default_skills")
    defaults = dict(saved) if isinstance(saved, dict) else {}
    defaults[app] = skill_name
    config.set_key("default_skills", defaults)


def build_task_workbench(
    goal: str,
    *,
    skills_root: Optional[Path] = None,
    default_skills_loader: Callable[[], Dict[str, str]] = load_default_skills,
) -> Any:
    import uuid

    from bridge import office_com, skills
    from bridge.dsh_engine import dsh_workspace
    from bridge.task_cua import front_window, window_program
    from bridge.workbench import TaskWorkbench

    foreground_program: Optional[str] = None
    try:
        front = front_window()
        if front:
            foreground_program = window_program(front.get("window_id"))
    except Exception:
        foreground_program = None
    try:
        active_doc = office_com.discover_active_document(
            foreground_program=foreground_program
        )
    except Exception:
        active_doc = None

    # DeepSeek Harness's sandbox allows writing only inside its workspace.
    work_dir = (
        dsh_workspace()
        / "tasks"
        / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    )
    work_dir.mkdir(parents=True, exist_ok=True)

    excel_backup = None
    if active_doc is not None and getattr(active_doc, "app", None) == "excel":
        try:
            excel_backup = office_com.backup_excel_workbook(active_doc, work_dir)
        except Exception:
            excel_backup = None

    root = skills_root or skills.skills_dir()
    skills.share_with_tasks(root)
    try:
        installed = skills.list_skills(root)
    except Exception:
        installed = ()
    try:
        defaults = default_skills_loader()
    except Exception:
        defaults = dict(skills.DEFAULT_APP_SKILLS)
    selection = skills.resolve_skills(
        goal,
        active_doc.app if active_doc else None,
        installed,
        defaults,
    )

    print(
        f"workbench doc={active_doc.app if active_doc else 'none'} skills={len(installed)}",
        flush=True,
    )

    return TaskWorkbench(
        work_dir=work_dir,
        skills_dir=root,
        active_doc=active_doc,
        excel_backup=excel_backup,
        selected_skills=selection,
    )


def _save_main(**changes: Any) -> None:
    saved = config.load() or config.Config(name=config.default_name(), mode=DEFAULT_MODE)
    config.save(replace(saved, **changes))


def save_mode(mode: str) -> None:
    _save_main(mode=mode)


def save_polish(enabled: bool) -> None:
    _save_main(polish=bool(enabled))


class _PolishingTranscriber:
    """Transcribe with Minutes, then polish the text; polishing never loses text."""

    def __init__(self, transcriber: Any, polisher: Any) -> None:
        self._transcriber = transcriber
        self._polisher = polisher

    def transcribe(self, wav_path: str) -> str:
        text = self._transcriber.transcribe(wav_path)
        if not isinstance(text, str) or not text:
            return text
        try:
            polished = self._polisher.polish(text)
        except Exception:
            return text
        try:
            from bridge.direct import MAX_TEXT_CHARS, _is_supported_text
        except Exception:
            return text
        if (
            isinstance(polished, str)
            and polished
            and len(polished) <= MAX_TEXT_CHARS
            and _is_supported_text(polished)
        ):
            return polished
        return text


class SignIn:
    """Start at sign-in, offered only for the packaged app, which has a file to start."""

    def available(self) -> bool:
        return install.running_exe() is not None

    def enabled(self) -> bool:
        try:
            return install.is_installed()
        except Exception:
            return False

    def set(self, enabled: bool) -> None:
        if enabled:
            install.install()
        else:
            install.clear_start_at_signin()


class AskHotkey:
    """Registers Ctrl+Alt+/ with RegisterHotKey on its own message-loop thread."""

    def __init__(
        self,
        on_trigger: Callable[[], Any],
        hotkey_id: int = HOTKEY_ID,
        modifiers: int = HOTKEY_MOD_ALT | HOTKEY_MOD_CONTROL | HOTKEY_MOD_NOREPEAT,
        vk: int = HOTKEY_VK,
    ) -> None:
        self._on_trigger = on_trigger
        self._hotkey_id = hotkey_id
        self._modifiers = modifiers
        self._vk = vk
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready = threading.Event()
        self._registered = False
        self._failed = False
        self._lock = threading.Lock()

    @property
    def registered(self) -> bool:
        return self._registered

    @property
    def failed(self) -> bool:
        return self._failed

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._ready.clear()
            self._registered = False
            self._failed = False
            self._thread = threading.Thread(
                target=self._run, name="passport-hotkey", daemon=True
            )
            self._thread.start()
        self._ready.wait(2.0)

    def _run(self) -> None:
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._thread_id = int(kernel32.GetCurrentThreadId())
            ok = bool(
                user32.RegisterHotKey(
                    None,
                    self._hotkey_id,
                    self._modifiers,
                    self._vk,
                )
            )
        except Exception:
            ok = False
        if not ok:
            self._failed = True
            self._registered = False
            self._ready.set()
            return
        self._registered = True
        self._ready.set()
        msg = wintypes.MSG()
        try:
            while True:
                result = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if result <= 0 or msg.message == WM_QUIT:
                    break
                if msg.message == WM_HOTKEY and int(msg.wParam) == self._hotkey_id:
                    try:
                        self._on_trigger()
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                user32.UnregisterHotKey(None, self._hotkey_id)
            except Exception:
                pass
            self._registered = False

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            thread_id = self._thread_id
            self._thread = None
        if thread is None:
            return
        if thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(int(thread_id), WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread is not threading.current_thread():
            thread.join(1.0)
        self._thread_id = None


def _task_runtime() -> Any:
    try:
        from bridge.dsh_engine import find_dsh_runtime

        return find_dsh_runtime()
    except Exception:
        return None


def _task_event(name: str, number: int) -> None:
    print(f"event {name} {int(number)}", flush=True)


# From a press on the highlighted control to the request for the next step.
PRESS_SETTLE_MS = 300


class _NullDecoder:
    def reset(self) -> None:
        pass

    def decode(self, frame: Any) -> bytes:
        return b""


class _NullTranscriber:
    def transcribe(self, path: Any) -> str:
        return ""


class _NullPaster:
    def paste(self, text: str) -> None:
        pass


class _NullFocus:
    def current(self) -> Any:
        return None


class _DrawingTurn:
    """One request that Hermes may answer with a drawing. Used from its own thread."""

    def __init__(self, controller: Any, picture: Any, up: bool) -> None:
        self._controller = controller
        self._picture = picture
        self.up = up
        self.epoch = controller._epoch
        self.canvas: Any = None
        self.begun = False
        self._sent = ""

    def _on_tk(self, work: Callable[[], Any], seconds: float) -> Any:
        done = threading.Event()
        found: List[Any] = []

        def run() -> None:
            try:
                found.append(work())
            finally:
                done.set()

        self._controller._schedule(run)
        done.wait(seconds)
        return found[0] if found else None

    def guide(self) -> str:
        """The drawing rules for this screen. The browser starts meanwhile."""
        from bridge.explain import guide

        def ready() -> Any:
            stage = self._controller._ensure_drawing()
            if stage is None or not stage.available:
                return None
            stage.prepare()
            return self._controller._drawing_canvas()

        self.canvas = self._on_tk(ready, 5.0)
        if self.canvas is None:
            raise RuntimeError("no drawing")
        return guide(self.canvas, self._picture)

    def feed(self, program: str, done: bool) -> None:
        if program == self._sent and not done:
            return
        self._sent = program
        self._controller._schedule(lambda: self._controller._draw(self, program, done))

    def lines(self) -> Optional[List[str]]:
        """What the drawing says. None when it can't be shown."""
        stage = self._on_tk(lambda: self._controller._drawing, 5.0)
        return stage.wait_for_lines(8.0) if stage is not None else None


class AskPanelController:
    """Feeds the Tk Ask panel from pipeline callbacks and panel actions."""

    def __init__(
        self,
        root: Any = None,
        scale: Optional[float] = None,
        *,
        panel_factory: Optional[Callable[[Callable[[str, Any], None]], Any]] = None,
        load_selection: Optional[Callable[[], Any]] = None,
        clipboard_factory: Optional[Callable[[], Any]] = None,
        post: Optional[Callable[[Callable[[], None]], None]] = None,
        snip_factory: Optional[Callable[[Any, Optional[float]], Any]] = None,
        web_enabled: Optional[Callable[[], bool]] = None,
        visuals_factory: Optional[Callable[[Any, Optional[float]], Any]] = None,
        task_controller_factory: Optional[Callable[[], Any]] = None,
        escape_factory: Optional[Callable[[Callable[[], None]], Any]] = None,
        voice_enabled: Optional[Callable[[], bool]] = None,
        guide_presenter_factory: Optional[Callable[[Any], Any]] = None,
        confirm_hands_free: Optional[Callable[[], bool]] = None,
        guide_listener_factory: Optional[
            Callable[[Callable[[str], str]], Any]
        ] = None,
        hands_free_clock: Optional[Callable[[], float]] = None,
        scope_registry: Any = None,
        local_pipeline_factory: Optional[Callable[[], Any]] = None,
        hands: Any = None,
        drawing_factory: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self._root = root
        # An answer opens without the keyboard focus, so Escape is caught while it shows.
        self._escape_factory = escape_factory
        self._escape: Any = None
        self._scale = scale
        self._panel_factory = panel_factory
        self._about: Any = None
        self.failure_shown = False  # the panel shows why the last request failed
        self._load_selection = load_selection
        self._clipboard_factory = clipboard_factory
        self._post = post
        self._snip_factory = snip_factory
        self._snip: Any = None
        self._web_enabled = web_enabled
        self._visuals_factory = visuals_factory
        self._visuals: Any = None
        self._task_controller_factory = task_controller_factory
        self._task_controller: Any = None
        self._voice_enabled = voice_enabled
        self._speak_ask = False
        self._guide_presenter_factory = guide_presenter_factory
        self._guide: Any = None
        self._drawing_factory = drawing_factory
        self._drawing: Any = None
        self._confirm_hands_free = confirm_hands_free
        self._guide_listener_factory = guide_listener_factory
        self._hands_free_clock = hands_free_clock
        self._live: Any = None
        self._device_status: Optional[Callable[[Any], None]] = None
        self._lock = threading.Lock()
        self._panel: Any = None
        self._view: Any = None
        self._pipeline: Any = None
        self._last_question: Optional[str] = None
        self._recent: Deque[str] = deque(maxlen=RECENT_REQUESTS)  # the newest first, until Passport quits
        self._came_from = 0  # the window that had the keyboard before the panel took it
        self._reading: Any = None  # the selected cells of the window in _reading_from
        self._reading_from = (0, 0.0)
        self._look_app = ""
        self._stream: Optional[Tuple[int, str]] = None  # text that waits to be drawn
        self._stream_lock = threading.Lock()
        self._epoch = 0
        self._opening = 0
        self.voice: Any = None  # this PC's microphone (bridge.pc_voice)
        self._voice_parts: Tuple[Any, Any] = (None, None)
        self._replacing = False
        self._scope_registry = scope_registry
        self._local_pipeline_factory = local_pipeline_factory
        self._desktop_gateway: Any = None
        self._task_router: Any = None
        self._hands = hands
        self._asker: Any = None

    def hermes_asker(self) -> Any:
        gateway = self.desktop_gateway()
        hands = self._hands
        if gateway is None or hands is None:
            return None
        try:
            from bridge.hermes_asker import HermesAsker

            # One for as long as the gateway lasts: it knows the question before.
            if self._asker is None or not self._asker.uses(gateway, hands):
                self._asker = HermesAsker(gateway, hands)
            return self._asker
        except Exception:
            return None

    def hermes_installed(self) -> bool:
        try:
            return bool(hermes_desktop_installed())
        except Exception:
            return False

    def web_enabled(self) -> bool:
        callback = self._web_enabled
        if callback is None:
            return True
        try:
            return bool(callback())
        except Exception:
            return False

    def speak_ask(self) -> bool:
        callback = self._voice_enabled
        if callback is None:
            return bool(self._speak_ask)
        try:
            return bool(callback())
        except Exception:
            return False

    def set_speak_ask(self, enabled: bool) -> None:
        self._speak_ask = bool(enabled)
        if not self._speak_ask:
            self.stop_voice()

    def _stop_presenter_voice(self) -> None:
        presenter = self._guide
        if presenter is None:
            return
        stop = getattr(presenter, "stop_voice", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass

    def stop_voice(self) -> None:
        live = self._live
        if live is not None and live.active:
            self._stop_hands_free("voice_stop")
        else:
            self._stop_presenter_voice()

    def _stop_hands_free(
        self, reason: str = "", hint: Optional[str] = None
    ) -> None:
        live = self._live
        if live is None:
            return
        live.stop(reason, hint)

    def hush(self, stop_live: bool = True) -> None:
        """Stop talking and pointing. An answer that Hermes still works on goes on."""
        live = self._live
        if stop_live and live is not None and live.active:
            self._stop_hands_free("interrupted")
        else:
            self._stop_presenter_voice()
        if self._drawing is not None:
            self._schedule(self._hush_drawing)
        presenter = self._guide
        cancel = getattr(presenter, "cancel_cue", None) if presenter is not None else None
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass

    def interrupt(self, stop_live: bool = True) -> None:
        """Stop everything of the last request, the answer and the one in line too."""
        drop = getattr(self._current_pipeline(), "drop_next_request", None)
        if callable(drop):
            drop()  # first, or it starts as soon as the answer stops
        self.hush(stop_live)
        gateway = self._desktop_gateway
        if gateway is not None:
            try:
                gateway_cancel = getattr(gateway, "cancel", None)
                if callable(gateway_cancel):
                    gateway_cancel()
            except Exception:
                pass

    def _settle(self, stop_live: bool = True) -> None:
        """Make room for a request, but never stop the answer it waits for."""
        if getattr(self._current_pipeline(), "ask_busy", False) is True:
            self.hush(stop_live)
        else:
            self.interrupt(stop_live)

    def _ensure_drawing(self) -> Any:
        """The drawing on the screen. Tk thread only."""
        if self._drawing is not None or self._root is None:
            return self._drawing
        try:
            if callable(self._drawing_factory):
                self._drawing = self._drawing_factory(self)
            else:
                from bridge.explain_stage import DrawingStage
                from bridge.silk import reduced_motion

                self._drawing = DrawingStage(
                    self._schedule,
                    self._root.after,
                    self._root.after_cancel,
                    voice_enabled=self.speak_ask,
                    still=reduced_motion,
                    on_event=lambda name, number: print(f"event {name} {number}", flush=True),
                    on_part=self._ask_about_part,
                    on_save=self._save_drawing,
                    on_close=self._clear_drawing,
                )
        except Exception:
            self._drawing = None
        return self._drawing

    def drawing_turn(self, picture: Any, follow_up: bool) -> Any:
        """What a request needs to be answered with a drawing, or None."""
        stage = self._drawing
        if self._root is None or (stage is not None and not stage.available):
            return None
        return _DrawingTurn(self, picture, follow_up and stage is not None and stage.finished)

    def _drawing_canvas(self) -> Any:
        from bridge.explain import make_canvas
        from bridge.overlay import _work_area

        panel = self._ensure_panel()
        room = getattr(panel, "dock_rect", None)
        return make_canvas(
            _work_area(None), self._scale or 1.0, room() if callable(room) else None
        )

    def _hush_drawing(self) -> None:
        if self._drawing is not None:
            self._drawing.hush()

    def _clear_drawing(self) -> None:
        if self._drawing is None or not self._drawing.showing:
            return
        self._drawing.clear()
        self._dock_panel(False)

    def _drop_half_drawing(self) -> None:
        """The request that was drawing ended early. A part of a drawing explains nothing."""
        if self._drawing is not None and self._drawing.half:
            self._clear_drawing()

    def _dock_panel(self, on: bool) -> None:
        dock = getattr(self._panel, "dock", None)
        if callable(dock):
            dock(on)

    def _draw(self, turn: Any, program: str, done: bool) -> None:
        """Show as much of the program as has come. Tk thread only."""
        stage = self._drawing
        if stage is None or turn.epoch != self._epoch:
            return
        if not turn.begun:
            from bridge.explain import goes_on

            keep = goes_on(program, stage.program, done)
            if keep is None:
                return
            turn.begun = True
            self._clear_visuals()
            self._dock_panel(True)
            stage.begin(turn.canvas or self._drawing_canvas(), keep=keep)
            self._catch_escape(True)  # the panel may still be closed
        stage.feed(program, done)

    def _ask_about_part(self, part: str) -> None:
        view = self._view_state()
        if view.mode != "closed" and view.conversation is not None and not view.busy:
            self._ask_again(f"What does the {part} do?")

    def _save_drawing(self, picture: Any) -> None:
        stage = self._drawing

        def work() -> None:
            from bridge.explain_stage import save_picture

            path = save_picture(picture)
            print(f"event drawing_saved {int(path is not None)}", flush=True)
            self._schedule(lambda: stage.saved(path))

        _in_thread(work, "drawing-save")

    def _ensure_guide(self) -> Any:
        if self._guide is not None:
            return self._guide
        factory = self._guide_presenter_factory
        if callable(factory):
            try:
                presenter = factory(self)
            except Exception:
                return None
        else:
            from bridge import guide_presenter

            root = self._root
            scale = self._scale if self._scale is not None else 1.0
            after = getattr(root, "after", None) if root is not None else None
            cancel = (
                getattr(root, "after_cancel", None)
                if root is not None
                else None
            )
            presenter = guide_presenter.GuidePresenter(
                root,
                scale,
                schedule=self._schedule,
                after=after,
                cancel=cancel,
                voice_enabled=self.speak_ask,
                on_target=lambda rect: self._avoid_guide_target(rect),
                on_press=self._on_target_press,
            )
        if presenter is not None:
            self._guide = presenter
        return presenter

    def _on_target_press(self) -> None:
        """The user pressed the highlighted control, so look at what it did.

        Asking them to press Next step instead would close the menu they opened.
        """
        after = getattr(self._root, "after", None)
        pipeline = self._current_pipeline()
        conversation = getattr(pipeline, "conversation", None)
        if callable(after) and self._companion_guide_answer(conversation):
            after(PRESS_SETTLE_MS, lambda: self._follow_press(conversation))

    def _follow_press(self, conversation: Any, tries: int = 10) -> None:
        from bridge.ask_panel import PRESSED_TEXT
        from bridge.screen import belongs_to

        pipeline = self._current_pipeline()
        view = self._view_state()
        if (
            getattr(pipeline, "conversation", None) is not conversation
            or view.conversation is not conversation
            or view.mode == "closed"
            or view.busy
            or view.listening
        ):
            return
        front = self._guide_foreground()
        if not front:  # between two windows, as when a dialog opens
            if tries > 1:
                self._root.after(PRESS_SETTLE_MS, lambda: self._follow_press(conversation, tries - 1))
            return
        if not belongs_to(front, self._conversation_hwnd(conversation)):
            return
        live = self._live
        if live is None or not live.active:
            self._ask_again(PRESSED_TEXT)
            return
        self._stop_presenter_voice()
        if not live.hear(PRESSED_TEXT) and tries > 1:
            self._root.after(PRESS_SETTLE_MS, lambda: self._follow_press(conversation, tries - 1))

    def _avoid_guide_target(self, rect: Any) -> None:
        panel = self._panel
        avoid = getattr(panel, "avoid_target", None)
        if callable(avoid):
            try:
                avoid(rect)
            except Exception:
                pass

    def _ensure_live(self) -> Any:
        if self._live is not None:
            return self._live
        from bridge.guide_listen import GuideListener
        from bridge.guide_live import GuideLive

        root = self._root
        after = getattr(root, "after", None) if root is not None else None
        cancel = (
            getattr(root, "after_cancel", None) if root is not None else None
        )
        factory = self._guide_listener_factory
        if factory is None:
            factory = lambda transcribe: GuideListener(transcribe)
        kwargs: Dict[str, Any] = {}
        if self._hands_free_clock is not None:
            kwargs["clock"] = self._hands_free_clock
        self._live = GuideLive(
            schedule=self._schedule,
            after=after,
            cancel=cancel,
            listener_factory=factory,
            foreground=self._guide_foreground,
            is_speaking=self._guide_is_speaking,
            on_update=self._on_hands_free_update,
            on_stop=self._on_hands_free_stop,
            **kwargs,
        )
        return self._live

    def _on_hands_free_stop(self, reason: str) -> None:
        if reason in ("unexpected", "non_guide"):
            return
        self._stop_presenter_voice()

    def _guide_foreground(self) -> int:
        presenter = self._guide
        if presenter is None:
            return 0
        foreground = getattr(presenter, "foreground", None)
        if not callable(foreground):
            return 0
        try:
            value = foreground()
        except Exception:
            return 0
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def _guide_is_speaking(self) -> bool:
        presenter = self._guide
        if presenter is None:
            return False
        check = getattr(presenter, "is_speaking", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:
            return False

    def _on_hands_free_update(
        self, state: Optional[str], hint: Optional[str]
    ) -> None:
        from bridge.guide_live import STATUS_TEXT

        label = STATUS_TEXT.get(state) if isinstance(state, str) else None

        def work() -> None:
            if self._view_state().mode == "closed":
                return
            self._apply(("hands_free", (label, hint)), False)

        self._schedule(work)

    def _ask_hands_free_consent(self) -> bool:
        confirm = self._confirm_hands_free
        if confirm is not None:
            try:
                return bool(confirm())
            except Exception:
                return False
        parent = self._root
        panel = self._panel
        if panel is not None:
            top = getattr(panel, "_top", None)
            if top is not None:
                parent = top
        if parent is None:
            return False
        try:
            from tkinter import messagebox

            return bool(
                messagebox.askokcancel(
                    "Hands-free guide",
                    "Hands-free listens to this computer's microphone between answers.\n\n"
                    "Audio stays on this computer. Questions and app screenshots may go "
                    "to Hermes. Passport takes no computer actions.\n\n"
                    "Press Esc or Stop to end Hands-free.",
                    parent=parent,
                    default=messagebox.CANCEL,
                )
            )
        except Exception:
            return False

    @staticmethod
    def _companion_guide_answer(conversation: Any) -> bool:
        if conversation is None or not getattr(
            conversation, "is_companion", False
        ):
            return False
        turns = getattr(conversation, "turns", ())
        if not turns:
            return False
        latest = turns[-1]
        if getattr(latest, "mode", "answer") != "answer":
            return False
        return getattr(latest, "guide", None) is not None

    def _start_hands_free(self) -> None:
        view = self._view_state()
        conversation = view.conversation
        if view.mode == "closed" or view.notice is not None:
            return
        if view.busy or view.listening or not self._companion_guide_answer(
            conversation
        ):
            return
        pipeline = self._current_pipeline()
        if pipeline is None or getattr(pipeline, "conversation", None) is not conversation:
            return
        live = self._ensure_live()
        if live.active:
            return
        if not self._ask_hands_free_consent():
            return
        self._stop_presenter_voice()
        view = self._view_state()
        if view.mode == "closed" or view.conversation is not conversation:
            return
        if self._current_pipeline() is not pipeline:
            return
        target = self._conversation_hwnd(conversation)
        if not target:
            return
        self._restore_guide_focus(conversation)
        live.start(pipeline, conversation, target)

    def attach_device_status(self, send: Optional[Callable[[Any], None]]) -> None:
        """Remember how to show task progress on the Passport screen."""
        self._device_status = send

    def task_event(self, name: str, number: int) -> None:
        _task_event(name, number)
        from bridge.status import status_from_task_event

        status = status_from_task_event(name)
        send = self._device_status
        if status is None or send is None:
            return
        try:
            send(status)
        except Exception:
            pass

    def _build_task_controller(self) -> Any:
        from bridge.task_controller import TaskController

        return TaskController(
            self._root,
            self._scale,
            post=self._schedule,
            load_consent=load_computer_use,
            save_consent=save_computer_use,
            on_event=self.task_event,
            find_runtime=_task_runtime,
            origin=self.wave_origin,
            workbench_factory=build_task_workbench,
        )

    def _ensure_task_controller(self) -> Any:
        if self._task_controller is not None:
            return self._task_controller
        try:
            factory = self._task_controller_factory
            if callable(factory) and self._factory_takes_scope(factory):
                from bridge.scope import ScopedTaskRouter

                router = ScopedTaskRouter(factory, self.active_scope)
                self._task_router = router
                controller = router
            elif callable(factory):
                controller = factory()
            else:
                from bridge.scope import ScopedTaskRouter

                router = ScopedTaskRouter(
                    self._build_scoped_task_controller, self.active_scope
                )
                self._task_router = router
                controller = router
        except Exception:
            controller = None
        if controller is not None:
            self._task_controller = controller
        return controller

    @staticmethod
    def _factory_takes_scope(factory: Any) -> bool:
        try:
            parameters = inspect.signature(factory).parameters
        except (TypeError, ValueError):
            return False
        return "scope_id" in parameters

    def _build_scoped_task_controller(self, scope_id: str) -> Any:
        from bridge.task_controller import TaskController

        return TaskController(
            self._root,
            self._scale,
            post=self._schedule,
            load_consent=load_computer_use,
            save_consent=save_computer_use,
            on_event=self.task_event,
            find_runtime=_task_runtime,
            origin=self.wave_origin,
            workbench_factory=build_task_workbench,
            scope_id=scope_id,
        )

    def active_scope(self) -> str:
        registry = self._scope_registry
        if registry is None:
            try:
                from bridge.scope import ScopeRegistry

                registry = ScopeRegistry()
                self._scope_registry = registry
            except Exception:
                return "personal"
        try:
            return registry.active().id
        except Exception:
            return "personal"

    def set_scope(self, scope_id: str) -> None:
        previous = None
        try:
            previous = self.active_scope()
        except Exception:
            previous = None
        registry = self._scope_registry
        if registry is None:
            try:
                from bridge.scope import ScopeRegistry

                registry = ScopeRegistry()
                self._scope_registry = registry
            except Exception:
                return
        try:
            registry.select(scope_id)
        except Exception:
            return
        router = self._task_router
        if router is not None:
            try:
                router.switch_scope(scope_id)
            except Exception:
                pass
        if previous != scope_id:
            self._schedule(self._close_conversation)
            self._close_desktop_gateway()

    def task_enabled(self) -> bool:
        controller = self._ensure_task_controller()
        if controller is None:
            return False
        try:
            return bool(controller.enabled())
        except Exception:
            return False

    def task_active(self) -> bool:
        controller = self._task_controller
        if controller is None:
            return False
        try:
            active = controller.active
            if callable(active):
                active = active()
            return bool(active)
        except Exception:
            return False

    def task_takes_notes(self) -> bool:
        controller = self._task_controller
        if controller is None:
            return False
        try:
            return bool(controller.takes_notes())
        except Exception:
            return False

    def put_away_task_result(self) -> None:
        controller = self._task_controller
        if controller is None:
            return
        try:
            controller.put_away_result()
        except Exception:
            pass

    def stop_task(self) -> None:
        self.interrupt()
        controller = self._task_controller
        if controller is None:
            return
        try:
            controller.stop()
        except Exception:
            pass

    def on_task_note(self, text: Any) -> None:
        self.interrupt()
        controller = self._ensure_task_controller()
        if controller is None:
            return
        try:
            controller.add_note(text)
        except Exception:
            pass

    def on_task(self, goal: Any, background: bool = False) -> None:
        self.interrupt()
        controller = self._ensure_task_controller()
        if controller is None:
            return
        try:
            controller.start(goal, bool(background))
        except Exception:
            pass

    def _view_state(self) -> Any:
        if self._view is None:
            from bridge.ask_panel import PanelView

            self._view = PanelView()
        return self._view

    def attach_pipeline(self, pipeline: Any) -> None:
        with self._lock:
            self._pipeline = pipeline
        factory = self._clipboard_factory
        if callable(factory) and pipeline is not None:
            try:
                clipboard = factory()
            except Exception:
                clipboard = None
            if clipboard is not None:
                try:
                    pipeline._clipboard = clipboard
                except Exception:
                    pass
        if self._root is not None:
            self._schedule(self._ensure_visuals)
            self._schedule(self._prepare_panel)
            self._schedule(self.prepare_task)
        self._hand_over(pipeline)

    def _hand_over(self, pipeline: Any) -> None:
        """Let the open panel go on with a pipeline that has just started."""
        view = self._view
        conversation = getattr(view, "conversation", None)
        adopt = getattr(pipeline, "adopt_conversation", None)
        if conversation is None or view.mode == "closed" or not callable(adopt):
            return
        try:
            adopt(conversation)
        except Exception:
            pass

    def detach_pipeline(self, pipeline: Any) -> None:
        with self._lock:
            if self._pipeline is not pipeline:
                return
            self._pipeline = None
        view = self._view
        if view is None or view.mode == "closed" or not view.busy:
            return
        epoch = self._epoch

        def work() -> None:
            # Nobody is left to finish this answer, so give the box back.
            view = self._view
            if self._epoch == epoch and view is not None and view.busy:
                self._apply(("failed", INTERRUPTED_TEXT), False)

        self._schedule(work)

    def prepare_task(self) -> None:
        try:
            controller = self._ensure_task_controller()
            if controller is None:
                return
            available = getattr(controller, "available", None)
            if callable(available) and not available():
                return
            prepare = getattr(controller, "prepare", None)
            if callable(prepare):
                prepare()
        except Exception:
            pass

    def wave_origin(self) -> Any:
        visuals = self._visuals
        if visuals is None:
            return None
        method = getattr(visuals, "wave_origin", None)
        if not callable(method):
            return None
        try:
            return method()
        except Exception:
            return None

    def _current_pipeline(self) -> Any:
        with self._lock:
            return self._pipeline

    def _ensure_panel(self) -> Any:
        if self._panel is not None:
            return self._panel
        if self._panel_factory is not None:
            self._panel = self._panel_factory(self._on_action)
            return self._panel
        if self._root is not None:
            from bridge.ask_panel import AskPanel

            self._panel = AskPanel(self._root, self._on_action, scale=self._scale)
            self._panel.recent = lambda: self._recent
            self._panel.may_ask = lambda: (
                getattr(self._current_pipeline(), "request_in_line", False) is not True
            )
            self._panel.voice_waits = lambda: (
                getattr(self._current_pipeline(), "ask_full", False) is True
            )
        return self._panel

    def _prepare_panel(self) -> None:
        prepare = getattr(self._ensure_panel(), "prepare", None)
        if callable(prepare):
            prepare()

    def _ensure_visuals(self) -> Any:
        if self._visuals is not None:
            return self._visuals
        if self._root is None:
            return None
        if self._visuals_factory is not None:
            self._visuals = self._visuals_factory(self._root, self._scale)
        else:
            from bridge.companion import CompanionVisuals

            scale = self._scale if self._scale is not None else 1.0
            self._visuals = CompanionVisuals(
                self._root, scale, allowed=self._allowed_windows
            )
        try:
            self._visuals.prepare()
        except Exception:
            pass
        return self._visuals

    def _allowed_windows(self) -> Any:
        panel = self._panel
        wrapper = getattr(panel, "wrapper", None)
        return (wrapper,) if wrapper else ()

    def _conversation_hwnd(self, conversation: Any) -> int:
        candidates: List[Any] = [getattr(conversation, "window", 0)]
        snapshot = getattr(conversation, "snapshot", None)
        if snapshot is not None:
            for name in (
                "foreground_hwnd",
                "window_handle",
                "hwnd",
                "_foreground_hwnd",
                "_window_handle",
            ):
                candidates.append(getattr(snapshot, name, 0))
        if self._guide is not None:
            active = getattr(self._guide, "active_hwnd", None)
            if callable(active):
                try:
                    candidates.append(active())
                except Exception:
                    pass
        for value in candidates:
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return 0

    def _is_guide_conversation(self, conversation: Any) -> bool:
        turns = getattr(conversation, "turns", ())
        try:
            return any(getattr(turn, "guide", None) is not None for turn in turns)
        except TypeError:
            return False

    def yield_focus(self, window: int = 0) -> bool:
        """Give the keyboard back to ``window`` when the panel has it. Any thread may ask.

        False when the panel has it and the window doesn't take it.
        """
        from bridge.focus import give_focus

        panel = self._panel
        handles = getattr(panel, "handles", None)
        if not callable(handles):
            return True
        given = give_focus(window or self._came_from, handles())
        if given:
            self._schedule(panel.release_focus)
        return given

    def _restore_guide_focus(self, conversation: Any) -> None:
        presenter = self._guide
        panel = self._panel
        if presenter is None or panel is None:
            return
        restore = getattr(presenter, "restore_focus", None)
        if not callable(restore):
            return
        target = self._conversation_hwnd(conversation)
        if not target:
            return
        own: Tuple[int, ...] = ()
        handles = getattr(panel, "handles", None)
        if callable(handles):
            try:
                own = tuple(
                    value
                    for value in handles()
                    if isinstance(value, int) and not isinstance(value, bool) and value
                )
            except Exception:
                own = ()
        active = False
        if own:
            active = presenter.foreground() in own
        else:
            check = getattr(panel, "owns_foreground", None)
            if callable(check):
                try:
                    active = bool(check())
                except Exception:
                    active = False
        if active:
            try:
                restored = bool(restore(target, own))
            except Exception:
                restored = False
            if restored:
                release = getattr(panel, "release_focus", None)
                if callable(release):
                    try:
                        release()
                    except Exception:
                        pass

    def _clear_visuals(self) -> None:
        visuals = self._visuals
        if visuals is None:
            return
        closed = getattr(visuals, "panel_closed", None)
        if callable(closed):
            try:
                closed()
            except Exception:
                pass

    def on_companion_event(self, name: str, data: Any = None) -> None:
        if name in ("press", "transcript", "ended"):
            payload = data if isinstance(data, dict) else {}
            keep_live = (
                name == "transcript"
                and not payload.get("live")
                and self._live is not None
                and self._live.expecting
            )
            self._settle(stop_live=not keep_live)
        if name == "stream":
            payload = data if isinstance(data, dict) else {}
            text = payload.get("text")
            if isinstance(text, str):
                # Words can come faster than they are drawn. Drawing only the
                # newest text keeps the panel quick to answer Esc and clicks.
                with self._stream_lock:
                    waiting, self._stream = self._stream, (self._epoch, text)

                def paint_stream() -> None:
                    with self._stream_lock:
                        newest, self._stream = self._stream, None
                    if newest is not None and newest[0] == self._epoch:
                        self._apply(("stream", newest[1]))

                if waiting is None:
                    self._schedule(paint_stream)
        def work() -> None:
            visuals = self._visuals if name == "level" else self._ensure_visuals()
            if visuals is None:
                return
            try:
                visuals.handle(name, data)
            except Exception:
                pass
            if name in ("press", "screen", "transcript"):
                panel = self._panel
                reassert = getattr(panel, "reassert_topmost", None)
                if callable(reassert):
                    try:
                        reassert()
                    except Exception:
                        pass

        self._schedule(work)

    def _schedule(self, work: Callable[[], None]) -> None:
        post = self._post
        if post is not None:
            try:
                post(work)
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

    def _show(self, view: Any, activate: bool = False) -> None:
        self._view = view
        if view.mode == "closed":
            visuals = self._visuals
            if visuals is not None:
                try:
                    visuals.panel_closed()
                except Exception:
                    pass
        if view.mode == "closed" and self._panel is None:
            return
        panel = self._ensure_panel()
        if panel is None:
            return
        panel.show(view, activate=activate)
        self._catch_escape(view.mode != "closed")

    def _catch_escape(self, shown: bool) -> None:
        if shown and self._escape is None and self._escape_factory is not None:
            try:
                self._escape = self._escape_factory(
                    lambda: self._schedule(lambda: self._on_action("close", None))
                )
                self._escape.start()
            except Exception:
                self._escape = None
        elif not shown and self._escape is not None:
            escape, self._escape = self._escape, None
            try:
                escape.stop()
            except Exception:
                pass

    def _apply(self, event: Any, activate: bool = False) -> None:
        from bridge.ask_panel import reduce

        self._show(reduce(self._view_state(), event), activate)

    def on_conversation(self, conversation: Any, result: Any = None) -> None:
        epoch = self._epoch

        def work() -> None:
            from bridge.ask_panel import reduce

            if self._epoch != epoch:
                return
            pipeline = self._current_pipeline()
            view = self._view_state()
            if (
                pipeline is not None
                and getattr(pipeline, "conversation", conversation) is not conversation
                and not self._answer_from_before(pipeline, view, conversation)
            ):
                return
            mode = getattr(result, "mode", None)
            if (view.mode == "closed" or view.notice is not None) and mode in (
                None,
                "answer",
            ):
                view = reduce(view, ("open", conversation))
            view = reduce(view, ("answered", conversation))
            self._show(view, False)
            turn = getattr(view, "latest_turn", None)
            effective_mode = mode if mode is not None else getattr(turn, "mode", None)
            text = ""
            muted = False
            if effective_mode == "answer":
                from bridge.ask import plain_answer

                raw = getattr(result, "text", "")
                if not isinstance(raw, str):
                    raw = getattr(turn, "answer", "") if turn is not None else ""
                if turn is not None and getattr(turn, "mode", "answer") != "answer":
                    raw = ""
                text = plain_answer(raw).strip()
                live = self._live
                if live is not None and not live.active:
                    consume = getattr(live, "consume_muted_answer", None)
                    if callable(consume):
                        try:
                            muted = bool(consume(conversation, result))
                        except Exception:
                            muted = False
                if text and not muted:
                    presenter = self._guide
                    if getattr(result, "drawn", False) is True:
                        presenter = None  # the drawing says it, line by line
                    elif presenter is None and self.speak_ask():
                        presenter = self._ensure_guide()
                    if presenter is not None:
                        speak = getattr(presenter, "speak", None)
                        if callable(speak):
                            try:
                                speak(text)
                            except Exception:
                                pass
            elif self._guide is not None:
                self.stop_voice()
            guide = getattr(result, "guide", None)
            frame = getattr(result, "guide_frame", None)
            if getattr(result, "drawn", False) is not True and (
                guide is not None or len(getattr(conversation, "turns", ())) <= 1
            ):
                self._clear_drawing()  # it belongs to an earlier question
            if guide is None and turn is not None:
                guide = getattr(turn, "guide", None)
            if effective_mode == "answer" and (guide is not None or frame is not None):
                self._clear_visuals()
                presenter = self._guide
                if presenter is None:
                    presenter = self._ensure_guide()
                present = getattr(presenter, "present", None)
                if callable(present):
                    try:
                        present(result, conversation, text)
                    except Exception:
                        pass
            elif self._guide is not None:
                clear = getattr(self._guide, "clear_cue", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:
                        pass
            live = self._live
            if live is not None and live.active:
                live.on_answer(conversation, result)

        self._schedule(work)

    @staticmethod
    def _answer_from_before(pipeline: Any, view: Any, conversation: Any) -> bool:
        """An answer that the previous pipeline finished after a new one took over."""
        adopt = getattr(pipeline, "adopt_conversation", None)
        if not view.busy or view.conversation is None or not callable(adopt):
            return False
        try:
            return bool(adopt(conversation, view.conversation))
        except Exception:
            return False

    def __call__(self, conversation: Any, result: Any = None) -> None:
        self.on_conversation(conversation, result)

    def on_ask_failed(self, conversation: Any, question: str, reason: str) -> None:
        """Open the panel on a spoken question that Hermes couldn't answer, with Retry."""
        self.failure_shown = True
        epoch = self._epoch

        def work() -> None:
            view = self._view_state()
            if self._epoch != epoch or (view.mode != "closed" and view.notice is None):
                return  # an open panel shows the failure itself
            from bridge.ask_panel import reduce

            self._last_question = question.strip()
            for event in (("open", conversation), ("thinking", question), ("failed", reason)):
                view = reduce(view, event)
            self._show(view, False)

        self._schedule(work)

    def on_ask_about(self, conversation: Any) -> None:
        """What the question that comes next is about."""
        self._about = conversation

    def on_ask_state(self, state: str, question: Optional[str] = None, step: str = "") -> None:
        if state in ("working", "waiting", "starting", "drawing"):
            # Status-only updates from the Hermes gateway. They must never
            # call interrupt(): that would cancel the turn they describe.
            turn_epoch = self._epoch

            def note() -> None:
                view = self._view_state()
                if self._epoch == turn_epoch and view.busy and (view.activity != state or step):
                    self._apply(("activity", (state, step) if step else state), False)

            self._schedule(note)
            return
        if state == "in_line":
            refresh = getattr(self._panel, "refresh_footer", None)
            if callable(refresh):
                self._schedule(refresh)
            return
        if state == "thinking":
            live = self._live
            keep_live = bool(
                live is not None and live.on_thinking(question)
            )
            self._settle(stop_live=not keep_live)
        elif state in ("listening", "failed", "task", "guide_end"):
            self._settle()
            self._forget_muted()
        if state == "failed" and self._view_state().mode != "closed":
            self.failure_shown = True
        if state in ("task", "guide_end"):
            self._schedule(self._close_handed_off)
            return
        if state == "listening":
            event: Any = ("voice_started", None)
        elif state == "thinking":
            event = ("thinking", question)
        elif state == "failed":
            event = ("failed", question)
        else:
            return
        epoch = self._epoch
        about, self._about = self._about, None

        def work() -> None:
            from bridge.ask_panel import reduce

            if self._epoch != epoch:
                return
            if state in ("thinking", "failed"):
                self._drop_half_drawing()
            if state == "thinking" and isinstance(question, str) and question.strip():
                self._last_question = question.strip()
                self._remember(question)
            view = reduce(self._view_state(), event)
            if about is not None:
                view = reduce(view, ("about", about))
            self._show(view, False)

        self._schedule(work)

    def _open_later(self, again: Callable[[int], None], tries: int) -> None:
        """The last request is still ending: open as soon as it has.

        Runs on the Tk thread. A newer press or a closed panel takes over.
        """
        pipeline = self._current_pipeline()
        if not getattr(pipeline, "ask_busy", False):
            return
        after = getattr(self._root, "after", None)
        if tries <= 0 or not callable(after):
            self._apply(("notice", BUSY_TEXT), False)
            return
        self._opening += 1
        token = self._opening
        epoch = self._epoch

        def work() -> None:
            if self._opening == token and self._epoch == epoch:
                again(tries - 1)

        after(OPEN_RETRY_MS, work)

    def _remember(self, question: str) -> None:
        """Keep a request for the Up key. Nothing is written to disk."""
        from bridge.ask_panel import CHECK_STEP_TEXT, NEXT_STEP_TEXT, PRESSED_TEXT

        question = question.strip()
        if question and question not in (NEXT_STEP_TEXT, CHECK_STEP_TEXT, PRESSED_TEXT):
            if question in self._recent:
                self._recent.remove(question)
            self._recent.appendleft(question)

    def _keep_draft(self) -> None:
        draft = getattr(self._panel, "draft", "")
        if isinstance(draft, str):
            self._remember(draft)

    def attach_voice(self, sink: Any, control: Any) -> None:
        """The recorder for this PC's microphone, or None while there is none."""
        self._voice_parts = (sink, control)
        if self.voice is not None:
            self.voice.attach(sink, control)

    def set_voice(self, voice: Any) -> None:
        self.voice = voice
        voice.attach(*self._voice_parts)

    def look(self) -> Look:
        """What is in front of the user at this moment, before Passport takes the keyboard.

        Sends no keys, so the shortcut may still be held. Runs on any thread.
        """
        from bridge import press

        handles = getattr(self._panel, "handles", None)
        return press.look(
            self._load_selection or cli._load_selection_adapter,
            handles() if callable(handles) else (),
        )

    def _clipboard_lock(self) -> Any:
        return getattr(self._current_pipeline(), "_keystroke_lock", None)

    def trigger(self) -> None:
        """Ctrl+Alt+/: ask about the selection, or about a part of the screen."""
        self._opening += 1
        look = self.look()
        if look.own:
            self._schedule(self._add_area)
            return
        self.interrupt()
        look.finish(clipboard=self._clipboard_lock())
        if not look.text:
            self._schedule(self._start_snip)
            return
        self._schedule(lambda: self._open_look(look))

    def open_typed(self, look: Look) -> None:
        """Ctrl+Alt+Space: open the box for what the user works in, or go to the open one.

        Not on the Tk thread: it can wait.
        """
        self._opening += 1
        self._wake_hermes()
        if not look.own:
            look.finish(quick=True, clipboard=self._clipboard_lock())
        self._schedule(lambda: self._open_look(look))

    def _open_look(self, look: Look, tries: int = OPEN_TRIES) -> None:
        view = self._view_state()
        pipeline = self._current_pipeline()
        open_talk = view.conversation if view.mode != "closed" and view.notice is None else None
        if open_talk is not None and pipeline is not None and (
            look.own or open_talk.is_follow_up(look.snapshot)
        ):
            self._go_on(pipeline, open_talk, look)
            return
        if look.own:
            look = look.elsewhere()
        self.interrupt()
        pipeline = pipeline or self._ensure_local_pipeline()
        if pipeline is None:
            self._apply(("notice", STARTING_TEXT), False)
            return
        try:
            if look.text:
                started = bool(pipeline.start_conversation(look.snapshot, look.window))
            else:
                started = bool(pipeline.start_companion_conversation(
                    window=look.window,
                    allow_without_asker=bool(self._desktop_enabled()),
                    too_long=look.too_long,
                ))
        except Exception:
            started = False
        if not started:
            if look.text and not getattr(pipeline, "ask_busy", False):
                self._apply(("notice", BAD_SELECTION_TEXT), False)
            else:
                self._open_later(lambda left: self._open_look(look, left), tries)
            return
        self._open_conversation(pipeline, look)

    def _go_on(self, pipeline: Any, talk: Any, look: Look) -> None:
        """The box is open already: take the keyboard to it and keep what is typed."""
        if not look.own:
            self._came_from = look.window
            follow = getattr(pipeline, "look_at", None)
            if callable(follow) and look.window != talk.window and follow(look.window):
                self._talk_changed(pipeline, look.app)
        activate = getattr(self._panel, "activate", None)
        if callable(activate):
            activate()

    def _talk_changed(self, pipeline: Any, app: str = "") -> None:
        """Show that the open talk is about something else now. What is typed stays."""
        from bridge.ask_panel import reduce

        talk = getattr(pipeline, "conversation", None)
        if talk is None or talk is self._view_state().conversation:
            return
        self._look_app = app
        view = reduce(self._view_state(), ("changed", talk))
        self._show(reduce(view, ("context", self._context_words(talk))), False)
        self._read_cells(talk)

    def _context_words(self, talk: Any, cells: Any = None) -> str:
        from bridge.press import context_words

        return context_words(self._look_app, talk, cells)

    def _read_cells(self, talk: Any) -> None:
        """Read what is selected in Excel now, so the question doesn't have to wait for it."""
        from bridge import cells

        window = getattr(talk, "window", 0)
        if self._reading is not None and self._reading_from[0] == window and (
            time.monotonic() - self._reading_from[1] < CELLS_REREAD_SECONDS
        ):
            return
        self._reading = cells.start_reading(window) if window and not talk.text else None
        self._reading_from = (window, time.monotonic())
        reading = self._reading
        if reading is None:
            return

        def show() -> None:
            view = self._view_state()
            if self._reading is reading and view.conversation is not None and view.conversation.window == window:
                self._apply(("context", self._context_words(view.conversation, reading.result())), False)

        reading.add_done_callback(lambda _done: self._schedule(show))

    def _fresh_cells(self, talk: Any) -> Any:
        window, since = self._reading_from
        if self._reading is None or window != getattr(talk, "window", 0):
            return None
        return self._reading if time.monotonic() - since < CELLS_FRESH_SECONDS else None

    def _drop_context(self) -> None:
        pipeline = self._current_pipeline()
        drop = getattr(pipeline, "drop_context", None)
        if callable(drop) and drop():
            self._talk_changed(pipeline)

    def _add_area(self) -> None:
        """Take a picture of a part of the screen into the open talk."""
        pipeline = self._current_pipeline()
        view = self._view_state()
        if pipeline is None or view.conversation is None or view.busy:
            return
        epoch = self._epoch

        def done(image: Any) -> None:
            self._snip = None
            if self._epoch != epoch or self._view_state().mode == "closed":
                return
            if image is not None and pipeline.add_image(image):
                self._talk_changed(pipeline, self._look_app)
            activate = getattr(self._panel, "activate", None)
            if callable(activate):
                activate()

        self._start_snip(lambda image: self._schedule(lambda: done(image)))

    def _open_conversation(self, pipeline: Any, look: Any = None) -> None:
        from bridge.ask_panel import reduce

        conversation = getattr(pipeline, "conversation", None)
        if conversation is None:
            return
        self._keep_draft()
        self._epoch += 1
        self._clear_drawing()
        self._look_app = look.app if look is not None else ""
        if look is not None:
            self._came_from = look.window
        view = reduce(self._view_state(), ("open", conversation))
        if look is not None or conversation.image is not None:
            view = reduce(view, ("context", self._context_words(conversation)))
        self._show(view, True)
        self._wake_hermes()
        self._read_cells(conversation)

    def _ensure_local_pipeline(self) -> Any:
        factory = self._local_pipeline_factory
        if factory is not None:
            try:
                pipeline = factory()
            except Exception:
                pipeline = None
            if pipeline is not None:
                self.attach_pipeline(pipeline)
            return pipeline
        return self._build_default_local_pipeline()

    def _build_default_local_pipeline(self) -> Any:
        try:
            from bridge import direct
        except Exception:
            return None
        try:
            pipeline = direct.DirectPipeline(
                _NullDecoder(),
                _NullTranscriber(),
                _NullPaster(),
                _NullFocus(),
                on_conversation=self,
                companion=True,
            )
        except Exception:
            return None
        self.attach_pipeline(pipeline)
        return pipeline

    def _start_snip(self, done: Optional[Callable[[Any], None]] = None) -> None:
        if self._snip is not None:
            return
        try:
            factory = self._snip_factory
            if factory is not None:
                overlay = factory(self._root, self._scale)
            else:
                from bridge.snip import SnipOverlay

                overlay = SnipOverlay(self._root, self._scale)
            if overlay is None:
                return
            self._snip = overlay
            overlay.capture(done or self._on_snip_done)
        except Exception:
            self._snip = None

    def _on_snip_done(self, image: Any) -> None:
        self._snip = None
        if image is None:
            return
        self._schedule(lambda: self._open_image(image))

    def _open_image(self, image: Any, tries: int = OPEN_TRIES) -> None:
        self.interrupt()
        pipeline = self._current_pipeline() or self._ensure_local_pipeline()
        if pipeline is None:
            self._apply(("notice", STARTING_TEXT), False)
            return
        starter = getattr(pipeline, "start_image_conversation", None)
        if not callable(starter):
            return
        try:
            started = bool(starter(image))
        except Exception:
            started = False
        if not started:
            self._open_later(lambda left: self._open_image(image, left), tries)
            return
        self._open_conversation(pipeline)

    def _submit(self, question: str, tries: int = 20) -> None:
        pipeline = self._current_pipeline() or self._ensure_local_pipeline()
        if pipeline is None:
            self.interrupt()
            self._schedule(lambda: self._apply(("failed", None), False))
            return
        after = getattr(self._root, "after", None)
        if tries and callable(after) and getattr(pipeline, "ask_busy", False) is True:
            # The last request is still winding down. That takes a moment.
            epoch = self._epoch
            after(
                50,
                lambda: self._submit(question, tries - 1) if epoch == self._epoch else None,
            )
            return
        desktop_target = None
        if self._desktop_enabled() and callable(
            getattr(pipeline, "resolve_desktop_target", None)
        ):
            try:
                conversation = getattr(pipeline, "conversation", None)
                snapshot = getattr(conversation, "snapshot", None)
                desktop_target = pipeline.resolve_desktop_target(snapshot)
            except Exception:
                desktop_target = None
        extra: Dict[str, Any] = {}
        if desktop_target is not None:
            extra["desktop_target"] = desktop_target
        reading = self._fresh_cells(getattr(pipeline, "conversation", None))
        if reading is not None:
            extra["reading"] = reading
        try:
            accepted = bool(pipeline.submit_typed(question, **extra))
        except Exception:
            accepted = False
        if not accepted:
            self.interrupt()
            self._schedule(lambda: self._apply(("failed", None), False))

    def _scope_persistent(self, scope_id: str) -> bool:
        persistent = True
        registry = self._scope_registry
        if registry is not None:
            try:
                scope = registry.get(scope_id)
                if scope is not None:
                    persistent = bool(scope.persistent)
            except Exception:
                pass
        return persistent

    def _desktop_enabled(self) -> bool:
        try:
            return bool(hermes_desktop_installed())
        except Exception:
            return False

    def resolve_desktop_target(self, snapshot: Any) -> Optional[str]:
        if not self._desktop_enabled():
            return None
        # Hermes wins even before the connection is up: it reconnects, and if
        # needed starts its gateway, while the user is still speaking. Passport
        # shows "Hermes is offline" when Hermes cannot answer.
        if self._wake_hermes() is None:
            return None
        try:
            from bridge.hermes_target import resolve_target

            return resolve_target()
        except Exception:
            return None

    def _wake_hermes(self) -> Any:
        """Have Hermes ready for the request that the user is about to make. Never waits."""
        gateway = self.desktop_gateway()
        talk = getattr(self._current_pipeline(), "conversation", None)
        follow_up = bool(getattr(talk, "turns", ()))  # it goes to the chat that is open
        ready = getattr(gateway, "warm" if follow_up else "prepare", None)
        if callable(ready):
            try:
                ready()
            except Exception:
                pass
        return gateway

    def desktop_gateway(self) -> Any:
        if not self._desktop_enabled():
            return None
        gateway = self._desktop_gateway
        if gateway is None:
            try:
                from bridge.hermes_gateway import DesktopGateway

                gateway = DesktopGateway()
            except Exception:
                return None
            try:
                warm = getattr(gateway, "warm", None)
                if callable(warm):
                    warm()
            except Exception:
                pass
            self._desktop_gateway = gateway
        return gateway

    def _close_desktop_gateway(self) -> None:
        gateway, self._desktop_gateway = self._desktop_gateway, None
        if gateway is None:
            return
        try:
            cancel = getattr(gateway, "cancel", None)
            if callable(cancel):
                cancel()
        except Exception:
            pass
        try:
            close = getattr(gateway, "close", None)
            if callable(close):
                close()
        except Exception:
            pass

    def _copy_text(self, text: str) -> bool:
        try:
            if self._clipboard_factory is not None:
                clipboard = self._clipboard_factory()
            else:
                from bridge.direct import WindowsClipboard

                clipboard = WindowsClipboard()
            clipboard.set_text(text)
        except Exception:
            return False
        return True

    def _use_answer(self) -> None:
        """Ctrl+Enter: put the answer where the user was working, and get out of the way."""
        from bridge.ask import plain_answer

        view = self._view_state()
        use = view.can_use
        if use == "replace":
            self._on_action("replace", True)
            return
        if not use:
            return
        answer = plain_answer(view.latest_turn.answer)
        if use == "copy":
            self._on_action("copy", answer)
            return
        pipeline = self._current_pipeline()
        if self._replacing or pipeline is None:
            return
        self._replacing = True
        self.interrupt()
        epoch = self._epoch

        def work() -> None:
            try:
                done = bool(pipeline.insert_answer())
                copied = done or self._copy_text(answer)

                def finish() -> None:
                    if self._epoch != epoch:
                        return
                    if done:
                        self._close_conversation()
                    else:
                        self._apply(("insert_failed", copied), False)

                self._schedule(finish)
            finally:
                self._replacing = False

        _in_thread(work, "ask-insert")

    def _replace(self, close: bool = False) -> None:
        pipeline = self._current_pipeline()
        if pipeline is None:
            return
        if self._replacing or not self._view_state().replacing:
            return
        from bridge.ask import plain_answer

        self._replacing = True
        epoch = self._epoch
        turn = self._view_state().latest_turn
        answer = turn.answer if turn is not None else None

        def work() -> None:
            try:
                try:
                    applied = bool(pipeline.apply_answer())
                except Exception:
                    applied = False
                if self._epoch != epoch:
                    return
                if applied:
                    if close:
                        self._schedule(lambda: self._close_conversation() if self._epoch == epoch else None)
                    return
                copied = isinstance(answer, str) and bool(answer) and self._copy_text(plain_answer(answer))

                def failed() -> None:
                    if self._epoch != epoch:
                        return
                    self._apply(("replace_failed", copied), False)

                self._schedule(failed)
            finally:
                self._replacing = False

        threading.Thread(
            target=work, name="passport-ask-replace", daemon=True
        ).start()

    def _forget_muted(self) -> None:
        live = self._live
        if live is not None:
            live.forget_muted()

    def _ask_again(self, question: str) -> None:
        conversation = getattr(self._view_state(), "conversation", None)
        if self._is_guide_conversation(conversation):
            self._restore_guide_focus(conversation)
        self.interrupt()
        self._forget_muted()
        self._last_question = question
        self._remember(question)
        self._apply(("typed_submit", question), False)
        self._submit(question)

    def _close_handed_off(self) -> None:
        """The task card took over. A request in line still needs the panel."""
        if getattr(self._current_pipeline(), "request_in_line", False) is not True:
            self._close_conversation()

    def _close_conversation(self) -> None:
        self.interrupt()
        self._forget_muted()
        self._epoch += 1
        pipeline = self._current_pipeline()
        if pipeline is not None:
            try:
                pipeline.end_conversation()
            except Exception:
                pass
        self._last_question = None
        self._reading = None
        self._keep_draft()
        self._give_back_keyboard()
        self._clear_drawing()
        self._apply(("close", None), False)

    def _give_back_keyboard(self) -> None:
        """Closing the box puts the user back where they were, ready to type."""
        owns = getattr(self._panel, "owns_foreground", None)
        if self._came_from and callable(owns) and owns():
            from bridge.focus import bring_forward

            bring_forward(self._came_from)
        self._came_from = 0

    def _on_action(self, action: str, payload: Any) -> None:
        if action == "hands_free":
            self._start_hands_free()
            return
        if action == "hands_free_stop":
            live = self._live
            if live is not None and live.active:
                self._stop_hands_free("stop")
            else:
                self._stop_presenter_voice()
            return
        if action == "typed_submit":
            if not isinstance(payload, str) or not payload.strip():
                return
            self._ask_again(payload.strip())
        elif action == "retry":
            from bridge.ask_panel import may_retry

            if self._view_state().error is not None and not may_retry(self._view_state().error):
                return
            question = self._last_question
            if question:
                self._ask_again(question)
        elif action == "copy":
            if not isinstance(payload, str) or not payload:
                return
            if not self._copy_text(payload):
                return
            self._apply(("copy_done", True), False)
        elif action == "copy_part":
            if isinstance(payload, str) and payload:
                self._copy_text(payload)
        elif action == "copy_reset":
            self._apply(("copy_done", False), False)
        elif action == "replace":
            view = self._view_state()
            if view.busy or view.replacing or not view.can_replace:
                return
            self.interrupt()
            self._apply(("replace_started", None), False)
            if not self._view_state().replacing:
                return
            self._replace(close=payload is True)
        elif action == "use":
            self._use_answer()
        elif action == "drop_context":
            self._drop_context()
        elif action == "add_area":
            self._add_area()
        elif action == "box_focus":
            talk = self._view_state().conversation
            if self._reading is not None and talk is not None:
                self._read_cells(talk)  # another selection may have been made meanwhile
        elif action == "expand":
            self._apply("expand", False)
        elif action == "compact":
            self._apply("compact", False)
        elif action == "close":
            self._close_conversation()

    def close(self) -> None:
        self.close_windows()
        self.stop_task()
        self._close_desktop_gateway()
        router = self._task_router
        self._task_router = None
        if router is not None:
            try:
                router.stop_all()
            except Exception:
                pass

    def close_windows(self) -> None:
        """Close everything that touches Tk. Call it on the Tk thread.

        Once the main loop has ended, each Tk call from another thread waits
        about a second and then fails.
        """

        self.stop_voice()
        self._catch_escape(False)
        drawing, self._drawing = self._drawing, None
        if drawing is not None:
            try:
                drawing.close()
            except Exception:
                pass
        presenter = self._guide
        self._guide = None
        panel = self._panel
        visuals = self._visuals
        self._view = None
        self._panel = None
        self._visuals = None
        if presenter is not None:
            close_presenter = getattr(presenter, "close", None)
            if callable(close_presenter):
                try:
                    close_presenter()
                except Exception:
                    pass
        if panel is not None:
            try:
                panel.close()
            except Exception:
                pass
        if visuals is not None:
            try:
                visuals.close()
            except Exception:
                pass


def _quietly(work: Callable[[], Any]) -> None:
    try:
        work()
    except Exception as exc:
        print(f"tray_error {type(exc).__name__}", flush=True)


def _in_thread(work: Callable[[], Any], name: str) -> None:
    def run() -> None:
        try:
            work()
        except Exception as exc:
            print(f"{name}_error {type(exc).__name__}", flush=True)

    threading.Thread(target=run, name=f"passport-{name}", daemon=True).start()


def _close_with_deadline(
    steps: List[Tuple[str, Callable[[], Any]]], deadline: float
) -> Optional[str]:
    """Run shutdown steps one after another on a single daemon thread.

    The caller joins that thread until ``deadline``. If a step is still
    running when the deadline passes, the thread is left to finish on its own
    and the name of the step in progress is returned, so the caller can log
    ``shutdown_slow <name>`` and still return. Errors inside a step are
    swallowed: shutdown must not raise. Returns None when every step finished.
    """

    current: List[str] = [steps[0][0] if steps else ""]

    def run_all() -> None:
        for name, work in steps:
            current[0] = name
            try:
                work()
            except Exception:
                pass
        current[0] = ""

    thread = threading.Thread(target=run_all, name="passport-close", daemon=True)
    thread.start()
    thread.join(max(0.0, deadline - time.monotonic()))
    if thread.is_alive():
        return current[0] or None
    return None


# Console control events that mean Windows is ending this session.
_CTRL_CLOSE_EVENT = 2
_CTRL_LOGOFF_EVENT = 5
_CTRL_SHUTDOWN_EVENT = 6
_SESSION_END_EVENTS = frozenset(
    (_CTRL_CLOSE_EVENT, _CTRL_LOGOFF_EVENT, _CTRL_SHUTDOWN_EVENT)
)


def _session_event_handles(event: int) -> bool:
    """True when a console control event means Windows is ending the session."""

    return event in _SESSION_END_EVENTS


_session_end_lock = threading.Lock()
_session_end_done = False


def handle_session_end(run: Any, log: Callable[[str], None] = lambda line: print(line, flush=True)) -> None:
    """Mark the run clean on sign-out or shutdown, doing only minimal work.

    Windows gives a console control handler or a window message a couple of
    seconds before it ends the process, so this prints ``tray_exit session_end``
    and marks run.json clean without the slow closes. Idempotent, so the Tk
    window message and the console fallback cannot both log. Safe in tests.
    """

    global _session_end_done
    with _session_end_lock:
        if _session_end_done:
            return
        _session_end_done = True
    log("tray_exit session_end")
    try:
        run.finish()
    except Exception as exc:
        log(f"lifecycle_error {type(exc).__name__}")


def install_session_end_handler(run: Any) -> Any:
    """Register a Windows console control handler for logoff and shutdown.

    Returns the handler reference to keep it alive, or None where the API is
    missing (non-Windows, or a windowless process with no console). A windowless
    tray gets no console events, so this is best effort and never raises.
    """

    if os.name != "nt":
        return None
    try:
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        kernel32.SetConsoleCtrlHandler.argtypes = (handler_type, wintypes.BOOL)

        def on_event(event: int) -> bool:
            if _session_event_handles(event):
                handle_session_end(run)
                return True
            return False

        handler = handler_type(on_event)
        if not kernel32.SetConsoleCtrlHandler(handler, True):
            return None
        return handler
    except Exception:
        return None


def run_tray(
    args: Any,
    *,
    reload_args: Optional[Callable[[], Any]] = None,
    bridge_cli: Any = cli,
    launcher: Optional[TrayLauncher] = None,
    pystray_module: Any = None,
    pil_module: Any = None,
    ui: Any = None,
    sign_in: Any = None,
    instance: Any = None,
    first_run: bool = False,
    save_mode: Callable[[str], None] = save_mode,
    save_polish: Callable[[bool], None] = save_polish,
    save_ask: Callable[[bool], None] = save_ask,
    load_ask: Callable[[], bool] = load_ask,
    save_ask_speak: Callable[[bool], None] = save_ask_speak,
    load_ask_speak: Callable[[], bool] = load_ask_speak,
    save_computer_use: Callable[[bool], None] = save_computer_use,
    load_computer_use: Callable[[], Optional[bool]] = load_computer_use,
    save_default_skill: Callable[[str, str], None] = save_default_skill,
    load_default_skills: Callable[[], Dict[str, str]] = load_default_skills,
    skills_root: Optional[Path] = None,
    pick_skill_archive: Optional[Callable[[], Optional[str]]] = None,
    hotkey: Any = None,
    ask_controller: Any = None,
    panel_factory: Any = None,
    load_selection: Any = None,
    clipboard_factory: Any = None,
    last_window: Any = None,
    keyboard: Any = None,
    save_dictation_key: Callable[[str], None] = save_dictation_key,
    load_dictation_key: Callable[[], str] = load_dictation_key,
    save_passport_known: Callable[[], None] = save_passport_known,
    load_passport_known: Callable[[], bool] = load_passport_known,
    scope_registry: Any = None,
    on_session_end: Optional[Callable[[], None]] = None,
    early: Any = None,
) -> int:
    """Tk owns the main thread; the tray icon runs on its own thread."""

    if pystray_module is None:
        import pystray as pystray_module  # type: ignore
    if ui is None:
        from bridge.ui import Ui

        ui = Ui(icon=create_icon_image(pil_module))
    from bridge.ui import HomeActions, HomeView

    if launcher is None:
        launcher = TrayLauncher(bridge_cli)
    ui_root = getattr(ui, "root", None)
    if ui_root is not None and on_session_end is not None:
        # Tk on Windows turns WM_QUERYENDSESSION into the WM_SAVE_YOURSELF
        # protocol on a top-level window, withdrawn included. A windowless tray
        # gets no console events, so this is the real sign-out/shutdown hook.
        def on_save_yourself(*_args: Any) -> None:
            try:
                on_session_end()
            except Exception:
                pass

        try:
            ui_root.protocol("WM_SAVE_YOURSELF", on_save_yourself)
        except Exception:
            pass
    saved_consent: Optional[bool] = None
    try:
        loaded = load_computer_use()
        if isinstance(loaded, bool):
            saved_consent = loaded
    except Exception:
        saved_consent = None
    consent = {"value": saved_consent}
    ask_holder: dict = {}
    speak_state = {"value": False}
    try:
        speak_state["value"] = bool(load_ask_speak())
    except Exception:
        speak_state["value"] = False

    default_skills_state: Dict[str, str] = {}
    try:
        default_skills_state.update(load_default_skills())
    except Exception:
        default_skills_state = {}

    def save_live_consent(value: bool) -> None:
        save_computer_use(value)
        consent["value"] = value

    def build_task_controller(scope_id: str = "personal") -> Any:
        from bridge.task_controller import TaskController

        return TaskController(
            ui_root,
            getattr(ui, "scale", None),
            post=ask_holder["controller"]._schedule,
            load_consent=lambda: consent["value"],
            save_consent=save_live_consent,
            on_event=getattr(ask_holder["controller"], "task_event", _task_event),
            find_runtime=_task_runtime,
            origin=getattr(ask_holder["controller"], "wave_origin", None),
            workbench_factory=build_task_workbench,
            scope_id=scope_id,
        )

    hands = None
    mcp_server = None
    try:
        if hermes_desktop_installed():
            from bridge.passport_mcp import (
                Hands,
                PassportMcpServer,
                register_with_hermes,
            )

            hands = Hands()
            mcp_server = PassportMcpServer(hands)

            def start_mcp() -> None:
                # The bind can retry for up to 10 s while a just-exited copy
                # still holds the port, so never block the tray or dictation on it.
                try:
                    mcp_server.start()
                except OSError:
                    print("mcp_error port", flush=True)
                    return
                except Exception as exc:
                    print(f"mcp_error {type(exc).__name__}", flush=True)
                    return
                port = mcp_server.port
                if not register_with_hermes(port):
                    return
                # A Hermes that already runs has not seen a changed tool, and
                # gives up on Passport when it started first. It connects again
                # only when asked.
                controller = ask_holder.get("controller")
                opener = getattr(controller, "desktop_gateway", None)
                gateway = opener() if callable(opener) else None
                if gateway is not None and not gateway.reload_tools():
                    gateway.reload_tools_on_next_turn()
    except Exception:
        hands = None
        mcp_server = None

    if ask_controller is None:
        ask_controller = AskPanelController(
            ui_root,
            getattr(ui, "scale", None),
            panel_factory=panel_factory,
            load_selection=load_selection,
            clipboard_factory=clipboard_factory,
            post=getattr(ui, "post", None),
            web_enabled=lambda: True,
            voice_enabled=lambda: bool(speak_state["value"]),
            task_controller_factory=build_task_controller,
            escape_factory=lambda trigger: AskHotkey(
                trigger, ESCAPE_HOTKEY_ID, HOTKEY_MOD_NOREPEAT, ESCAPE_VK
            ),
            scope_registry=scope_registry,
            hands=hands,
        )
    ask_holder["controller"] = ask_controller
    if mcp_server is not None:
        threading.Thread(
            target=start_mcp,
            name="passport-mcp-start",
            daemon=True,
        ).start()
    try:
        if hermes_desktop_installed():
            from bridge.hermes_target import ensure_plugin_installed

            ensure_plugin_installed()
    except Exception:
        pass
    # Discovering the Hermes gateway takes seconds; start it now so the
    # first ▼ press does not pay for it.
    try:
        if hermes_desktop_installed():
            warm_desktop = getattr(ask_controller, "desktop_gateway", None)
            if callable(warm_desktop):
                warm_desktop()
    except Exception:
        pass
    set_speak_ask = getattr(ask_controller, "set_speak_ask", None)
    if callable(set_speak_ask):
        try:
            set_speak_ask(speak_state["value"])
        except Exception:
            pass
    launcher.set_ask_controller(ask_controller)
    ask_enabled = True
    try:
        ask_enabled = bool(load_ask())
    except Exception:
        ask_enabled = True
    launcher.set_ask(ask_enabled)
    if hotkey is None and ui_root is not None:
        hotkey = AskHotkey(ask_controller.trigger)
    if hotkey is not None and ask_enabled:
        try:
            hotkey.start()
        except Exception:
            pass
    try:
        launcher.passport_known = bool(load_passport_known())
    except Exception:
        pass
    launcher.set_on_passport_known(lambda: _quietly(save_passport_known))
    dictation = {"key": controls.DEFAULT_DICTATION_KEY}
    try:
        dictation["key"] = load_dictation_key()
    except Exception:
        pass
    pc_mic_state = {"found": True}
    starting = {"now": not first_run}  # until the first session begins
    voice: Any = None
    if keyboard is None and ui_root is not None:
        from bridge import keyboard as keyboard_module
        from bridge import pc_mic, pc_voice

        def mic_found(found: bool) -> None:
            if pc_mic_state["found"] != found:
                pc_mic_state["found"] = found
                refresh()

        parts: Dict[str, Any] = dict(
            look=ask_controller.look,
            open_box=ask_controller.open_typed,
            notify=lambda message: notify(message),
            starting=lambda: notify(STARTING_TEXT if launcher.mode == "direct" else CABLE_TEXT),
            mic_found=mic_found,
            coming=lambda: launcher.mode == "direct" and (starting["now"] or launcher.state != "stopped"),
        )
        if early is not None:
            voice, keyboard = early.connect(**parts), early.keyboard
        else:
            voice = pc_voice.PcVoice(**parts)
            keyboard = keyboard_module.Keyboard(voice, dictation=dictation["key"], ask=ask_enabled)
        ask_controller.set_voice(voice)

    def sync_controls() -> None:
        """Say which keys work, so that every hint names keys that do."""
        listening = keyboard is not None and keyboard.listening
        direct = launcher.mode == "direct"
        controls.update(
            voice=listening and direct and pc_mic_state["found"],
            typing=keyboard is not None and launcher.ask and not keyboard.ask_failed,
            dictation=dictation["key"],
        )

    def set_up_keyboard() -> None:
        """Listen for the keys that the settings ask for."""
        if keyboard is not None:
            key = dictation["key"] if launcher.mode == "direct" else controls.NO_DICTATION_KEY
            keyboard.configure(
                dictation=None if key == controls.NO_DICTATION_KEY else key, ask=launcher.ask)
        refresh()

    if sign_in is None:
        sign_in = SignIn()
    progress_source = lambda: getattr(launcher, "dictation_progress", None)
    progress_wire = getattr(ui, "set_dictation_progress_source", None)
    if callable(progress_wire):
        try:
            progress_wire(progress_source)
        except Exception:
            pass
    icon_ref: dict = {}
    setup_open = threading.Event()
    pending_notice: Optional[str] = None

    def current_args() -> Any:
        return reload_args() if reload_args is not None else args

    def home_view() -> HomeView:
        progress = progress_source()
        snapshot = None
        if progress is not None:
            try:
                snapshot = progress.snapshot()
            except Exception:
                snapshot = None
        if snapshot is None:
            breakdown = None
        else:
            from bridge.overlay import breakdown_view

            breakdown = breakdown_view(snapshot)
        recovering = launcher.recovering
        return HomeView(
            state="transcribing" if recovering else launcher.state,
            title=RECOVERING_TEXT if recovering else launcher.status,
            detail=DETAILS["transcribing"] if recovering else launcher.detail,
            can_retry=launcher.needs_retry,
            can_recover=launcher.can_retry_last and not recovering,
            start_at_signin=sign_in.enabled() if sign_in.available() else None,
            breakdown=breakdown,
            keys=controls.help_rows(),
            can_choose_key=can_choose_key(),
        )

    tray_changed = threading.Event()

    def draw_tray(icon: Any) -> None:
        """Keep the tray icon up to date.

        It has a thread of its own, because a new icon goes through a file and through
        Explorer. That can take long, and the recording pill must not wait for it.
        """
        shown = None
        while True:
            tray_changed.wait()
            tray_changed.clear()
            if icon_ref.get("icon") is not icon:
                return
            try:
                icon.title = launcher.status
                colour = launcher.icon_colour
                if colour != shown:
                    icon.icon = create_icon_image(pil_module, colour)
                    shown = colour
                icon.update_menu()
            except Exception:
                pass

    def refresh() -> None:
        sync_controls()
        ui.post(lambda: ui.status_changed(home_view()))
        tray_changed.set()

    def notify(message: str, title: str = "Passport") -> None:
        icon = icon_ref.get("icon")
        if icon is not None:
            try:
                icon.notify(message, title)
            except Exception:
                pass

    launcher.set_on_change(refresh)
    launcher.set_on_notify(notify)

    def set_start_at_signin(enabled: bool) -> None:
        _in_thread(lambda: (sign_in.set(enabled), refresh()), "signin")

    def on_paired() -> None:
        # Connect at once, so the last setup step can show a real dictation.
        _in_thread(lambda: launcher.start(current_args()), "restart")
        if sign_in.available() and not sign_in.enabled():
            _in_thread(lambda: (sign_in.set(True), refresh()), "signin")

    first_setup = {"open": first_run}

    def on_setup_closed(paired: bool) -> None:
        setup_open.clear()
        first, first_setup["open"] = first_setup["open"], False
        if not paired:
            _in_thread(lambda: launcher.start(current_args()), "restart")
            # Everything but dictation works without the Passport, so a named
            # first setup installs the app as pairing would.
            if first and not needs_setup() and sign_in.available() and not sign_in.enabled():
                _in_thread(lambda: (sign_in.set(True), refresh()), "signin")
        refresh()

    def open_setup() -> None:
        if not setup_open.is_set():
            setup_open.set()
            # The bridge would hold the Passport while it pairs with this computer.
            _in_thread(launcher.stop, "stop")
        ui.post(lambda: ui.show_setup(
            on_paired, on_setup_closed, choose_key=choose_key))

    actions = HomeActions(
        set_up=open_setup,
        retry=lambda: _in_thread(launcher.retry, "retry"),
        recover=launcher.retry_last_dictation,
        set_start_at_signin=set_start_at_signin,
        choose_key=lambda: choose_key(),
    )

    def open_home() -> None:
        ui.post(lambda: ui.show_home(home_view(), actions))

    def switch_mode(mode: str) -> None:
        try:
            save_mode(mode)
        except OSError as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
        _in_thread(lambda: (launcher.switch_mode(mode), set_up_keyboard()), "mode")

    def choose_dictation_key(key: str) -> None:
        dictation["key"] = key
        try:
            save_dictation_key(key)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            notify("Could not save the dictation key. It is used until Passport restarts.")
        set_up_keyboard()

    def can_choose_key() -> bool:
        return launcher.mode == "direct" and keyboard is not None and keyboard.listening

    def choose_key() -> None:
        """Ask the user to press the keys."""
        if can_choose_key():
            ui.post(lambda: ui.show_key_picker(
                dictation["key"], keyboard.record,
                lambda key: _in_thread(lambda: choose_dictation_key(key), "key")))

    def own_dictation_key() -> bool:
        return dictation["key"] not in (*controls.DICTATION_KEYS, controls.NO_DICTATION_KEY)

    def toggle_polish() -> None:
        enabled = not launcher.polish
        try:
            save_polish(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled:
                notify("Could not save the polish setting. Polish stays off.")
                return
            launcher.set_polish(False)
            notify("Polish is off for this session. Restart restores the saved setting.")
            return
        launcher.set_polish(enabled)
        if enabled:
            notify("Minutes sends dictation text and saved Custom Words to your AI provider.")

    def hotkey_failed() -> bool:
        return bool(hotkey is not None and getattr(hotkey, "failed", False))

    def ask_label(_item: Any = None) -> str:
        if hotkey_failed():
            return f"Ask with {HOTKEY_LABEL} (shortcut in use)"
        return f"Ask with {HOTKEY_LABEL}"

    def toggle_ask() -> None:
        enabled = not launcher.ask
        try:
            save_ask(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled:
                notify("Could not save the Ask shortcut setting. Ask stays off.")
                return
            launcher.set_ask(False)
            set_up_keyboard()
            if hotkey is not None:
                try:
                    hotkey.stop()
                except Exception:
                    pass
            notify("Ask is off for this session. Restart restores the saved setting.")
            return
        launcher.set_ask(enabled)
        set_up_keyboard()
        if enabled:
            if hotkey is not None:
                try:
                    hotkey.start()
                except Exception:
                    pass
                if hotkey_failed():
                    notify(f"{HOTKEY_LABEL} is in use by another program.")
        elif hotkey is not None:
            try:
                hotkey.stop()
            except Exception:
                pass

    def toggle_ask_speak() -> None:
        enabled = not bool(speak_state["value"])
        try:
            save_ask_speak(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled:
                notify(
                    "Could not save the spoken answers setting. "
                    "Spoken answers stay off."
                )
                return
            speak_state["value"] = False
            setter = getattr(ask_controller, "set_speak_ask", None)
            if callable(setter):
                try:
                    setter(False)
                except Exception:
                    pass
            stop = getattr(ask_controller, "stop_voice", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
            notify(
                "Spoken answers are off for this session. "
                "Restart restores the saved setting."
            )
            return
        speak_state["value"] = enabled
        setter = getattr(ask_controller, "set_speak_ask", None)
        if callable(setter):
            try:
                setter(enabled)
            except Exception:
                pass
        if not enabled:
            stop = getattr(ask_controller, "stop_voice", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass

    def toggle_computer_use() -> None:
        enabled = consent["value"] is not True
        if not enabled:
            stop = getattr(ask_controller, "stop_task", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
        try:
            save_computer_use(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled:
                notify(
                    "Could not save the computer use setting. "
                    "Computer use stays off."
                )
                return
            consent["value"] = False
            notify(
                "Computer use is off for this session. "
                "Restart restores the saved setting."
            )
            return
        consent["value"] = enabled

    def forget_allowed_apps() -> None:
        from bridge.dsh_profile import forget_permissions

        try:
            forget_permissions()
        except OSError as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            notify("Could not forget the allowed apps. Stop the task and try again.")
            return
        notify("Passport will ask again before it uses each app.")

    def rebuild_menu() -> None:
        icon = icon_ref.get("icon")
        if icon is None:
            return
        try:
            icon.menu = build_menu()
            icon.update_menu()
        except Exception:
            pass

    def add_skill() -> None:
        from bridge import skills

        chosen: Optional[str] = None
        if pick_skill_archive is not None:
            try:
                chosen = pick_skill_archive()
            except Exception:
                chosen = None
        else:
            try:
                import tkinter as tk
                from tkinter import filedialog

                root = tk.Tk()
                root.withdraw()
                try:
                    chosen = filedialog.askopenfilename(
                        title="Add skill",
                        filetypes=[
                            ("Skill archives", "*.zip *.skill"),
                            ("All files", "*.*"),
                        ],
                    )
                finally:
                    try:
                        root.destroy()
                    except Exception:
                        pass
            except Exception:
                chosen = None
        if not chosen:
            return
        try:
            imported = skills.import_skill_archive(chosen, root=skills_root)
        except skills.SkillImportError as exc:
            notify(f"Could not add skill: {exc}")
            return
        except OSError as exc:
            notify(f"Could not add skill: {exc}")
            return
        rebuild_menu()
        notify(f"Added skill {imported.name}")

    def set_default_skill(app: str, skill_name: str) -> None:
        try:
            save_default_skill(app, skill_name)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            notify("Could not save the default skill.")
            return
        default_skills_state[app] = skill_name
        rebuild_menu()

    def _installed_skills() -> List[Any]:
        from bridge import skills

        try:
            return list(skills.list_skills(skills_root))
        except Exception:
            return []

    def _app_default_items(app: str) -> List[Any]:
        from bridge import skills

        installed = _installed_skills()
        names = [info.name for info in installed]
        configured = default_skills_state.get(app, "")
        items: List[Any] = [
            item(
                "None",
                lambda *_: set_default_skill(app, ""),
                checked=lambda _, a=app: default_skills_state.get(a, "") == "",
                radio=True,
            )
        ]
        for info in installed:
            name = info.name
            items.append(
                item(
                    name,
                    lambda *_, a=app, n=name: set_default_skill(a, n),
                    checked=lambda _, a=app, n=name: default_skills_state.get(a, "") == n,
                    radio=True,
                )
            )
        if configured and configured not in names:
            items.append(
                item(
                    f"{configured} (not installed)",
                    lambda *_, a=app, n=configured: set_default_skill(a, n),
                    checked=lambda _, a=app, n=configured: default_skills_state.get(a, "") == n,
                    radio=True,
                )
            )
        return items

    def build_menu() -> Any:
        from bridge import skills

        skill_items: List[Any] = [
            item("Add skill\u2026", lambda *_: _in_thread(add_skill, "skill")),
        ]
        for app in skills.SKILL_APPS:
            label = f"{skills.APP_LABELS.get(app, app)} default"
            skill_items.append(item(label, pystray_module.Menu(*_app_default_items(app))))
        return pystray_module.Menu(
            item(lambda _: launcher.status, None, enabled=False),
            item("Open Passport", lambda *_: open_home(), default=True),
            item("Polish dictation with AI", lambda *_: toggle_polish(),
                 checked=lambda _: launcher.polish,
                 visible=lambda _: launcher.mode == "direct"),
            item("Remember spelling",
                 lambda *_: _in_thread(remember_spelling, "remember")),
            item("Recover last dictation", lambda *_: launcher.retry_last_dictation(),
                 visible=lambda _: launcher.can_retry_last,
                 enabled=lambda _: not launcher.recovering),
            item("Copy last edit", lambda *_: launcher.copy_last_edit(),
                 visible=lambda _: launcher.can_copy_last_edit),
            item("Copy original", lambda *_: launcher.copy_original(),
                 visible=lambda _: launcher.can_copy_original),
            item("Try again", lambda *_: _in_thread(launcher.retry, "retry"),
                 visible=lambda _: launcher.needs_retry),
            item("Set up Passport\u2026", lambda *_: open_setup()),
            item("Dictation settings\u2026",
                 lambda *_: _in_thread(open_dictation_settings, "dictation-settings")),
            item("Skills", pystray_module.Menu(*skill_items)),
            item(
                "Advanced",
                pystray_module.Menu(
                    item("Type directly", lambda *_: switch_mode("direct"),
                         checked=lambda _: launcher.mode == "direct", radio=True),
                    item("Send audio to VB-Cable", lambda *_: switch_mode("cable"),
                         checked=lambda _: launcher.mode == "cable", radio=True),
                    item(ask_label, lambda *_: toggle_ask(),
                         checked=lambda _: launcher.ask,
                         enabled=lambda _: not hotkey_failed(),
                         visible=lambda _: launcher.mode == "direct"),
                    item("Dictation key", pystray_module.Menu(*[
                        item(label, lambda *_, chosen=key: choose_dictation_key(chosen),
                             checked=lambda _, chosen=key: dictation["key"] == chosen, radio=True)
                        for key, label in (*controls.DICTATION_KEYS.items(),
                                           (controls.NO_DICTATION_KEY, "None"))],
                        item(lambda _: chord.name_of(dictation["key"]), lambda *_: None,
                             checked=lambda _: True, radio=True,
                             visible=lambda _: own_dictation_key()),
                        item("Choose another key\u2026", lambda *_: choose_key(),
                             enabled=lambda _: can_choose_key())),
                         visible=lambda _: launcher.mode == "direct"),
                    item("Speak Ask answers", lambda *_: toggle_ask_speak(),
                         checked=lambda _: bool(speak_state["value"])),
                    item("Let Passport use my computer", lambda *_: toggle_computer_use(),
                         checked=lambda _: consent["value"] is True,
                         visible=lambda _: launcher.mode == "direct" and _task_runtime() is not None),
                    item("Set up computer use\u2026", lambda *_: webbrowser.open(TASKS_URL),
                         visible=lambda _: launcher.mode == "direct" and _task_runtime() is None),
                    item("Forget allowed apps", lambda *_: forget_allowed_apps(),
                         visible=lambda _: launcher.mode == "direct" and _task_runtime() is not None),
                ),
            ),
            item("Quit", on_quit),
        )

    from bridge import vocabulary

    tracker = last_window if last_window is not None else vocabulary.LastAppWindow()
    tracker.start()

    def remember_spelling() -> None:
        from bridge import direct
        from bridge.copy_selection import AnySelection

        try:
            exe = direct.find_minutes_exe(getattr(args, "minutes_exe", None))
        except direct.MinutesNotFoundError:
            exe = None
        outcome, term = vocabulary.remember_spelling(tracker, AnySelection(), exe)
        print(f"vocabulary {outcome.name}", flush=True)
        notify(vocabulary.message_for(outcome, term))

    def open_dictation_settings() -> None:
        from bridge import direct, engine

        try:
            engine.open_settings(direct.find_minutes_exe(getattr(args, "minutes_exe", None)))
        except Exception as exc:
            print(f"engine_error {type(exc).__name__}", flush=True)
            notify("Could not open the dictation settings. Install Passport again.")

    def on_quit(icon: Any, item: Any) -> None:
        ui.quit()

    item = pystray_module.MenuItem
    menu = build_menu()
    icon = pystray_module.Icon(
        "passport",
        create_icon_image(pil_module, launcher.icon_colour),
        launcher.status,
        menu,
    )
    icon_ref["icon"] = icon
    if instance is not None:
        instance.on_show_request(open_home)

        if hasattr(instance, "on_quit_request"):

            def quit_requested() -> None:
                print("quit_request", flush=True)
                ui.post(lambda: on_quit(None, None))

            instance.on_quit_request(quit_requested)
    icon.run_detached()
    tray_thread = threading.Thread(target=draw_tray, args=(icon,), name="passport-tray", daemon=True)
    tray_thread.start()
    if pending_notice is not None:
        notify(pending_notice)
    if first_run:
        open_setup()
    else:
        launcher.start(args)
    starting["now"] = False
    if keyboard is not None:
        _quietly(keyboard.start)
        if early is not None:
            print(f"keys_ms {early.keys_ms()}", flush=True)
        print(f"keyboard listening={keyboard.listening} request_keys={not keyboard.ask_failed}", flush=True)
        if keyboard.ask_failed:
            notify(ASK_KEYS_TAKEN_TEXT)
    set_up_keyboard()
    if voice is not None:
        _in_thread(lambda: mic_found(pc_mic.available()), "mic-check")
    try:
        ui.run()
    finally:
        # Win32 hotkeys, the tray icon and Tk windows belong to the thread that
        # created them, so stop them here, in order. Only the closes that can block go under a
        # shared deadline so a stuck one cannot keep the process alive and stop
        # main from marking the run clean.
        if hotkey is not None:
            try:
                hotkey.stop()
            except Exception:
                pass
        for part in (keyboard, voice):
            if part is not None:
                _quietly(part.stop if part is keyboard else part.close)
        close_windows = getattr(ask_controller, "close_windows", None)
        if callable(close_windows):
            try:
                close_windows()
            except Exception:
                pass
        deadline = time.monotonic() + SHUTDOWN_DEADLINE_SECONDS
        steps: List[Tuple[str, Callable[[], Any]]] = [
            ("ask_controller", ask_controller.close),
        ]
        if mcp_server is not None:
            steps.append(("mcp_server", mcp_server.close))
        steps.append(("launcher", launcher.stop))
        slow = _close_with_deadline(steps, deadline)
        if slow is not None:
            print(f"shutdown_slow {slow}", flush=True)
        icon_ref.clear()
        tray_changed.set()
        tray_thread.join(0.5)
        icon.stop()
        tracker.stop()
    return 0


def main(argv: Optional[List[str]] = None, *, bridge_cli: Any = cli, early: Any = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--quit" in raw:
        instance = single_instance.claim()
        if instance is not None and not instance.first:
            instance.ask_first_to_quit()
            instance.close()
            return 0
        if instance is not None:
            instance.close()
        print("not_running", flush=True)
        return 1
    tray, routed = route_args(raw)
    if not tray:
        return bridge_cli.main(routed)
    try:
        args = parse_tray_args(bridge_cli, routed)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 1
    instance = early.instance if early is not None else single_instance.claim()
    if instance is not None and not instance.first:
        instance.ask_first_to_show()
        return 0
    from bridge import engine

    sys.stdout = sys.stderr = _TimestampedLog(log_path())
    # A start line without a matching exit line means the process was killed.
    print(f"tray_start {os.getpid()}", flush=True)
    config.keep_backup()
    try:
        print(f"engine {engine.unpack()}", flush=True)
    except Exception as exc:
        print(f"engine_error {type(exc).__name__}", flush=True)
    run = lifecycle.Lifecycle(lifecycle.state_path(log_path()))
    try:
        run.begin()
        run.start_heartbeat()
    except Exception as exc:
        print(f"lifecycle_error {type(exc).__name__}", flush=True)
    # Mark the run clean when Windows signs out or shuts down, before it ends us.
    session_handler = install_session_end_handler(run)
    code = 1
    try:
        scope_registry = None
        try:
            from bridge.scope import ScopeRegistry

            scope_registry = ScopeRegistry()
        except Exception as exc:
            print(f"scope_error {type(exc).__name__}", flush=True)
        code = run_tray(
            args,
            reload_args=lambda: parse_tray_args(bridge_cli, routed),
            bridge_cli=bridge_cli,
            instance=instance,
            first_run=needs_setup(),
            scope_registry=scope_registry,
            on_session_end=lambda: handle_session_end(run),
            early=early,
        )
        return code
    finally:
        print(f"tray_exit {code}", flush=True)
        try:
            run.finish()
        except Exception as exc:
            print(f"lifecycle_error {type(exc).__name__}", flush=True)


def log_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "Passport" / "bridge.log"


class _TimestampedLog:
    """Line-buffered log for the windowless tray; the bridge prints numbers, never text."""

    MAX_BYTES = 1_000_000

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > self.MAX_BYTES:
            path.replace(path.with_suffix(".old.log"))
        self._file = open(path, "a", encoding="utf-8", buffering=1)
        faulthandler.enable(self._file)
        try:
            # Python fatal errors write to C-level stderr, which a windowless
            # app does not have; point it at the log so they are not lost.
            os.dup2(self._file.fileno(), 2)
        except OSError:
            pass
        self._lock = threading.Lock()
        self._pending = ""

    def fileno(self) -> int:
        """Lets faulthandler write thread stacks straight into the log."""
        return self._file.fileno()

    def write(self, text: str) -> int:
        with self._lock:
            self._pending += text
            *lines, self._pending = self._pending.split("\n")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            for line in lines:
                self._file.write(f"{stamp} {line}\n")
        return len(text)

    def flush(self) -> None:
        self._file.flush()


if __name__ == "__main__":
    sys.exit(main(early=_EARLY))
