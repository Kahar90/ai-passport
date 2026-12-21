"""Windows tray launcher for the AI Passport dictation bridge."""

from __future__ import annotations

import copy
import ctypes
import faulthandler
import inspect
import json
import os
import sys
import threading
import time
import webbrowser
from ctypes import wintypes
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from bridge import cli, config, install, lifecycle, protocol, single_instance

if TYPE_CHECKING:
    import asyncio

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
    "ready": "Hold \u25b2 on the Passport and talk. Your words are typed where the cursor is.",
    "transcribing": "Turning your speech into text\u2026",
    "failed": "Your recording was kept. Choose Recover last dictation to try it again.",
    "edit_failed": "Nothing was changed. Choose Copy original or Copy last edit in the tray if available.",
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
COMPANION_HOTKEY_ID = 3
COMPANION_HOTKEY_VK = 0x20
COMPANION_HOTKEY_LABEL = "Ctrl+Alt+Space"
WORKSPACE_HOTKEY_ID = 4
WORKSPACE_HOTKEY_VK = 0x57
WORKSPACE_HOTKEY_LABEL = "Ctrl+Alt+W"
STARTING_TEXT = "Passport is still starting."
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


def _config_defaults() -> Tuple[Optional[str], Optional[str], bool, bool]:
    try:
        loaded = config.load()
    except Exception:
        return None, None, False, False
    if loaded is None:
        return None, None, False, False
    mode = loaded.mode if loaded.mode in ("direct", "cable") else None
    name = loaded.name if isinstance(loaded.name, str) and loaded.name else None
    polish = getattr(loaded, "polish", False) is True
    edit = getattr(loaded, "edit", False) is True
    return mode, name, polish, edit


def _edit_support_error(args: Any) -> Optional[str]:
    """Return a user-facing reason voice edit cannot be enabled, or None."""

    try:
        selection = cli._load_selection_adapter()
    except Exception:
        selection = None
    if selection is None:
        return (
            "Voice edit needs Windows text selection support, which is unavailable "
            "on this computer. Voice edit stays off."
        )
    try:
        from bridge import direct

        exe = direct.find_minutes_exe(getattr(args, "minutes_exe", None))
    except Exception:
        return (
            "Voice edit could not find Minutes and stays off. "
            "Make sure Minutes is installed or check --minutes-exe, then try again."
        )
    try:
        supported = bool(direct.minutes_supports(exe, "--edit-selection"))
    except Exception:
        supported = False
    if not supported:
        return (
            "Voice edit is not supported by this Minutes version and stays off. "
            "Update Minutes to a version with --edit-selection support, then try again."
        )
    return None


def with_tray_defaults(argv: List[str]) -> List[str]:
    mode, name, polish, edit = _config_defaults()
    defaults = [
        "--fast-ac",
        "--mode",
        mode or DEFAULT_MODE,
        "--device",
        DEFAULT_DEVICE,
    ]
    if polish:
        defaults = ["--polish"] + defaults
    if edit:
        defaults = ["--edit"] + defaults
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
        self._ask_web = True
        self._clipboard_factory = clipboard_factory
        self._progress_factory = progress_factory
        self._op_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._edit_lock = threading.Lock()
        self._last_edit_original: Optional[str] = None
        self._last_edit_result: Optional[str] = None
        self._session: Optional[_ActiveSession] = None
        self._generation = 0
        self._args: Any = None
        self._mode = DEFAULT_MODE
        self._status = "Stopped"
        self._state = "stopped"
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

    @property
    def status(self) -> str:
        with self._state_lock:
            return self._status

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    @property
    def icon_colour(self) -> Tuple[int, int, int, int]:
        with self._state_lock:
            return ICON_COLOURS.get(self._state, ICON_COLOURS["disconnected"])

    @property
    def icon_color(self) -> Tuple[int, int, int, int]:
        return self.icon_colour

    @property
    def detail(self) -> str:
        with self._state_lock:
            return DETAILS.get(self._state, "")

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
    def ask_web(self) -> bool:
        with self._state_lock:
            return bool(self._ask_web)

    @property
    def edit(self) -> bool:
        args = self._args
        return bool(getattr(args, "edit", False)) if args is not None else False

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
                    self._needs_retry = False
                    if self._failure_reason is not None:
                        self._state = "failed"
                        self._status = (
                            f"Failed: {failure_reason_text(self._failure_reason)}"
                        )
                    else:
                        self._state = "ready"
                        self._status = "Ready"
                self._notify_change()
            elif name in EVENT_STATUS:
                text, state = EVENT_STATUS[name]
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
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return
                self._polishing = False
                self._failure_reason = None
                self._state = "edit_failed"
                self._status = "Edit failed"
            self._notify_change()
            self._notify(
                "Edit failed. Choose Copy last edit or Copy original in the tray."
            )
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
                f"{text}. Your audio was kept. Choose Recover last dictation to try again."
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
        except Exception:
            success = False
        finally:
            with self._retry_lock:
                self._retry_in_progress = False
                self._retry_thread = None
        self._notify_change()
        if success:
            self._notify("Text copied, paste with Ctrl+V")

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
            self._state = "disconnected"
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

    def set_edit(self, enabled: bool) -> bool:
        """Update the live edit setting; it applies without reconnecting Bluetooth."""

        with self._op_lock:
            if self._args is None:
                return False
            self._args.edit = bool(enabled)
            return True

    def set_ask(self, enabled: bool) -> bool:
        with self._state_lock:
            self._ask = bool(enabled)
        if not self._ask:
            self._interrupt_ask_voice()
        return True

    def set_ask_web(self, enabled: bool) -> bool:
        with self._state_lock:
            self._ask_web = bool(enabled)
        return True

    def set_ask_controller(self, controller: Any) -> None:
        with self._state_lock:
            self._ask_controller = controller

    def _interrupt_ask_voice(self) -> None:
        controller = self._ask_controller
        if controller is None:
            return
        interrupt = getattr(controller, "interrupt", None)
        if not callable(interrupt):
            interrupt = getattr(controller, "stop_voice", None)
        if callable(interrupt):
            try:
                interrupt()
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


ASK_CONFIG_KEYS = (
    "ask",
    "ask_web",
    "ask_speak",
    "computer_use",
    "task_access",
    "default_skills",
    "hermes_enabled",
    "active_scope",
)


def _saved_ask_keys() -> Dict[str, Any]:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: data[key] for key in ASK_CONFIG_KEYS if key in data}


def _restore_ask_keys(values: Any) -> None:
    if not isinstance(values, dict) or not values:
        return
    try:
        path = Path(config.config_path())
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        for key in ASK_CONFIG_KEYS:
            if key in values:
                data[key] = values[key]
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, path)
    except Exception:
        pass


def _load_ask_flag(key: str) -> bool:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return True
    if not isinstance(data, dict):
        return True
    return data.get(key) is not False


def load_ask() -> bool:
    return _load_ask_flag("ask")


def load_ask_web() -> bool:
    return _load_ask_flag("ask_web")


def load_ask_speak() -> bool:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return data.get("ask_speak") is True


def load_computer_use() -> Optional[bool]:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("task_access")
    if isinstance(value, bool):
        return value
    # Before 0.8.0 the saved yes covered clicks only, and each task asked about files and
    # commands. That yes is asked for once more. A no stays a no.
    return False if data.get("computer_use") is False else None


def _save_ask_flag(key: str, enabled: bool) -> None:
    path = Path(config.config_path())
    data: Optional[dict] = None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = dict(loaded)
    except Exception:
        data = None
    if data is None:
        data = {
            "name": config.default_name(),
            "mode": DEFAULT_MODE,
            "polish": False,
            "edit": False,
        }
    data[key] = bool(enabled)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


def save_ask(enabled: bool) -> None:
    _save_ask_flag("ask", enabled)


def save_ask_web(enabled: bool) -> None:
    _save_ask_flag("ask_web", enabled)


def save_ask_speak(enabled: bool) -> None:
    _save_ask_flag("ask_speak", bool(enabled))


def load_hermes_enabled() -> bool:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return True
    if not isinstance(data, dict):
        return True
    if "hermes_enabled" not in data:
        return True
    return data.get("hermes_enabled") is not False


def save_hermes_enabled(enabled: bool) -> None:
    _save_ask_flag("hermes_enabled", bool(enabled))


def load_hermes_desktop() -> bool:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return data.get("hermes_desktop") is True


def save_hermes_desktop(enabled: bool) -> None:
    _save_ask_flag("hermes_desktop", bool(enabled))


def load_active_scope() -> str:
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return "personal"
    if not isinstance(data, dict):
        return "personal"
    value = data.get("active_scope")
    if value == "temporary":
        return "temporary"
    return "personal"


def save_active_scope(scope_id: str) -> None:
    if not isinstance(scope_id, str) or not scope_id.strip():
        return
    _save_config_key("active_scope", scope_id)


def save_computer_use(enabled: bool) -> None:
    _save_ask_flag("task_access", enabled)


def _save_config_key(key: str, value: Any) -> None:
    path = Path(config.config_path())
    data: Optional[dict] = None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = dict(loaded)
    except Exception:
        data = None
    if data is None:
        data = {
            "name": config.default_name(),
            "mode": DEFAULT_MODE,
            "polish": False,
            "edit": False,
        }
    data[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


def load_default_skills() -> Dict[str, str]:
    from bridge import skills

    result: Dict[str, str] = dict(skills.DEFAULT_APP_SKILLS)
    try:
        data = json.loads(Path(config.config_path()).read_text(encoding="utf-8"))
    except Exception:
        return result
    if not isinstance(data, dict):
        return result
    saved = data.get("default_skills")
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
    path = Path(config.config_path())
    data: Optional[dict] = None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = dict(loaded)
    except Exception:
        data = None
    if data is None:
        data = {
            "name": config.default_name(),
            "mode": DEFAULT_MODE,
            "polish": False,
            "edit": False,
        }
    defaults = data.get("default_skills")
    if not isinstance(defaults, dict):
        defaults = {}
    else:
        defaults = dict(defaults)
    defaults[app] = skill_name
    data["default_skills"] = defaults
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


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


def save_mode(mode: str) -> None:
    ask_keys = _saved_ask_keys()
    saved = config.load()
    if saved is not None:
        config.save(replace(saved, mode=mode))
    else:
        config.save(config.Config(name=config.default_name(), mode=mode))
    _restore_ask_keys(ask_keys)


def save_polish(enabled: bool) -> None:
    ask_keys = _saved_ask_keys()
    try:
        saved = config.load()
    except Exception:
        saved = None
    if saved is not None:
        config.save(replace(saved, polish=bool(enabled)))
        _restore_ask_keys(ask_keys)
        return
    config.save(
        config.Config(
            name=config.default_name(),
            mode=DEFAULT_MODE,
            polish=bool(enabled),
        )
    )
    _restore_ask_keys(ask_keys)


def save_edit(enabled: bool) -> None:
    ask_keys = _saved_ask_keys()
    try:
        saved = config.load()
    except Exception:
        saved = None
    if saved is not None:
        config.save(replace(saved, edit=bool(enabled)))
        _restore_ask_keys(ask_keys)
        return
    config.save(
        config.Config(
            name=config.default_name(),
            mode=DEFAULT_MODE,
            edit=bool(enabled),
        )
    )
    _restore_ask_keys(ask_keys)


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
        hermes_engine: Any = None,
        hermes_enabled: Optional[Callable[[], bool]] = None,
        local_pipeline_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._root = root
        # An answer opens without the keyboard focus, so Escape is caught while it shows.
        self._escape_factory = escape_factory
        self._escape: Any = None
        self._scale = scale
        self._panel_factory = panel_factory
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
        self._epoch = 0
        self._replacing = False
        self._scope_registry = scope_registry
        self._voice_memory_cancel = None
        self._hermes_engine = hermes_engine
        self._hermes_enabled = hermes_enabled
        self._local_pipeline_factory = local_pipeline_factory
        self._desktop_gateway: Any = None
        self._task_router: Any = None
        self._workspace: Any = None

    def attach_workspace(self, app: Any) -> None:
        self._workspace = app

    def _workspace_wants_voice(self) -> bool:
        app = self._workspace
        if app is None:
            return False
        try:
            return bool(app.wants_voice())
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

    def interrupt(self, stop_live: bool = True) -> None:
        live = self._live
        if stop_live and live is not None and live.active:
            self._stop_hands_free("interrupted")
        else:
            self._stop_presenter_voice()
        presenter = self._guide
        cancel = getattr(presenter, "cancel_cue", None) if presenter is not None else None
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass
        gateway = self._desktop_gateway
        if gateway is not None:
            try:
                gateway_cancel = getattr(gateway, "cancel", None)
                if callable(gateway_cancel):
                    gateway_cancel()
            except Exception:
                pass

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
                    "to DeepSeek. Passport takes no computer actions.\n\n"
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

    def active_scope_label(self) -> str:
        registry = self._scope_registry
        if registry is None:
            try:
                from bridge.scope import ScopeRegistry

                registry = ScopeRegistry()
                self._scope_registry = registry
            except Exception:
                return ""
        try:
            scope = registry.active()
        except Exception:
            return ""
        if getattr(scope, "kind", None) == "temporary":
            return "Off the record"
        return ""

    def _apply_scope_label(self) -> None:
        label = self.active_scope_label()

        def work() -> None:
            try:
                self._apply(("scope", label), False)
            except Exception:
                pass

        self._schedule(work)

    def _seed_scope_label(self) -> None:
        from bridge.ask_panel import reduce

        try:
            self._view = reduce(self._view_state(), ("scope", self.active_scope_label()))
        except Exception:
            pass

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
        self._apply_scope_label()
        if previous == "temporary" and scope_id != "temporary":
            engine = self._hermes_engine
            if engine is not None:
                try:
                    engine.reset_scope("temporary")
                except Exception:
                    pass
        if self._hermes_active():
            engine = self._hermes_engine
            if engine is not None:
                try:
                    engine.warm(scope_id, self._scope_persistent(scope_id))
                except Exception:
                    pass

    def _hermes_active(self) -> bool:
        engine = self._hermes_engine
        if engine is None:
            return False
        callback = self._hermes_enabled
        if callback is None:
            enabled = bool(getattr(engine, "enabled", False))
        else:
            try:
                enabled = bool(callback())
            except Exception:
                return False
        if not enabled:
            return False
        try:
            return bool(engine.available())
        except Exception:
            return False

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
        if self._workspace_wants_voice():
            return True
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
        if self._workspace_wants_voice():
            app = self._workspace
            try:
                app.voice_text(text)
            except Exception:
                pass
            return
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
            self._schedule(self.prepare_task)

    def detach_pipeline(self, pipeline: Any) -> None:
        with self._lock:
            if self._pipeline is pipeline:
                self._pipeline = None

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
        return self._panel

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
        if self._workspace_wants_voice():
            app = self._workspace
            if name == "level":
                try:
                    level = data if isinstance(data, (int, float)) else 0.0
                    app.device_level(float(level))
                except Exception:
                    pass
            elif name == "transcript":
                payload = data if isinstance(data, dict) else {}
                if payload.get("live"):
                    try:
                        app.device_words(str(payload.get("text", "")))
                    except Exception:
                        pass
        if name in ("press", "transcript", "ended"):
            payload = data if isinstance(data, dict) else {}
            keep_live = (
                name == "transcript"
                and not payload.get("live")
                and self._live is not None
                and self._live.expecting
            )
            self.interrupt(stop_live=not keep_live)
        if name == "stream":
            payload = data if isinstance(data, dict) else {}
            text = payload.get("text")
            if isinstance(text, str):
                epoch = self._epoch

                def paint_stream() -> None:
                    if self._epoch == epoch:
                        self._apply(("stream", text))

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
            if (
                pipeline is not None
                and getattr(pipeline, "conversation", conversation) is not conversation
            ):
                return
            view = self._view_state()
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
                    if presenter is None and self.speak_ask():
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

    def __call__(self, conversation: Any, result: Any = None) -> None:
        self.on_conversation(conversation, result)

    def on_ask_state(self, state: str, question: Optional[str] = None) -> None:
        if state in ("working", "waiting"):
            # Status-only updates from the Hermes gateway. They must never
            # call interrupt(): that would cancel the turn they describe.
            return
        if state == "thinking":
            live = self._live
            keep_live = bool(
                live is not None and live.on_thinking(question)
            )
            self.interrupt(stop_live=not keep_live)
        elif state in ("listening", "failed", "task", "guide_end"):
            self.interrupt()
            self._forget_muted()
        if state in ("task", "guide_end"):
            self._schedule(self._close_conversation)
            return
        if state == "listening":
            event: Any = ("voice_started", None)
        elif state == "thinking":
            event = ("thinking", question)
        elif state == "failed":
            event = ("failed", None)
        else:
            return
        epoch = self._epoch

        def work() -> None:
            if self._epoch != epoch:
                return
            if state == "thinking" and isinstance(question, str) and question.strip():
                self._last_question = question.strip()
            self._apply(event, False)

        self._schedule(work)

    def trigger(self) -> None:
        self.interrupt()
        snapshot = None
        try:
            if self._load_selection is not None:
                adapter = self._load_selection()
            else:
                adapter = cli._load_selection_adapter()
            if adapter is not None:
                snapshot = adapter.capture()
        except Exception:
            snapshot = None
        text = getattr(snapshot, "text", None)
        if not isinstance(text, str) or not text.strip():
            self._schedule(self._start_snip)
            return
        self._schedule(lambda: self._open_snapshot(snapshot))

    def trigger_companion(self) -> None:
        self._schedule(self._open_companion)

    def _open_companion(self) -> None:
        self.interrupt()
        pipeline = self._current_pipeline()
        if pipeline is None:
            pipeline = self._ensure_local_pipeline()
        if pipeline is None:
            self._apply(("notice", STARTING_TEXT), False)
            return
        starter = getattr(pipeline, "start_companion_conversation", None)
        if not callable(starter):
            return
        try:
            started = bool(
                starter(window=0, allow_without_asker=bool(self._hermes_active()))
            )
        except Exception:
            started = False
        if not started:
            return
        conversation = getattr(pipeline, "conversation", None)
        if conversation is None:
            return
        self._epoch += 1
        self._seed_scope_label()
        self._apply(("open", conversation), True)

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
        asker = None
        try:
            exe = direct.find_minutes_exe(None)
        except Exception:
            exe = None
        if exe:
            try:
                asker = direct.MinutesAsker(exe)
            except Exception:
                asker = None
        if asker is None and not self._hermes_active():
            return None
        try:
            pipeline = direct.DirectPipeline(
                _NullDecoder(),
                _NullTranscriber(),
                _NullPaster(),
                _NullFocus(),
                asker=asker,
                on_conversation=self,
                companion=True,
            )
        except Exception:
            return None
        self.attach_pipeline(pipeline)
        return pipeline

    def _start_snip(self) -> None:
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
            overlay.capture(self._on_snip_done)
        except Exception:
            self._snip = None

    def _on_snip_done(self, image: Any) -> None:
        self._snip = None
        if image is None:
            return
        self._schedule(lambda: self._open_image(image))

    def _open_image(self, image: Any) -> None:
        self.interrupt()
        pipeline = self._current_pipeline()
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
            return
        conversation = getattr(pipeline, "conversation", None)
        if conversation is None:
            return
        self._epoch += 1
        self._seed_scope_label()
        self._apply(("open", conversation), True)

    def _open_snapshot(self, snapshot: Any) -> None:
        self.interrupt()
        pipeline = self._current_pipeline()
        if pipeline is None:
            self._apply(("notice", STARTING_TEXT), False)
            return
        try:
            started = bool(pipeline.start_conversation(snapshot))
        except Exception:
            started = False
        if not started:
            return
        conversation = getattr(pipeline, "conversation", None)
        if conversation is None:
            return
        self._epoch += 1
        self._seed_scope_label()
        self._apply(("open", conversation), True)

    def _submit(self, question: str) -> None:
        pipeline = self._current_pipeline()
        if pipeline is None:
            self.interrupt()
            self._schedule(lambda: self._apply(("failed", None), False))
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
        if desktop_target is None and self._hermes_active():
            scope_id = self.active_scope()
            engine = self._hermes_engine
            persistent = self._scope_persistent(scope_id)
            ready = engine is not None and self._engine_ready(engine, scope_id)
            if (
                self._conversation_has_no_context(pipeline)
                and ready
                and callable(getattr(pipeline, "submit_agent_typed", None))
            ):
                if self._submit_hermes(pipeline, question):
                    return
            elif engine is not None and not ready:
                try:
                    engine.warm(scope_id, persistent)
                except Exception:
                    pass
        try:
            if desktop_target is not None:
                accepted = bool(
                    pipeline.submit_typed(question, desktop_target=desktop_target)
                )
            else:
                accepted = bool(pipeline.submit_typed(question))
        except Exception:
            accepted = False
        if not accepted:
            self.interrupt()
            self._schedule(lambda: self._apply(("failed", None), False))

    def _conversation_has_no_context(self, pipeline: Any) -> bool:
        try:
            conversation = pipeline.conversation
        except Exception:
            return False
        if conversation is None:
            return False
        text = getattr(conversation, "text", "")
        rows = getattr(conversation, "rows", "")
        image = getattr(conversation, "image", None)
        return not (text or rows or image is not None or any(
            turn.used_screen or turn.guide for turn in conversation.turns
        ))

    def _engine_ready(self, engine: Any, scope_id: str) -> bool:
        try:
            return bool(engine.ready(scope_id))
        except Exception:
            return False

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

    def ask_voice_memory(self, pipeline, conversation, question, live):
        from bridge.hermes_engine import HermesUnavailableError

        if self._current_pipeline() is not pipeline or not self._hermes_active():
            return None
        engine = self._hermes_engine
        scope = self.active_scope()
        persistent = self._scope_persistent(scope)
        if not self._engine_ready(engine, scope):
            engine.warm(scope, persistent)
            return None
        epoch = self._epoch

        def current():
            return (self._epoch == epoch and self.active_scope() == scope
                    and self._current_pipeline() is pipeline and live())

        def start():
            if current():
                self._apply(("open", conversation))
                self._apply(("thinking", question))

        def cancel():
            engine.cancel(scope)

        self._voice_memory_cancel = cancel
        self._schedule(start)
        try:
            if not current():
                return None
            return self._hermes_answer(engine, scope, persistent, question, current)
        except HermesUnavailableError:
            return None
        finally:
            if self._voice_memory_cancel is cancel:
                self._voice_memory_cancel = None

    def _desktop_enabled(self) -> bool:
        try:
            return bool(load_hermes_desktop())
        except Exception:
            return False

    def resolve_desktop_target(self, snapshot: Any) -> Optional[str]:
        if not self._desktop_enabled():
            return None
        try:
            if self.active_scope() != "personal":
                return None
        except Exception:
            return None
        if snapshot is not None:
            text = getattr(snapshot, "text", None)
            if isinstance(text, str) and text.strip():
                return None
        try:
            from bridge.hermes_target import resolve_target

            target = resolve_target()
        except Exception:
            return ""
        if isinstance(target, str) and target.strip():
            try:
                self.desktop_gateway()
            except Exception:
                pass
            return target
        return ""

    def desktop_gateway(self) -> Any:
        if not self._desktop_enabled():
            return None
        try:
            if self.active_scope() != "personal":
                return None
        except Exception:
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

    def _hermes_answer(self, engine, scope_id, persistent, prompt, current):
        from bridge.ask import AskResult

        pieces = []
        next_frame = 0.0

        def stream(piece: str) -> None:
            nonlocal next_frame
            pieces.append(piece)
            now = time.monotonic()
            if now < next_frame:
                return
            next_frame = now + 0.06
            preview = "".join(pieces)

            def paint() -> None:
                if current():
                    self._apply(("stream", preview))

            self._schedule(paint)

        reply = engine.ask(scope_id, prompt, persistent=persistent, on_chunk=stream)
        return AskResult("answer", reply.text)

    def _submit_hermes(self, pipeline: Any, question: str) -> bool:
        from bridge.hermes_engine import HermesUnavailableError

        engine = self._hermes_engine
        scope_id = self.active_scope()
        persistent = self._scope_persistent(scope_id)
        epoch = self._epoch

        def runner(conversation: Any, prompt: str) -> Any:
            def current():
                return (self._epoch == epoch and pipeline.conversation is conversation
                        and self._view_state().conversation is conversation)

            try:
                return self._hermes_answer(engine, scope_id, persistent, prompt, current)
            except HermesUnavailableError:
                if self._epoch != epoch or pipeline.conversation is not conversation:
                    return None
                # The agent worker swallows exceptions, so fall back to Quick Ask
                # here instead of letting the question silently drop.
                try:
                    accepted = bool(pipeline.submit_typed(prompt))
                except Exception:
                    accepted = False
                if not accepted:
                    self.interrupt()
                    self._schedule(lambda: self._apply(("failed", None), False))
                return None

        def on_cancel() -> None:
            try:
                engine.cancel(scope_id)
            except Exception:
                pass

        try:
            return bool(
                pipeline.submit_agent_typed(question, runner, on_cancel=on_cancel)
            )
        except HermesUnavailableError:
            return False
        except Exception:
            return False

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

    def _replace(self) -> None:
        pipeline = self._current_pipeline()
        if pipeline is None:
            return
        if self._replacing or not self._view_state().replacing:
            return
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
                if applied or self._epoch != epoch:
                    return
                copied = isinstance(answer, str) and bool(answer) and self._copy_text(answer)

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
        self._apply(("typed_submit", question), False)
        self._submit(question)

    def _close_conversation(self) -> None:
        self.interrupt()
        cancel, self._voice_memory_cancel = self._voice_memory_cancel, None
        if cancel is not None:
            cancel()
        self._forget_muted()
        self._epoch += 1
        pipeline = self._current_pipeline()
        if pipeline is not None:
            try:
                pipeline.end_conversation()
            except Exception:
                pass
        self._last_question = None
        self._apply(("close", None), False)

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
            from bridge.ask_panel import REPLACE_ERRORS

            if self._view_state().error in REPLACE_ERRORS:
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
            self._replace()
        elif action == "expand":
            self._apply("expand", False)
        elif action == "compact":
            self._apply("compact", False)
        elif action == "close":
            self._close_conversation()

    def close(self) -> None:
        self.stop_task()
        self._catch_escape(False)
        self._close_desktop_gateway()
        router = self._task_router
        self._task_router = None
        if router is not None:
            try:
                router.stop_all()
            except Exception:
                pass
        engine = self._hermes_engine
        if engine is not None:
            try:
                engine.close()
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


def _in_thread(work: Callable[[], Any], name: str) -> None:
    def run() -> None:
        try:
            work()
        except Exception as exc:
            print(f"{name}_error {type(exc).__name__}", flush=True)

    threading.Thread(target=run, name=f"passport-{name}", daemon=True).start()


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
    save_edit: Callable[[bool], None] = save_edit,
    save_ask: Callable[[bool], None] = save_ask,
    load_ask: Callable[[], bool] = load_ask,
    save_ask_web: Callable[[bool], None] = save_ask_web,
    load_ask_web: Callable[[], bool] = load_ask_web,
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
    companion_hotkey: Any = None,
    workspace_hotkey: Any = None,
    scope_registry: Any = None,
    hermes_engine: Any = None,
    save_hermes_enabled: Callable[[bool], None] = save_hermes_enabled,
    load_hermes_enabled: Callable[[], bool] = load_hermes_enabled,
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

    if ask_controller is None:
        ask_controller = AskPanelController(
            ui_root,
            getattr(ui, "scale", None),
            panel_factory=panel_factory,
            load_selection=load_selection,
            clipboard_factory=clipboard_factory,
            post=getattr(ui, "post", None),
            web_enabled=lambda: bool(getattr(launcher, "ask_web", True)),
            voice_enabled=lambda: bool(speak_state["value"]),
            task_controller_factory=build_task_controller,
            escape_factory=lambda trigger: AskHotkey(
                trigger, ESCAPE_HOTKEY_ID, HOTKEY_MOD_NOREPEAT, ESCAPE_VK
            ),
            scope_registry=scope_registry,
            hermes_engine=hermes_engine,
            hermes_enabled=load_hermes_enabled,
        )
    ask_holder["controller"] = ask_controller
    workspace_holder: dict = {}

    def _workspace_ask_fallback(question: str, context: str) -> Optional[str]:
        pipeline = ask_controller._current_pipeline()
        asker = getattr(pipeline, "_asker", None) if pipeline is not None else None
        if asker is None:
            # No Passport connected yet: ask Minutes directly, as the
            # hardware-free Ask panel does.
            asker = workspace_holder.get("asker")
        if asker is None:
            try:
                from bridge import direct

                exe = direct.find_minutes_exe(None)
                asker = direct.MinutesAsker(exe) if exe else None
            except Exception:
                asker = None
            if asker is None:
                return None
            workspace_holder["asker"] = asker
        try:
            result = asker.ask({
                "text": context,
                "instruction": question,
                "editable": False,
                "history": [],
                "web": bool(getattr(launcher, "ask_web", True)),
            })
        except Exception:
            return None
        text = getattr(result, "text", None)
        return text if isinstance(text, str) and text.strip() else None

    def _workspace_listener_factory() -> Any:
        from bridge.guide_listen import GuideListener

        pipeline = ask_controller._current_pipeline()
        if pipeline is None:
            raise RuntimeError("no pipeline")
        return GuideListener(pipeline.transcribe_guide)

    def _workspace_task_controller_factory(*, observer: Any = None,
                                           show_panel: bool = False) -> Any:
        from bridge.task_controller import TaskController

        return TaskController(
            ui_root,
            getattr(ui, "scale", None),
            post=ask_holder["controller"]._schedule,
            load_consent=lambda: consent["value"],
            save_consent=save_live_consent,
            on_event=getattr(ask_holder["controller"], "task_event", _task_event),
            find_runtime=_task_runtime,
            workbench_factory=build_task_workbench,
            observer=observer,
            show_panel=False,
        )

    def _workspace_task_enabled() -> bool:
        if consent["value"] is False:
            return False
        try:
            return _task_runtime() is not None
        except Exception:
            return False

    def get_workspace() -> Any:
        app = workspace_holder.get("app")
        if app is not None:
            return app
        from bridge.workspace_app import WorkspaceApp
        from bridge.doc_preview import DocumentPreviewer
        from bridge.workspace_store import SqliteWorkspaceStore

        root_dir = config.app_dir() / "workspace"
        cache_dir = root_dir / "preview-cache"
        app = WorkspaceApp(
            ui_root,
            getattr(ui, "scale", None),
            post=ask_controller._schedule,
            store_factory=lambda: SqliteWorkspaceStore(root_dir),
            previewer_factory=lambda: DocumentPreviewer(cache_dir),
            task_controller_factory=_workspace_task_controller_factory,
            hermes_engine=hermes_engine,
            hermes_enabled=load_hermes_enabled,
            ask_fallback=_workspace_ask_fallback,
            listener_factory=_workspace_listener_factory,
            task_enabled=_workspace_task_enabled,
            scope_id=ask_controller.active_scope,
            on_event=_task_event,
        )
        workspace_holder["app"] = app
        attach = getattr(ask_controller, "attach_workspace", None)
        if callable(attach):
            try:
                attach(app)
            except Exception:
                pass
        return app

    def _workspace_ui(work: Callable[[], None]) -> None:
        try:
            ask_controller._schedule(work)
        except Exception:
            try:
                work()
            except Exception:
                _task_event("workspace_ui_error", 0)

    def open_workspace() -> None:
        def run() -> None:
            try:
                get_workspace().show()
            except Exception:
                _task_event("workspace_open_error", 0)

        _workspace_ui(run)

    def toggle_workspace() -> None:
        def run() -> None:
            try:
                get_workspace().toggle()
            except Exception:
                _task_event("workspace_toggle_error", 0)

        _workspace_ui(run)

    if hermes_engine is not None:
        try:
            if ask_controller._hermes_active():
                startup_scope = ask_controller.active_scope()
                hermes_engine.warm(
                    startup_scope, ask_controller._scope_persistent(startup_scope)
                )
        except Exception:
            pass
    try:
        if load_hermes_desktop():
            from bridge.hermes_target import ensure_plugin_installed

            ensure_plugin_installed()
    except Exception:
        pass
    # Discovering the Hermes gateway takes seconds; start it now so the
    # first ▼ press does not pay for it.
    try:
        if load_hermes_desktop():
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
    ask_web_enabled = True
    try:
        ask_web_enabled = bool(load_ask_web())
    except Exception:
        ask_web_enabled = True
    launcher.set_ask_web(ask_web_enabled)
    if hotkey is None and ui_root is not None:
        hotkey = AskHotkey(ask_controller.trigger)
    if hotkey is not None and ask_enabled:
        try:
            hotkey.start()
        except Exception:
            pass
    if companion_hotkey is None and ui_root is not None:
        companion_hotkey = AskHotkey(
            ask_controller.trigger_companion,
            COMPANION_HOTKEY_ID,
            HOTKEY_MOD_ALT | HOTKEY_MOD_CONTROL | HOTKEY_MOD_NOREPEAT,
            COMPANION_HOTKEY_VK,
        )
    if companion_hotkey is not None and ask_enabled:
        try:
            companion_hotkey.start()
        except Exception:
            pass
    if workspace_hotkey is None and ui_root is not None:
        workspace_hotkey = AskHotkey(
            toggle_workspace,
            WORKSPACE_HOTKEY_ID,
            HOTKEY_MOD_ALT | HOTKEY_MOD_CONTROL | HOTKEY_MOD_NOREPEAT,
            WORKSPACE_HOTKEY_VK,
        )
    if workspace_hotkey is not None:
        try:
            workspace_hotkey.start()
        except Exception:
            pass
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

    if getattr(args, "edit", False):
        problem = _edit_support_error(args)
        if problem is not None:
            args.edit = False
            pending_notice = problem
            try:
                saved = config.load()
            except Exception:
                saved = None
            if saved is not None and bool(getattr(saved, "edit", False)):
                try:
                    save_edit(False)
                except Exception as exc:
                    print(f"config_error {type(exc).__name__}", flush=True)

    def current_args() -> Any:
        current = reload_args() if reload_args is not None else args
        if getattr(current, "edit", False):
            problem = _edit_support_error(current)
            if problem is not None:
                current.edit = False
                notify(problem)
        return current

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
        return HomeView(
            state=launcher.state,
            title=launcher.status,
            detail=launcher.detail,
            can_retry=launcher.needs_retry,
            can_recover=launcher.can_retry_last,
            start_at_signin=sign_in.enabled() if sign_in.available() else None,
            breakdown=breakdown,
        )

    def refresh() -> None:
        icon = icon_ref.get("icon")
        if icon is not None:
            try:
                icon.title = launcher.status
                icon.icon = create_icon_image(pil_module, launcher.icon_colour)
                icon.update_menu()
            except Exception:
                pass
        ui.post(lambda: ui.status_changed(home_view()))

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
        ui.post(lambda: ui.show_setup(on_paired, on_setup_closed))

    actions = HomeActions(
        set_up=open_setup,
        retry=lambda: _in_thread(launcher.retry, "retry"),
        recover=launcher.retry_last_dictation,
        set_start_at_signin=set_start_at_signin,
    )

    def open_home() -> None:
        ui.post(lambda: ui.show_home(home_view(), actions))

    def switch_mode(mode: str) -> None:
        try:
            save_mode(mode)
        except OSError as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
        _in_thread(lambda: launcher.switch_mode(mode), "mode")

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

    def toggle_edit() -> None:
        enabled = not launcher.edit
        if enabled:
            target = getattr(launcher, "_args", None)
            if target is None:
                target = current_args()
            problem = _edit_support_error(target)
            if problem is not None:
                launcher.set_edit(False)
                notify(problem)
                return
        try:
            save_edit(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled:
                notify("Could not save the voice edit setting. Voice edit stays off.")
                return
            launcher.set_edit(False)
            notify("Voice edit is off for this session. Restart restores the saved setting.")
            return
        launcher.set_edit(enabled)
        if enabled:
            notify(
                "Minutes sends selected text, your spoken instruction and saved "
                "Custom Words to DeepSeek for voice edits."
            )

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
            if hotkey is not None:
                try:
                    hotkey.stop()
                except Exception:
                    pass
            notify("Ask is off for this session. Restart restores the saved setting.")
            return
        launcher.set_ask(enabled)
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

    def toggle_ask_web() -> None:
        enabled = not launcher.ask_web
        try:
            save_ask_web(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled:
                notify(
                    "Could not save the web search setting. Web search stays off."
                )
                return
            launcher.set_ask_web(False)
            notify(
                "Web search is off for this session. Restart restores the saved setting."
            )
            return
        launcher.set_ask_web(enabled)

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

    def toggle_hermes() -> None:
        try:
            current = bool(load_hermes_enabled())
        except Exception:
            current = False
        enabled = not current
        engine = hermes_engine
        if enabled:
            available = False
            if engine is not None:
                try:
                    engine.set_enabled(True)
                    available = bool(engine.available())
                    if not available:
                        engine.set_enabled(False)
                except Exception:
                    available = False
            if not available:
                notify("The Hermes memory engine is not available on this computer.")
                return
        try:
            save_hermes_enabled(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            if enabled and engine is not None:
                try:
                    engine.set_enabled(False)
                except Exception:
                    pass
            notify("Could not save the Hermes setting.")
            return
        if not enabled and engine is not None:
            try:
                engine.set_enabled(False)
            except Exception:
                pass
        if enabled and engine is not None:
            scope_id = _active_scope_id()
            persistent = True
            scope_persistent = getattr(ask_controller, "_scope_persistent", None)
            if callable(scope_persistent):
                try:
                    persistent = bool(scope_persistent(scope_id))
                except Exception:
                    persistent = True
            try:
                engine.warm(scope_id, persistent)
            except Exception:
                pass

    def toggle_hermes_desktop() -> None:
        try:
            current = bool(load_hermes_desktop())
        except Exception:
            current = False
        enabled = not current
        try:
            save_hermes_desktop(enabled)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
            notify("Could not save the Hermes Desktop setting.")
            return
        if enabled:
            try:
                from bridge.hermes_target import ensure_plugin_installed

                ensure_plugin_installed()
            except Exception as exc:
                print(f"config_error {type(exc).__name__}", flush=True)
                try:
                    save_hermes_desktop(False)
                except Exception:
                    pass
                notify("Could not install Passport Voice in Hermes Desktop.")
                return
            notify("Passport Voice is ready. Turn it on in Hermes Desktop plugins.")
            warm_desktop = getattr(ask_controller, "desktop_gateway", None)
            if callable(warm_desktop):
                try:
                    warm_desktop()
                except Exception:
                    pass
        else:
            closer = getattr(ask_controller, "_close_desktop_gateway", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass

    def set_scope(scope_id: str) -> None:
        setter = getattr(ask_controller, "set_scope", None)
        if callable(setter):
            try:
                setter(scope_id)
            except Exception:
                pass
        try:
            save_active_scope(scope_id)
        except Exception as exc:
            print(f"config_error {type(exc).__name__}", flush=True)

    def _active_scope_id() -> str:
        getter = getattr(ask_controller, "active_scope", None)
        if callable(getter):
            try:
                value = getter()
                if isinstance(value, str) and value:
                    return value
            except Exception:
                pass
        return "personal"

    def toggle_off_record() -> None:
        if _active_scope_id() == "temporary":
            set_scope("personal")
        else:
            set_scope("temporary")
        rebuild_menu()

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
                checked=lambda _, a=app: default_skills_state.get(a, "") not in names
                or default_skills_state.get(a, "") == "",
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
                    configured,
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
            item("Open workspace", lambda *_: open_workspace()),
            item("Polish dictation with AI", lambda *_: toggle_polish(),
                 checked=lambda _: launcher.polish,
                 visible=lambda _: launcher.mode == "direct"),
            item("Edit selected text by voice", lambda *_: toggle_edit(),
                 checked=lambda _: launcher.edit,
                 visible=lambda _: launcher.mode == "direct"),
            item("Remember spelling",
                 lambda *_: _in_thread(remember_spelling, "remember")),
            item("Recover last dictation", lambda *_: launcher.retry_last_dictation(),
                 visible=lambda _: launcher.can_retry_last),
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
                    item("Ask can search the web", lambda *_: toggle_ask_web(),
                         checked=lambda _: launcher.ask_web,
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
                    item("Use Hermes memory",
                         lambda *_: toggle_hermes(),
                         checked=lambda _: bool(load_hermes_enabled())),
                    item("Talk to Hermes Desktop",
                         lambda *_: toggle_hermes_desktop(),
                         checked=lambda _: bool(load_hermes_desktop())),
                    item("Off the record (don't remember)",
                         lambda *_: toggle_off_record(),
                         checked=lambda _: _active_scope_id() == "temporary"),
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
    icon.run_detached()
    if pending_notice is not None:
        notify(pending_notice)
    if first_run:
        open_setup()
    else:
        launcher.start(args)
    try:
        ui.run()
    finally:
        if hotkey is not None:
            try:
                hotkey.stop()
            except Exception:
                pass
        if companion_hotkey is not None:
            try:
                companion_hotkey.stop()
            except Exception:
                pass
        if workspace_hotkey is not None:
            try:
                workspace_hotkey.stop()
            except Exception:
                pass
        workspace_app = workspace_holder.get("app")
        if workspace_app is not None:
            try:
                workspace_app.close()
            except Exception:
                pass
        try:
            ask_controller.close()
        except Exception:
            pass
        icon.stop()
        tracker.stop()
        launcher.stop()
    return 0


def main(argv: Optional[List[str]] = None, *, bridge_cli: Any = cli) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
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
    instance = single_instance.claim()
    if instance is not None and not instance.first:
        instance.ask_first_to_show()
        return 0
    from bridge import engine

    sys.stdout = sys.stderr = _TimestampedLog(log_path())
    # A start line without a matching exit line means the process was killed.
    print(f"tray_start {os.getpid()}", flush=True)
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
    code = 1
    try:
        scope_registry = None
        try:
            from bridge.scope import ScopeRegistry

            scope_registry = ScopeRegistry()
        except Exception as exc:
            print(f"scope_error {type(exc).__name__}", flush=True)
        hermes_engine = None
        try:
            from bridge.hermes_engine import HermesConfig, HermesEngine

            hermes_engine = HermesEngine(
                HermesConfig(enabled=load_hermes_enabled())
            )
        except Exception as exc:
            print(f"hermes_error {type(exc).__name__}", flush=True)
        code = run_tray(
            args,
            reload_args=lambda: parse_tray_args(bridge_cli, routed),
            bridge_cli=bridge_cli,
            instance=instance,
            first_run=needs_setup(),
            scope_registry=scope_registry,
            hermes_engine=hermes_engine,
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
    sys.exit(main())
