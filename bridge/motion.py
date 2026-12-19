"""Motion primitives shared by the orb and the task panel: springs and a frame clock."""

from __future__ import annotations

import ctypes
import math
import sys
import time
from typing import Any, Callable, Optional, Tuple

MOVE = 0.34
FADE = 0.20
QUICK = 0.14
SWAP = 0.08  # wait this long before new text shows where old text leaves

ACTIVE_FPS = 60
IDLE_FPS = 30


class Spring:
    """Critically damped value. Retargeting keeps its speed, so it never jumps."""

    __slots__ = ("_start", "_speed", "_since", "_omega", "target")

    def __init__(self, value: float) -> None:
        self._start = float(value)
        self._speed = 0.0
        self._since = 0.0
        self._omega = 1.0
        self.target = float(value)

    def _state(self, now: float) -> Tuple[float, float]:
        elapsed = max(0.0, now - self._since)
        offset = self._start - self.target
        push = self._speed + self._omega * offset
        decay = math.exp(-self._omega * elapsed)
        return (
            self.target + (offset + push * elapsed) * decay,
            (self._speed - self._omega * push * elapsed) * decay,
        )

    def at(self, now: float) -> float:
        return self._state(now)[0]

    def to(
        self, target: float, now: float, response: float = MOVE, delay: float = 0.0
    ) -> None:
        if float(target) == self.target:
            return
        self._start, self._speed = self._state(now)
        self._since = now + delay
        self._omega = 2.0 * math.pi / max(0.01, response)
        self.target = float(target)

    def jump(self, value: float) -> None:
        self._start = self.target = float(value)
        self._speed = 0.0

    def settled(self, now: float, within: float) -> bool:
        if self._start == self.target and self._speed == 0.0:
            return True
        value, speed = self._state(now)
        return abs(value - self.target) < within and abs(speed) < within * 20.0


def _fine_timer(on: bool) -> None:
    """Tk timers follow the 15.6 ms system tick. 1 ms lets frames reach 60 fps."""
    if sys.platform != "win32":
        return
    try:
        winmm = ctypes.windll.winmm
        (winmm.timeBeginPeriod if on else winmm.timeEndPeriod)(1)
    except Exception:
        pass


class Ticker:
    """One frame loop per window. ``step(now)`` returns the next fps, or 0 to stop."""

    def __init__(
        self,
        root: Any,
        step: Callable[[float], int],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._root = root
        self._step = step
        self._clock = clock
        self._after: Optional[str] = None
        self._fine = False

    @property
    def running(self) -> bool:
        return self._after is not None

    def wake(self) -> None:
        self._cancel()
        self._tick()

    def stop(self) -> None:
        self._cancel()
        self._set_fine(False)

    def _cancel(self) -> None:
        if self._after is None:
            return
        try:
            self._root.after_cancel(self._after)
        except Exception:
            pass
        self._after = None

    def _set_fine(self, on: bool) -> None:
        if on != self._fine:
            self._fine = on
            _fine_timer(on)

    def _tick(self) -> None:
        self._after = None
        started = self._clock()
        fps = self._step(started)
        if fps <= 0:
            self._set_fine(False)
            return
        self._set_fine(fps >= ACTIVE_FPS)
        spent = self._clock() - started
        delay = max(1, int((1.0 / fps - spent) * 1000.0))
        try:
            self._after = self._root.after(delay, self._tick)
        except Exception:
            self._after = None
            self._set_fine(False)
