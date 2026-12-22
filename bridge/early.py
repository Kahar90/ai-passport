"""Listens for the keys before the rest of Passport is loaded.

Loading Passport takes a few tenths of a second and the keys need a few hundredths, so this
runs first and imports little: no typing, pathlib or dataclasses. What the user does meanwhile
waits in line. A dictation is recorded as soon as the microphone is ready, and typed once the
rest is there.
"""

from __future__ import annotations

import sys
import threading
import time

from . import raw_config, single_instance
from .controls import NO_DICTATION_KEY
from .keyboard import Keyboard, foreground

# Loaded at once beside the rest, because most of its time goes to Windows and not to Python.
# Only whole packages of others belong here: two threads that enter modules which import each
# other at different ends can see a half loaded one.
BESIDE = ("sounddevice",)
LOAD_SECONDS = 20.0


class Line:
    """Takes what the keys ask for, and passes it on in order once somebody can do it."""

    def __init__(self) -> None:
        self._real = None
        self._waiting: list = []
        self._lock = threading.Lock()

    def _do(self, name: str, *args) -> None:
        with self._lock:
            if self._real is None:
                self._waiting.append((name, args))
                return
        getattr(self._real, name)(*args)

    def give_to(self, real) -> None:
        with self._lock:
            for name, args in self._waiting:
                getattr(real, name)(*args)
            self._waiting.clear()
            self._real = real

    def heard(self) -> bool:
        return self._real is not None and self._real.heard()

    def arm(self) -> None:
        self._do("arm")

    def disarm(self) -> None:
        self._do("disarm")

    def dictate(self) -> None:
        # The words belong to the window that is in front now, however long loading takes.
        self._do("dictate", foreground())

    def look(self) -> None:
        self._do("look")

    def open_box(self) -> None:
        self._do("open_box")

    def speak(self) -> None:
        self._do("speak")

    def finish(self) -> None:
        self._do("finish")

    def cancel(self) -> None:
        self._do("cancel")


class Early:
    """The one running Passport, with keys that already listen."""

    def __init__(self, instance) -> None:
        _enable_sharp_text()
        raw = raw_config.read()
        self.instance = instance
        self.dictation = raw_config.dictation_key(raw)
        self.ask = raw_config.ask_on(raw)
        self.line = Line()
        spoken = raw_config.types_directly(raw) and self.dictation != NO_DICTATION_KEY
        self.keyboard = Keyboard(
            self.line, dictation=self.dictation if spoken else None, ask=self.ask)
        self.keyboard.start()
        self.listening_at = time.time()
        self.voice = None
        self._parts: dict = {}
        self._connected = threading.Event()
        for name in BESIDE:
            threading.Thread(target=_load, args=(name,), name=f"load-{name}", daemon=True).start()
        self._voice_thread = threading.Thread(target=self._open_voice, name="load-voice", daemon=True)
        self._voice_thread.start()

    def _open_voice(self) -> None:
        """Do what the keys ask for. Who gets the words is known later, in connect()."""
        from .pc_voice import PcVoice

        voice = PcVoice(
            look=self._later("look"), open_box=self._later("open_box"),
            notify=self._later("notify"), starting=self._later("starting"),
            mic_found=self._later("mic_found"),
            coming=lambda: not self._connected.is_set() or self._parts["coming"](),
        )
        voice.look_seconds = LOAD_SECONDS
        self.voice = voice
        self.line.give_to(voice)

    def _later(self, name: str):
        def call(*args):
            self._connected.wait(LOAD_SECONDS)
            return self._parts[name](*args)

        return call

    def connect(self, **parts):
        """Passport is loaded: ``parts`` are the callbacks of PcVoice, which comes back."""
        from .pc_voice import LOOK_SECONDS, PcVoice

        self._voice_thread.join()
        self._parts.update(parts)
        self._connected.set()
        if self.voice is None:
            self.voice = PcVoice(**parts)
            self.line.give_to(self.voice)
        self.voice.look_seconds = LOOK_SECONDS
        return self.voice

    def keys_ms(self) -> int:
        """How long the keys took, from the start of this process."""
        return _since_launch(self.listening_at)


def _enable_sharp_text() -> None:
    """Windows takes this only before the first window, and the keys have a hidden one."""
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def _load(name: str) -> None:
    try:
        __import__(name)
    except Exception:
        pass  # whoever needs it says what is missing


def begin(argv: list) -> "Early | None":
    """Start listening, for a plain start of the app. None when somebody else has to decide."""

    if argv or sys.platform != "win32":
        return None
    instance = single_instance.claim()
    if instance is None:
        return None
    if not instance.first:
        instance.ask_first_to_show()
        raise SystemExit(0)
    try:
        return Early(instance)
    except Exception:
        instance.close()  # Passport starts the slow way, and claims it again
        return None


def _since_launch(at: float) -> int:
    """Milliseconds from the start of this process to that moment."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    times = [wintypes.FILETIME() for _ in range(4)]
    kernel32.GetProcessTimes(kernel32.GetCurrentProcess(), *map(ctypes.byref, times))
    born = (times[0].dwHighDateTime << 32 | times[0].dwLowDateTime) / 1e7 - 11644473600
    return round((at - born) * 1000)


__all__ = ["Early", "Line", "begin"]
