"""Dependency-free Windows-side receiver session state machine.

The receiver owns ordered playback and the single held shortcut. It is driven
with explicit timestamps so behaviour is fully deterministic and testable
without a clock, hardware, or audio device.

Responsibilities mapped from PROTOCOL.md:

* ignore stale sessions and duplicate START/AUDIO/END
* stream AUDIO to the sink in strict sequence order
* request gaps immediately (including a missing tail at END) and retry them
* keep a bounded reorder buffer (bounded jitter)
* complete (send DONE) only when frames ``0..total-1`` are contiguous
* resend DONE when a completed END is repeated
* abort a stalled stream and release the key on timeout or link loss
* release the held shortcut exactly once per session
"""

from __future__ import annotations

import enum
from typing import Dict, Optional, Protocol, Set

from .protocol import (
    Packet,
    decode_packet,
    TYPE_START,
    TYPE_AUDIO,
    TYPE_END,
    TYPE_CANCEL,
    TYPE_RESEND,
    TYPE_DONE,
    TYPE_EDIT_START,
    TASK_STOPPED,
    DictationStatus,
    status_packet,
)


class AudioSink(Protocol):
    """Ordered audio destination (the virtual cable writer)."""

    def write(self, payload: bytes) -> None: ...

    def flush(self) -> None: ...


class Control(Protocol):
    """Shortcut hold plus the outbound control channel to the device."""

    def press(self) -> None: ...

    def release(self) -> None: ...

    def send(self, packet: Packet) -> None: ...


class State(enum.Enum):
    IDLE = "idle"
    ACTIVE = "active"


class Receiver:
    """Consume device packets and drive the sink and held shortcut."""

    def __init__(
        self,
        audio: AudioSink,
        control: Control,
        *,
        retry_interval: float = 0.25,
        stall_timeout: float = 5.0,
        finish_timeout: float = 5.0,
        max_buffer_frames: int = 64,
    ) -> None:
        if retry_interval <= 0:
            raise ValueError("retry_interval must be positive")
        if stall_timeout <= 0:
            raise ValueError("stall_timeout must be positive")
        if finish_timeout <= 0:
            raise ValueError("finish_timeout must be positive")
        if max_buffer_frames < 1:
            raise ValueError("max_buffer_frames must be >= 1")
        self._audio = audio
        self._control = control
        self._retry_interval = float(retry_interval)
        self._stall_timeout = float(stall_timeout)
        self._finish_timeout = float(finish_timeout)
        self._max_buffer = int(max_buffer_frames)

        self.state = State.IDLE
        self._session: Optional[int] = None
        self._last_session: Optional[int] = None
        self._last_completed: Optional[int] = None
        self._last_completed_total: Optional[int] = None
        self._reset_fields()

    def _reset_fields(self) -> None:
        self._expected = 0
        self._frames: Dict[int, bytes] = {}
        self._total: Optional[int] = None
        self._ended = False
        self._last_progress = 0.0
        self._end_deadline: Optional[float] = None
        self._highest_seen = -1
        self._requested: Dict[int, float] = {}
        self._pressed = False
        self._released = False
        self._edit = False

    @property
    def is_active(self) -> bool:
        return self.state is State.ACTIVE

    @property
    def session(self) -> Optional[int]:
        return self._session

    def receive(self, packet: Packet, now: float) -> None:
        """Handle a single decoded packet received from the device."""

        if self.state is State.IDLE:
            self._receive_idle(packet, now)
            return
        if packet.session != self._session:
            return
        if packet.type == TYPE_AUDIO:
            self._on_audio(packet, now)
        elif packet.type == TYPE_END:
            self._on_end(packet, now)
        elif packet.type == TYPE_CANCEL:
            self._abort(now, send_cancel=False)
        elif packet.type in (TYPE_START, TYPE_EDIT_START):
            return
        else:
            return

    def feed(self, data: bytes, now: float) -> bool:
        """Decode and handle raw characteristic bytes.

        Returns ``True`` when the frame was well formed and dispatched,
        ``False`` when it was rejected as malformed. Corrupted frames are
        dropped without disturbing an active session.
        """

        try:
            packet = decode_packet(data)
        except ValueError:
            return False
        self.receive(packet, now)
        return True

    def _receive_idle(self, packet: Packet, now: float) -> None:
        if packet.type in (TYPE_START, TYPE_EDIT_START):
            if packet.session == self._last_session:
                return
            self._begin(packet.session, now, edit=packet.type == TYPE_EDIT_START)
            return
        if (
            packet.type == TYPE_END
            and self._last_completed is not None
            and packet.session == self._last_completed
            and packet.sequence == self._last_completed_total
        ):
            self._control.send(Packet(TYPE_DONE, packet.session, packet.sequence))

    @staticmethod
    def _is_overlap(exc: BaseException) -> bool:
        return getattr(exc, "overlap", False) is True or type(exc).__name__ == "OverlapError"

    def _reject_overlap(self, session: int) -> None:
        """Discard only a press that arrived while the pipeline was busy.

        The active job keeps its epoch, validator, and status session. The
        device gets CANCEL for the rejected session so it stops recording, and
        that session is remembered so the duplicate START/EDIT_START the
        firmware sends for the same press is ignored.
        """

        try:
            self._control.send(Packet(TYPE_CANCEL, session, 0))
        except Exception:
            pass
        self._go_idle()
        self._last_session = session

    def _begin(self, session: int, now: float, *, edit: bool = False) -> None:
        press_edit = getattr(self._control, "press_edit", None)
        if edit and press_edit is None:
            # Edits are direct-mode only. Never let an edit turn into dictation
            # (in cable mode that would hold the shortcut and send audio).
            return
        previous_last = self._last_session
        self.state = State.ACTIVE
        self._session = session
        self._last_session = session
        self._reset_fields()
        self._edit = edit
        self._last_progress = now
        try:
            if edit:
                started = press_edit()
                if started is False:
                    self._go_idle()
                    self._last_session = previous_last
                    return
                self._pressed = True
            else:
                self._press()
        except Exception as exc:
            if self._is_overlap(exc):
                self._reject_overlap(session)
                return
            if getattr(exc, "task_stop", False) is True:
                # The press stopped a task: the device stops recording and says so.
                self._reject_overlap(session)
                try:
                    self._control.send(
                        status_packet(session, DictationStatus.TASK_ENDED(TASK_STOPPED))
                    )
                except Exception:
                    pass
                return
            self._cleanup_failed_begin()
            self._last_session = previous_last
            raise
        except BaseException:
            self._cleanup_failed_begin()
            self._last_session = previous_last
            raise

    def _cleanup_failed_begin(self) -> None:
        session = self._session
        self._frames.clear()
        self._requested.clear()
        if session is not None:
            try:
                self._control.send(Packet(TYPE_CANCEL, session, 0))
            except Exception:
                pass
        try:
            self._abort_audio_safely()
        except Exception:
            pass
        try:
            self._release(aborted=True)
        except Exception:
            pass
        self._go_idle()

    def _on_audio(self, packet: Packet, now: float) -> None:
        seq = packet.sequence
        if seq < self._expected:
            return
        if seq in self._frames:
            return
        if seq >= self._expected + self._max_buffer:
            self._request_gaps(now)
            return
        if self._total is not None and seq >= self._total:
            return
        self._frames[seq] = packet.payload
        if seq > self._highest_seen:
            self._highest_seen = seq
        self._last_progress = now
        self._deliver()
        self._request_gaps(now)
        if self._ended and self._total is not None and self._expected >= self._total:
            self._complete(now)

    def _on_end(self, packet: Packet, now: float) -> None:
        if self._ended:
            if packet.sequence != self._total:
                self._abort(now, send_cancel=True)
            return
        total = packet.sequence
        if total < self._highest_seen + 1 or total < self._expected:
            self._abort(now, send_cancel=True)
            return
        self._total = total
        self._prune_requested()
        self._ended = True
        self._last_progress = now
        if self._end_deadline is None:
            self._end_deadline = now + self._finish_timeout
        if self._expected >= self._total:
            self._complete(now)
            return
        self._request_gaps(now)

    def tick(self, now: float) -> None:
        """Advance timers: retry gaps and abort stalled or unfinished streams."""

        if self.state is not State.ACTIVE:
            return
        if now - self._last_progress > self._stall_timeout:
            self._salvage()
            self._abort(now, send_cancel=True)
            return
        if (
            self._ended
            and self._end_deadline is not None
            and now >= self._end_deadline
        ):
            self._salvage()
            self._abort(now, send_cancel=True)
            return
        self._request_gaps(now)

    def disconnect(self, now: float) -> None:
        """Release the shortcut safely when the BLE link drops.

        Session history is cleared even when already idle because firmware
        restarts session IDs at 1 after deep sleep; the first press after wake
        must be accepted as a fresh session.
        """

        if self.state is State.ACTIVE:
            self._salvage()
            self._abort(now, send_cancel=False)
        self._last_session = None
        self._last_completed = None
        self._last_completed_total = None

    def _deliver(self) -> None:
        while self._expected in self._frames:
            seq = self._expected
            payload = self._frames.pop(seq)
            self._audio.write(payload)
            self._expected += 1
            self._requested.pop(seq, None)
        self._prune_requested()

    def _prune_requested(self) -> None:
        if self._total is not None:
            self._requested = {
                seq: when
                for seq, when in self._requested.items()
                if self._expected <= seq < self._total
            }
        else:
            self._requested = {
                seq: when
                for seq, when in self._requested.items()
                if seq >= self._expected
            }

    def _request_gaps(self, now: float) -> None:
        if self._total is not None:
            limit = min(self._total, self._expected + self._max_buffer)
        else:
            limit = min(self._highest_seen + 1, self._expected + self._max_buffer)
        if limit < self._expected:
            limit = self._expected
        for seq in range(self._expected, limit):
            if seq in self._frames:
                continue
            self._maybe_request(seq, now)

    def _maybe_request(self, seq: int, now: float) -> None:
        if self._session is None:
            return
        last = self._requested.get(seq)
        if last is None or now - last >= self._retry_interval:
            self._control.send(Packet(TYPE_RESEND, self._session, seq))
            self._requested[seq] = now

    def _complete(self, now: float) -> None:
        if self.state is not State.ACTIVE or self._session is None or self._released:
            return
        total = self._total if self._total is not None else self._expected
        if total < getattr(self._audio, "min_frames", 0):
            # A tap, not speech: free the device at once and transcribe nothing.
            self._abort(now, send_cancel=True)
            return
        completed = False
        try:
            self._control.send(Packet(TYPE_DONE, self._session, total))
            self._audio.flush()
            completed = True
        except BaseException:
            self._frames.clear()
            self._requested.clear()
            try:
                self._abort_audio_safely()
            finally:
                try:
                    self._release(aborted=True)
                finally:
                    self._go_idle()
            raise
        try:
            self._release(aborted=False)
        finally:
            if completed:
                self._last_completed = self._session
                self._last_completed_total = total
            self._go_idle()

    def _salvage(self) -> None:
        """The link failed, not the user: let the sink keep what it heard."""
        salvage = getattr(self._audio, "salvage", None)
        if callable(salvage):
            try:
                salvage()
            except Exception:
                pass

    def _abort_audio_safely(self) -> None:
        abort_audio = getattr(self._audio, "abort", None)
        if abort_audio is not None:
            try:
                abort_audio()
            except Exception:
                pass

    def _abort(self, now: float, *, send_cancel: bool) -> None:
        if self._session is None or self._released:
            return
        try:
            if send_cancel:
                self._control.send(Packet(TYPE_CANCEL, self._session, 0))
        finally:
            self._frames.clear()
            self._requested.clear()
            try:
                self._abort_audio_safely()
            finally:
                try:
                    self._release(aborted=True)
                finally:
                    self._go_idle()

    def _press(self) -> None:
        if not self._pressed:
            self._control.press()
            self._pressed = True

    def _release(self, *, aborted: bool = False) -> None:
        if self._pressed and not self._released:
            self._released = True
            abort = getattr(self._control, "abort", None) if aborted else None
            if abort is not None:
                abort()
            else:
                self._control.release()

    def _go_idle(self) -> None:
        self.state = State.IDLE
        self._session = None
        self._edit = False
        self._reset_fields()


__all__ = ["Receiver", "State", "AudioSink", "Control"]
