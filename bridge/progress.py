"""Thread-safe progress and skip state for one direct dictation session.

Recording capture is timed separately and is never counted in the final
transcription or polishing timers.  Transcription timing starts only when final
transcription begins (after the button is released), freezes the transcription
duration when polishing starts, and keeps the final snapshot available until
the next job starts.  All wall-clock math uses a monotonic clock supplied at
construction (``time.monotonic`` by default); timestamps from callers are
never trusted.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, NamedTuple, Optional

SKIP_AFTER_SECONDS = 5.0

_RECORDING_PHASES = ("recording", "recording_edit")
_ACTIVE_PHASES = ("recording", "recording_edit", "transcribing", "polishing")
_TERMINAL_PHASES = ("typed", "failed")
_OUTCOMES = ("empty", "polished", "skipped", "timeout", "fallback", "off")


class ProgressSnapshot(NamedTuple):
    """Immutable view of the current or most recent dictation job."""

    phase: str
    job_id: int
    transcription_s: float
    polishing_s: float
    total_s: float
    outcome: str
    can_skip: bool


# Convenient alias for callers that prefer the full name.
DictationProgressSnapshot = ProgressSnapshot


class DictationProgress:
    """Shared, thread-safe progress state for the dictation overlay.

    Public contract:
      * ``snapshot()`` returns an immutable :class:`ProgressSnapshot`.
      * ``use_original(job_id)`` accepts at most once per polishing job, and
        only after five seconds of polishing.
      * ``reset()`` clears the visible snapshot while keeping job ids unique.
    """

    def __init__(
        self,
        clock: Optional[Callable[[], float]] = None,
        skip_after: float = SKIP_AFTER_SECONDS,
    ) -> None:
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        if isinstance(skip_after, bool) or not isinstance(skip_after, (int, float)):
            raise ValueError("skip_after must be numeric")
        threshold = float(skip_after)
        if threshold < 0.0:
            raise ValueError("skip_after must be non-negative")
        self._clock = clock if clock is not None else time.monotonic
        self._skip_after = threshold
        self._lock = threading.Lock()
        # Job ids are never reused, even across reset(), so a stale click from
        # an earlier job can never match a newer job.
        self._next_job_id = 0
        self._job_id = 0
        self._phase = "idle"
        self._outcome = ""
        self._transcription_s = 0.0
        self._polishing_s = 0.0
        self._total_s = 0.0
        self._recording_started: Optional[float] = None
        self._transcription_started: Optional[float] = None
        self._polishing_started: Optional[float] = None
        self._transcription_frozen = False
        self._skip_requested = False
        self._skip_closed = False
        self._skip_event = threading.Event()

    # ------------------------------------------------------------------
    # Public contract
    # ------------------------------------------------------------------
    def snapshot(self) -> ProgressSnapshot:
        with self._lock:
            now = self._clock()
            phase = self._phase
            transcription_s = self._transcription_s
            polishing_s = self._polishing_s
            total_s = self._total_s
            if phase in _RECORDING_PHASES:
                if self._recording_started is not None:
                    total_s = self._elapsed(self._recording_started, now)
                transcription_s = 0.0
                polishing_s = 0.0
            elif phase == "transcribing":
                if not self._transcription_frozen and self._transcription_started is not None:
                    transcription_s = self._elapsed(self._transcription_started, now)
                polishing_s = 0.0
                total_s = transcription_s
            elif phase == "polishing":
                if self._polishing_started is not None:
                    polishing_s = self._elapsed(self._polishing_started, now)
                total_s = transcription_s + polishing_s
            elif phase in _TERMINAL_PHASES:
                total_s = transcription_s + polishing_s
            else:
                transcription_s = 0.0
                polishing_s = 0.0
                total_s = 0.0
            can_skip = (
                phase == "polishing"
                and not self._skip_requested
                and not self._skip_closed
                and polishing_s >= self._skip_after
            )
            return ProgressSnapshot(
                phase=phase,
                job_id=int(self._job_id),
                transcription_s=float(transcription_s),
                polishing_s=float(polishing_s),
                total_s=float(total_s),
                outcome=self._outcome if phase in _TERMINAL_PHASES or phase == "idle" else "",
                can_skip=bool(can_skip),
            )

    def use_original(self, job_id: int) -> bool:
        """Request the exact original text for ``job_id`` during polishing.

        Valid only for the current job, while it is polishing, after the skip
        delay has elapsed, and at most once per job.  A successful call wakes
        the waiting pipeline immediately.
        """

        if isinstance(job_id, bool) or not isinstance(job_id, int):
            return False
        with self._lock:
            if self._phase != "polishing":
                return False
            if self._job_id != job_id:
                return False
            if self._skip_requested or self._skip_closed:
                return False
            if self._polishing_started is None:
                return False
            now = self._clock()
            if self._elapsed(self._polishing_started, now) < self._skip_after:
                return False
            self._skip_requested = True
            self._skip_event.set()
            return True

    def reset(self) -> None:
        """Clear the visible state; in-flight job ids stay stale."""

        with self._lock:
            self._clear_locked()

    # ------------------------------------------------------------------
    # Pipeline-internal transitions (not part of the display contract)
    # ------------------------------------------------------------------
    def _begin_recording(self, edit: bool = False) -> int:
        with self._lock:
            self._next_job_id += 1
            self._job_id = self._next_job_id
            self._phase = "recording_edit" if edit else "recording"
            self._outcome = ""
            self._transcription_s = 0.0
            self._polishing_s = 0.0
            self._total_s = 0.0
            now = self._clock()
            self._recording_started = now
            self._transcription_started = None
            self._polishing_started = None
            self._transcription_frozen = False
            self._skip_requested = False
            self._skip_closed = False
            self._skip_event = threading.Event()
            return self._job_id

    def _end_recording(
        self, job_id: Optional[int] = None, *, handoff: bool = False
    ) -> bool:
        with self._lock:
            if self._phase not in _RECORDING_PHASES:
                return False
            if job_id is not None and self._job_id != job_id:
                return False
            now = self._clock()
            if self._recording_started is not None:
                self._total_s = self._elapsed(self._recording_started, now)
            self._recording_started = None
            if handoff and self._phase == "recording":
                # Keep the same job active until the worker begins transcription.
                self._phase = "transcribing"
                self._outcome = ""
                self._transcription_s = 0.0
                self._polishing_s = 0.0
                self._total_s = 0.0
                self._transcription_started = None
                self._polishing_started = None
                self._transcription_frozen = False
                self._skip_requested = False
                self._skip_closed = False
                self._skip_event = threading.Event()
                return True
            self._clear_locked()
            return True

    _stop_recording = _end_recording

    def _begin_transcription(self) -> int:
        with self._lock:
            if self._phase in _RECORDING_PHASES and self._job_id > 0:
                self._recording_started = None
                self._finish_recording_handoff_locked()
                return self._job_id
            if (
                self._phase == "transcribing"
                and self._job_id > 0
                and self._transcription_started is None
            ):
                self._finish_recording_handoff_locked()
                return self._job_id
            self._next_job_id += 1
            self._job_id = self._next_job_id
            self._phase = "transcribing"
            self._outcome = ""
            self._transcription_s = 0.0
            self._polishing_s = 0.0
            self._total_s = 0.0
            now = self._clock()
            self._recording_started = None
            self._transcription_started = now
            self._polishing_started = None
            self._transcription_frozen = False
            self._skip_requested = False
            self._skip_closed = False
            self._skip_event = threading.Event()
            return self._job_id

    def _finish_recording_handoff_locked(self) -> None:
        self._phase = "transcribing"
        self._outcome = ""
        self._transcription_s = 0.0
        self._polishing_s = 0.0
        self._total_s = 0.0
        self._recording_started = None
        self._transcription_started = self._clock()
        self._polishing_started = None
        self._transcription_frozen = False
        self._skip_requested = False
        self._skip_closed = False
        self._skip_event = threading.Event()

    def _skip_event_for(self, job_id: int) -> Optional[threading.Event]:
        with self._lock:
            if self._job_id != job_id:
                return None
            return self._skip_event

    def _enter_polishing(self, job_id: int) -> bool:
        with self._lock:
            if self._job_id != job_id or self._phase != "transcribing":
                return False
            now = self._clock()
            if not self._transcription_frozen and self._transcription_started is not None:
                self._transcription_s = self._elapsed(self._transcription_started, now)
            self._transcription_frozen = True
            self._transcription_started = None
            self._phase = "polishing"
            self._outcome = ""
            self._recording_started = None
            self._polishing_s = 0.0
            self._polishing_started = now
            return True

    def _close_skip(self, job_id: int) -> bool:
        """Stop accepting skip clicks for this job; return pending request."""

        with self._lock:
            if self._job_id != job_id:
                return False
            self._skip_closed = True
            return self._skip_requested

    def _finish(self, job_id: int, phase: str, outcome: str) -> None:
        if phase not in _TERMINAL_PHASES:
            raise ValueError("phase must be typed or failed")
        if outcome not in _OUTCOMES and outcome != "":
            raise ValueError("unsupported outcome")
        with self._lock:
            if self._job_id != job_id:
                return
            now = self._clock()
            if self._phase == "polishing":
                if self._polishing_started is not None:
                    self._polishing_s = self._elapsed(self._polishing_started, now)
                self._polishing_started = None
                self._transcription_frozen = True
                self._transcription_started = None
            elif self._phase in _RECORDING_PHASES:
                self._recording_started = None
                self._transcription_frozen = True
                self._transcription_started = None
                self._polishing_started = None
                self._transcription_s = 0.0
                self._polishing_s = 0.0
            else:
                if not self._transcription_frozen and self._transcription_started is not None:
                    self._transcription_s = self._elapsed(self._transcription_started, now)
                self._transcription_frozen = True
                self._transcription_started = None
                self._polishing_started = None
                self._polishing_s = 0.0
            self._recording_started = None
            self._total_s = self._transcription_s + self._polishing_s
            self._phase = phase
            self._outcome = outcome
            self._skip_closed = True
            self._skip_event.clear()

    def _cancel(self, job_id: Optional[int] = None) -> None:
        with self._lock:
            if job_id is not None and self._job_id != job_id:
                return
            self._clear_locked()

    def _cancel_active(self) -> bool:
        """Clear live progress only while a job is active; keep completed state."""

        with self._lock:
            if self._phase not in _ACTIVE_PHASES:
                return False
            self._clear_locked()
            return True

    @staticmethod
    def _elapsed(started: float, now: float) -> float:
        elapsed = float(now) - float(started)
        return elapsed if elapsed > 0.0 else 0.0

    def _clear_locked(self) -> None:
        if self._phase in _ACTIVE_PHASES:
            self._skip_event.set()
        self._job_id = 0
        self._phase = "idle"
        self._outcome = ""
        self._transcription_s = 0.0
        self._polishing_s = 0.0
        self._total_s = 0.0
        self._recording_started = None
        self._transcription_started = None
        self._polishing_started = None
        self._transcription_frozen = False
        self._skip_requested = False
        self._skip_closed = False
        self._skip_event = threading.Event()


__all__ = [
    "DictationProgress",
    "DictationProgressSnapshot",
    "ProgressSnapshot",
    "SKIP_AFTER_SECONDS",
]
