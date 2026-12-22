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
# A voice edit runs the same two timed stages as dictation: the spoken command
# is transcribed locally, then Hermes applies it to the selection.
_FIRST_STAGES = ("transcribing", "edit_transcribing")
# A ▼ request goes to Hermes, which decides whether it edits, answers or starts a task.
_SECOND_STAGES = ("polishing", "applying", "thinking")
_ACTIVE_PHASES = _RECORDING_PHASES + _FIRST_STAGES + _SECOND_STAGES
_TERMINAL_PHASES = ("typed", "failed", "edited", "edit_failed")
OUTCOMES = frozenset((
    "waiting",
    "empty", "polished", "skipped", "timeout", "fallback", "off",
    "updated", "answered", "copied", "select_text", "error",
    "hermes_offline", "hermes_failed", "no_speech",
))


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
        self._waits_for = 0  # the job in line behind another one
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
            elif phase in _FIRST_STAGES:
                if not self._transcription_frozen and self._transcription_started is not None:
                    transcription_s = self._elapsed(self._transcription_started, now)
                polishing_s = 0.0
                total_s = transcription_s
            elif phase in _SECOND_STAGES:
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
                outcome=(
                    self._outcome
                    if phase in _TERMINAL_PHASES or phase == "idle"
                    else "waiting"
                    if phase in _FIRST_STAGES and self._waits_for == self._job_id
                    else ""
                ),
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
            if handoff:
                # Keep the same job active until the worker begins transcription.
                self._phase = (
                    "transcribing" if self._phase == "recording" else "edit_transcribing"
                )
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

    def _handed_off(self) -> Optional[int]:
        """The job whose recording just ended and whose transcription hasn't begun."""

        with self._lock:
            waiting = self._phase in _FIRST_STAGES and self._transcription_started is None
            return self._job_id if waiting else None

    def _wait_in_line(self, job_id: int) -> None:
        with self._lock:
            self._waits_for = job_id

    def _superseded(self, job_id: int) -> bool:
        """Whether a newer job took over the display."""

        with self._lock:
            return self._job_id > job_id

    def _begin_transcription(self, edit: bool = False, job_id: Optional[int] = None) -> int:
        """Start the first timed stage, adopting the handed-off recording job.

        ``job_id`` is a job that had to wait. If a newer one shows by now, it stays.
        """

        phase = "edit_transcribing" if edit else "transcribing"
        recording = "recording_edit" if edit else "recording"
        with self._lock:
            if job_id is not None and self._job_id > job_id:
                return job_id
            handed_off = self._job_id > 0 and (
                self._phase == recording
                or (self._phase == phase and self._transcription_started is None)
            )
            if not handed_off:
                self._next_job_id += 1
                self._job_id = self._next_job_id
            self._start_first_stage_locked(phase)
            return self._job_id

    def _start_first_stage_locked(self, phase: str) -> None:
        self._phase = phase
        self._waits_for = 0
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
        return self._enter_second_stage(job_id, "transcribing", "polishing")

    def _enter_applying(self, job_id: int) -> bool:
        return self._enter_second_stage(job_id, "edit_transcribing", "applying")

    def _enter_thinking(self, job_id: int) -> bool:
        return self._enter_second_stage(job_id, "edit_transcribing", "thinking")

    def _enter_second_stage(self, job_id: int, current: str, target: str) -> bool:
        with self._lock:
            if self._job_id != job_id or self._phase != current:
                return False
            now = self._clock()
            if not self._transcription_frozen and self._transcription_started is not None:
                self._transcription_s = self._elapsed(self._transcription_started, now)
            self._transcription_frozen = True
            self._transcription_started = None
            self._phase = target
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
            raise ValueError("phase must be a terminal phase")
        if outcome not in OUTCOMES and outcome != "":
            raise ValueError("unsupported outcome")
        with self._lock:
            if self._job_id != job_id:
                return
            now = self._clock()
            if self._phase in _SECOND_STAGES:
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
    "OUTCOMES",
    "ProgressSnapshot",
    "SKIP_AFTER_SECONDS",
]
