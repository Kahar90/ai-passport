"""Opt-in fast local dictation for direct mode on known AC power.

A single reusable Minutes worker is owned by :class:`FastDictation` and driven
from one dedicated serial background thread, so BLE callbacks only append
Opus frames and never wait on decoding or process IO.  Each press gets its own
decoder and accumulates non-overlapping audio segments, which are transcribed
at real pauses.  Any failure returns no text, letting the pipeline fall back to
the original full WAV transcription path.
"""

from __future__ import annotations

import ctypes
import math
import os
import queue
import sys
import threading
import time
from array import array
from typing import Any, Callable, List, Optional, Set, Tuple

from .audio import MAX_PCM_BYTES, SAMPLE_RATE, SAMPLE_WIDTH, create_opus_decoder
from .direct import MAX_TEXT_CHARS, _is_supported_text
from .worker import (
    TranscriptWorker,
    WorkerCancelled,
    WorkerError,
    WorkerSettings,
    load_worker_settings,
    s16le_to_f32le,
)

IDLE_EXPIRE_SECONDS = 120.0
POWER_CHECK_INTERVAL = 5.0
MIN_SEGMENT_SECONDS = 4.0
PAUSE_SECONDS = 0.24
MAX_SEGMENT_SECONDS = 15.0
ENERGY_BLOCK_MS = 20
ENERGY_BLOCK_SAMPLES = SAMPLE_RATE * ENERGY_BLOCK_MS // 1000
ENERGY_BLOCK_BYTES = ENERGY_BLOCK_SAMPLES * SAMPLE_WIDTH
QUIET_RMS_THRESHOLD = 100.0
CLOSE_JOIN_SECONDS = 5.0
MAX_FAST_RESULT_CHARS = MAX_TEXT_CHARS


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


_POWER_API: Any = None


def read_ac_power() -> Optional[bool]:
    """Return True on known AC, False on battery, None when unknown."""

    if sys.platform != "win32":
        return None
    global _POWER_API
    try:
        if _POWER_API is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            function = kernel32.GetSystemPowerStatus
            function.argtypes = [ctypes.POINTER(_SystemPowerStatus)]
            function.restype = ctypes.c_int
            _POWER_API = function
        status = _SystemPowerStatus()
        if not _POWER_API(ctypes.byref(status)):
            return None
        if status.ACLineStatus == 1:
            return True
        if status.ACLineStatus == 0:
            return False
        return None
    except Exception:
        return None


def _pcm_stats(pcm: bytes, quiet_rms: float) -> Tuple[bool, bool]:
    """Return (is_quiet_pause, has_any_nonzero_audio) for s16le PCM."""

    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    count = len(samples)
    if count == 0:
        return True, False
    total = 0
    has_audio = False
    for sample in samples:
        if sample:
            has_audio = True
        total += sample * sample
    rms = math.sqrt(total / count)
    return rms <= quiet_rms, has_audio


class FastSession:
    """Decoder, buffers and segment transcripts for one press."""

    def __init__(self, engine: "FastDictation", decoder: Any) -> None:
        self._engine = engine
        self._decoder = decoder
        self._lock = threading.Lock()
        self._state = "active" if decoder is not None else "failed"
        self._done = threading.Event()
        if decoder is None:
            self._done.set()
        self._cancel_event = threading.Event()
        self._pending: List[bytes] = []
        self._drain_queued = False
        self._cancel_queued = False
        self._finalized = False
        self._text: Optional[str] = None
        self._texts: List[str] = []
        self._vocabulary: Tuple[str, ...] = ()
        self._model_path: Optional[str] = None
        self._ready = False
        self._analysis_pending = bytearray()
        self._segment_pcm = bytearray()
        self._segment_samples = 0
        self._quiet_samples = 0
        self._segment_has_audio = False
        self._segment_has_nonquiet = False
        self._decoded_bytes = 0

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._state == "cancelled"

    def is_terminal(self) -> bool:
        with self._lock:
            return self._state != "active"

    def is_ready(self) -> bool:
        with self._lock:
            return self._state == "active" and self._ready

    def prepare_ready(
        self, model_path: str, vocabulary: Tuple[str, ...]
    ) -> bool:
        with self._lock:
            if self._state != "active":
                return False
            self._model_path = model_path
            self._vocabulary = tuple(vocabulary)
            self._ready = True
            return True

    def append(self, payload: bytes) -> None:
        data = bytes(payload)
        schedule = False
        with self._lock:
            if self._state != "active" or self._finalized:
                return
            self._pending.append(data)
            if not self._drain_queued:
                self._drain_queued = True
                schedule = True
        if schedule:
            self._engine._enqueue(("drain", self))

    def finalize(self) -> None:
        with self._lock:
            if self._finalized:
                return
            self._finalized = True
        self._engine._enqueue(("finalize", self))

    def take_pending(self) -> List[bytes]:
        with self._lock:
            self._drain_queued = False
            if not self._pending:
                return []
            frames = self._pending
            self._pending = []
            return frames

    def add_text(self, text: str) -> bool:
        with self._lock:
            if self._state != "active":
                return False
            self._texts.append(text)
            return True

    def discard_audio(self) -> None:
        with self._lock:
            self._pending = []
            self._segment_pcm = bytearray()
            self._analysis_pending = bytearray()
            self._segment_samples = 0
            self._quiet_samples = 0
            self._segment_has_audio = False
            self._segment_has_nonquiet = False
            self._decoder = None

    def fail(self) -> None:
        notify = False
        with self._lock:
            if self._state == "active":
                self._state = "failed"
                self._cancel_event.set()
                self._pending = []
                self._texts = []
                self._text = None
                self._done.set()
                notify = True
            elif self._state == "failed":
                self._done.set()
        if notify:
            self._engine._session_finished(self)

    def cancel(self) -> None:
        notify = False
        enqueue = False
        with self._lock:
            if self._state in ("active", "succeeded"):
                self._state = "cancelled"
                self._cancel_event.set()
                self._pending = []
                self._texts = []
                self._text = None
                self._done.set()
                notify = True
                if not self._cancel_queued:
                    self._cancel_queued = True
                    enqueue = True
            elif self._state == "failed":
                self._done.set()
        if notify:
            self._engine._session_finished(self)
        if enqueue:
            self._engine._enqueue(("cancel", self))

    def finish_success(self, text: str) -> bool:
        notify = False
        with self._lock:
            if self._state != "active":
                return False
            self._state = "succeeded"
            self._text = text
            self._texts = []
            self._pending = []
            self._segment_pcm = bytearray()
            self._analysis_pending = bytearray()
            self._decoder = None
            self._done.set()
            notify = True
        if notify:
            self._engine._session_finished(self)
        return True

    def wait_result(self, timeout: Optional[float] = None) -> Optional[str]:
        finished = self._done.wait(timeout)
        if not finished:
            notify = False
            enqueue = False
            with self._lock:
                if self._state == "active":
                    self._state = "failed"
                    self._cancel_event.set()
                    self._pending = []
                    self._texts = []
                    self._text = None
                    self._done.set()
                    notify = True
                    if not self._cancel_queued:
                        self._cancel_queued = True
                        enqueue = True
            if notify:
                self._engine._session_finished(self)
            if enqueue:
                self._engine._enqueue(("cancel", self))
            return None
        with self._lock:
            if self._state == "succeeded":
                return self._text
            return None


class FastDictation:
    """Own the reusable worker and the serial queue for fast direct dictation."""

    def __init__(
        self,
        exe: str,
        *,
        decoder_factory: Optional[Callable[[], Any]] = None,
        settings_loader: Optional[Callable[[], Optional[WorkerSettings]]] = None,
        power_check: Optional[Callable[[], Optional[bool]]] = None,
        worker_factory: Optional[Callable[[str], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
        idle_seconds: Optional[float] = None,
        power_interval: Optional[float] = None,
        min_segment_seconds: Optional[float] = None,
        pause_seconds: Optional[float] = None,
        max_segment_seconds: Optional[float] = None,
        quiet_rms: Optional[float] = None,
    ) -> None:
        if not isinstance(exe, str) or not exe.strip():
            raise ValueError("exe must be a non-empty string")
        if idle_seconds is None:
            idle_seconds = IDLE_EXPIRE_SECONDS
        if power_interval is None:
            power_interval = POWER_CHECK_INTERVAL
        if min_segment_seconds is None:
            min_segment_seconds = MIN_SEGMENT_SECONDS
        if pause_seconds is None:
            pause_seconds = PAUSE_SECONDS
        if max_segment_seconds is None:
            max_segment_seconds = MAX_SEGMENT_SECONDS
        if quiet_rms is None:
            quiet_rms = QUIET_RMS_THRESHOLD
        for name, value in (
            ("idle_seconds", idle_seconds),
            ("power_interval", power_interval),
            ("min_segment_seconds", min_segment_seconds),
            ("pause_seconds", pause_seconds),
            ("max_segment_seconds", max_segment_seconds),
            ("quiet_rms", quiet_rms),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be numeric")
            number = float(value)
            if not math.isfinite(number) or number < 0.0:
                raise ValueError(f"{name} must be non-negative")
        if float(idle_seconds) == 0.0 or float(power_interval) == 0.0:
            raise ValueError("intervals must be positive")
        if float(min_segment_seconds) <= 0.0 or float(pause_seconds) <= 0.0:
            raise ValueError("segment timings must be positive")
        if float(max_segment_seconds) < float(min_segment_seconds):
            raise ValueError("max segment must be >= min segment")
        self._exe = exe
        self._decoder_factory = decoder_factory or create_opus_decoder
        self._settings_loader = settings_loader or load_worker_settings
        self._power_check = power_check or read_ac_power
        self._worker_factory = worker_factory or (lambda path: TranscriptWorker(path))
        self._clock = clock or time.monotonic
        self._idle_seconds = float(idle_seconds)
        self._power_interval = float(power_interval)
        self._min_segment_seconds = float(min_segment_seconds)
        self._pause_seconds = float(pause_seconds)
        self._max_segment_seconds = float(max_segment_seconds)
        self._quiet_rms = float(quiet_rms)
        self._min_samples = max(1, int(round(self._min_segment_seconds * SAMPLE_RATE)))
        self._pause_samples = max(1, int(round(self._pause_seconds * SAMPLE_RATE)))
        self._max_samples = max(1, int(round(self._max_segment_seconds * SAMPLE_RATE)))
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._closing = False
        self._worker: Optional[Any] = None
        self._worker_model: Optional[str] = None
        self._worker_loaded = False
        self._active_sessions: Set[FastSession] = set()
        self._last_used = 0.0
        self._next_power_check = 0.0

    @property
    def warm(self) -> bool:
        with self._lock:
            return self._worker is not None

    def _enqueue(self, item: Tuple[Any, ...]) -> None:
        try:
            self._queue.put(item)
        except Exception:
            pass

    def _start_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._loop, daemon=True, name="bridge-fast"
        )
        self._thread = thread
        thread.start()

    def begin_session(self) -> FastSession:
        try:
            decoder = self._decoder_factory()
        except Exception:
            decoder = None
        session = FastSession(self, decoder)
        if decoder is None:
            return session
        with self._lock:
            if self._closing:
                closing = True
            else:
                closing = False
                self._start_thread_locked()
                self._active_sessions.add(session)
        if closing:
            session.fail()
            return session
        self._enqueue(("prepare", session))
        return session

    def _session_finished(self, session: FastSession) -> None:
        now = self._clock()
        with self._lock:
            self._active_sessions.discard(session)
            self._last_used = now

    def _power_status(self) -> Optional[bool]:
        try:
            value = self._power_check()
        except Exception:
            return None
        if value is True:
            return True
        if value is False:
            return False
        return None

    def _next_timeout(self) -> Optional[float]:
        now = self._clock()
        with self._lock:
            warm = self._worker is not None
            active = bool(self._active_sessions)
            last_used = self._last_used
        if not warm:
            return None
        deadlines = [self._next_power_check - now]
        if not active:
            deadlines.append(last_used + self._idle_seconds - now)
        return max(0.0, min(deadlines))

    def _loop(self) -> None:
        try:
            while True:
                self._handle_timer()
                timeout = self._next_timeout()
                try:
                    item = self._queue.get(timeout=timeout)
                except queue.Empty:
                    self._handle_timer()
                    continue
                kind = item[0]
                if kind == "close":
                    break
                session = item[1] if len(item) > 1 else None
                try:
                    if kind == "prepare" and isinstance(session, FastSession):
                        self._prepare_session(session)
                    elif kind == "drain" and isinstance(session, FastSession):
                        self._drain_session(session)
                    elif kind == "finalize" and isinstance(session, FastSession):
                        self._finalize_session(session)
                    elif kind == "cancel" and isinstance(session, FastSession):
                        session.discard_audio()
                except Exception:
                    self._close_worker()
                    if isinstance(session, FastSession):
                        session.fail()
        finally:
            self._close_worker()

    def _handle_timer(self) -> None:
        now = self._clock()
        with self._lock:
            warm = self._worker is not None
            active = bool(self._active_sessions)
            last_used = self._last_used
        if not warm:
            return
        if now >= self._next_power_check:
            self._next_power_check = now + self._power_interval
            if self._power_status() is not True:
                self._lose_power()
                return
        if not active and now - last_used >= self._idle_seconds:
            self._close_worker()

    def _mark_power_lost(self) -> None:
        with self._lock:
            sessions = list(self._active_sessions)
        for session in sessions:
            session.fail()

    def _lose_power(self) -> None:
        self._close_worker()
        self._mark_power_lost()

    def _fail_session(self, session: FastSession) -> None:
        if session.is_terminal():
            return
        self._close_worker()
        session.fail()

    def _poll_worker_io(self, session: FastSession) -> None:
        if session.is_terminal():
            return
        now = self._clock()
        with self._lock:
            warm = self._worker is not None
        if not warm:
            return
        if now >= self._next_power_check:
            self._next_power_check = now + self._power_interval
            if self._power_status() is not True:
                self._lose_power()

    def _close_worker(self) -> None:
        with self._lock:
            worker = self._worker
            self._worker = None
            self._worker_model = None
            self._worker_loaded = False
        if worker is not None:
            try:
                worker.close()
            except Exception:
                pass

    def _prepare_session(self, session: FastSession) -> None:
        if session.is_terminal():
            return
        if self._power_status() is not True:
            self._close_worker()
            session.fail()
            return
        try:
            settings = self._settings_loader()
        except Exception:
            settings = None
        model_path = getattr(settings, "model_path", None)
        vocabulary = getattr(settings, "vocabulary", ())
        if (
            settings is None
            or not isinstance(model_path, str)
            or not model_path
            or not isinstance(vocabulary, (tuple, list))
            or any(not isinstance(word, str) for word in vocabulary)
        ):
            self._close_worker()
            session.fail()
            return
        if session.is_terminal():
            return
        if session.is_terminal():
            return
        try:
            with self._lock:
                worker = self._worker
                ready = (
                    worker is not None
                    and self._worker_loaded
                    and self._worker_model == model_path
                )
            if not ready:
                if worker is not None:
                    self._close_worker()
                worker = self._worker_factory(self._exe)
                with self._lock:
                    self._worker = worker
                    self._worker_model = model_path
                    self._worker_loaded = False
                worker.ensure_loaded(
                    model_path,
                    cancel_event=session.cancel_event,
                    poll=lambda: self._poll_worker_io(session),
                )
                if self._power_status() is not True:
                    self._close_worker()
                    session.fail()
                    return
                with self._lock:
                    self._worker_loaded = True
            if session.is_terminal():
                return
            if not session.prepare_ready(model_path, tuple(vocabulary)):
                return
            now = self._clock()
            with self._lock:
                self._last_used = now
                self._next_power_check = now + self._power_interval
        except Exception:
            self._close_worker()
            session.fail()
            return

    def _decode_frames(self, session: FastSession, frames: List[bytes]) -> bool:
        for frame in frames:
            if session.is_terminal():
                return False
            now = self._clock()
            if now >= self._next_power_check:
                self._next_power_check = now + self._power_interval
                if self._power_status() is not True:
                    self._lose_power()
                    return False
            decoder = session._decoder
            if decoder is None:
                self._fail_session(session)
                return False
            try:
                chunk = decoder.decode(frame)
            except Exception:
                self._fail_session(session)
                return False
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                self._fail_session(session)
                return False
            data = bytes(chunk)
            if len(data) % SAMPLE_WIDTH:
                self._fail_session(session)
                return False
            if session._decoded_bytes + len(data) > MAX_PCM_BYTES:
                self._fail_session(session)
                return False
            session._decoded_bytes += len(data)
            if session.is_terminal():
                return False
            if not self._feed_pcm(session, data):
                return False
        return True

    def _drain_session(self, session: FastSession) -> None:
        if session.is_terminal():
            return
        frames = session.take_pending()
        if not frames:
            return
        self._decode_frames(session, frames)

    def _feed_pcm(self, session: FastSession, pcm: bytes) -> bool:
        buffer = session._analysis_pending
        buffer.extend(pcm)
        offset = 0
        while len(buffer) - offset >= ENERGY_BLOCK_BYTES:
            if session.is_terminal():
                return False
            block = bytes(buffer[offset : offset + ENERGY_BLOCK_BYTES])
            offset += ENERGY_BLOCK_BYTES
            if not self._consume_block(session, block):
                return False
        if offset:
            del buffer[:offset]
        return True

    def _consume_block(self, session: FastSession, block: bytes) -> bool:
        quiet, has_audio = _pcm_stats(block, self._quiet_rms)
        session._segment_pcm.extend(block)
        session._segment_samples += ENERGY_BLOCK_SAMPLES
        if has_audio:
            session._segment_has_audio = True
        if quiet:
            session._quiet_samples += ENERGY_BLOCK_SAMPLES
        else:
            session._quiet_samples = 0
            session._segment_has_nonquiet = True
        if (
            session._segment_samples >= self._min_samples
            and session._quiet_samples >= self._pause_samples
        ):
            pcm = bytes(session._segment_pcm)
            has_audio = session._segment_has_audio
            has_nonquiet = session._segment_has_nonquiet
            session._segment_pcm = bytearray()
            session._segment_samples = 0
            session._quiet_samples = 0
            session._segment_has_audio = False
            session._segment_has_nonquiet = False
            if has_audio:
                return self._run_segment(session, pcm, has_nonquiet)
            return True
        if session._segment_samples >= self._max_samples:
            self._fail_session(session)
            return False
        return True

    def _run_segment(
        self, session: FastSession, pcm_s16: bytes, has_nonquiet: bool
    ) -> bool:
        if session.is_terminal():
            return False
        if self._power_status() is not True:
            self._lose_power()
            if not session.is_terminal():
                session.fail()
            return False
        if not session.is_ready():
            self._fail_session(session)
            return False
        with self._lock:
            worker = self._worker
            loaded = self._worker_loaded
            model = self._worker_model
        if worker is None or not loaded or model != session._model_path:
            self._fail_session(session)
            return False
        try:
            f32 = s16le_to_f32le(pcm_s16)
        except Exception:
            self._fail_session(session)
            return False
        audio_seconds = len(pcm_s16) / (SAMPLE_WIDTH * float(SAMPLE_RATE))
        try:
            text = worker.transcribe(
                f32,
                vocabulary=session._vocabulary,
                audio_seconds=audio_seconds,
                cancel_event=session.cancel_event,
                poll=lambda: self._poll_worker_io(session),
            )
        except WorkerCancelled:
            self._close_worker()
            if not session.is_terminal():
                session.fail()
            return False
        except Exception:
            self._close_worker()
            if not session.is_terminal():
                session.fail()
            return False
        if session.is_terminal():
            return False
        if (
            not isinstance(text, str)
            or len(text) > MAX_FAST_RESULT_CHARS
            or not _is_supported_text(text)
        ):
            self._fail_session(session)
            return False
        if text.strip():
            if not session.add_text(text):
                return False
        elif has_nonquiet:
            self._fail_session(session)
            return False
        now = self._clock()
        with self._lock:
            self._last_used = now
        return True

    def _finalize_session(self, session: FastSession) -> None:
        if session.is_terminal():
            session.discard_audio()
            return
        frames = session.take_pending()
        if frames and not self._decode_frames(session, frames):
            session.discard_audio()
            return
        if session.is_terminal():
            session.discard_audio()
            return
        leftover = bytes(session._analysis_pending)
        session._analysis_pending = bytearray()
        if leftover:
            if len(leftover) % SAMPLE_WIDTH:
                self._fail_session(session)
                session.discard_audio()
                return
            quiet, has_audio = _pcm_stats(leftover, self._quiet_rms)
            session._segment_pcm.extend(leftover)
            session._segment_samples += len(leftover) // SAMPLE_WIDTH
            if has_audio:
                session._segment_has_audio = True
            if not quiet:
                session._segment_has_nonquiet = True
        if session._segment_pcm:
            if session._segment_has_audio:
                pcm = bytes(session._segment_pcm)
                has_nonquiet = session._segment_has_nonquiet
                session._segment_pcm = bytearray()
                session._segment_samples = 0
                session._quiet_samples = 0
                session._segment_has_audio = False
                session._segment_has_nonquiet = False
                if not self._run_segment(session, pcm, has_nonquiet):
                    session.discard_audio()
                    return
            else:
                session._segment_pcm = bytearray()
                session._segment_samples = 0
                session._quiet_samples = 0
                session._segment_has_nonquiet = False
        if session.is_terminal():
            session.discard_audio()
            return
        with session._lock:
            texts = list(session._texts)
        parts = [part.strip() for part in texts if part and part.strip()]
        text = " ".join(parts)
        if (
            not text
            or len(text) > MAX_FAST_RESULT_CHARS
            or not _is_supported_text(text)
        ):
            self._fail_session(session)
            session.discard_audio()
            return
        session.finish_success(text)
        session.discard_audio()

    def close(self) -> None:
        with self._lock:
            self._closing = True
            thread = self._thread
            sessions = list(self._active_sessions)
        for session in sessions:
            session.cancel()
        with self._lock:
            worker = self._worker
        if worker is not None:
            interrupt = getattr(worker, "interrupt", None)
            if callable(interrupt):
                try:
                    interrupt()
                except Exception:
                    pass
        self._enqueue(("close",))
        if thread is not None and thread is not threading.current_thread():
            thread.join(CLOSE_JOIN_SECONDS)
        with self._lock:
            worker = self._worker
            self._worker = None
            self._worker_model = None
            self._worker_loaded = False
        if worker is not None:
            try:
                worker.close()
            except Exception:
                pass


__all__ = [
    "CLOSE_JOIN_SECONDS",
    "FastDictation",
    "FastSession",
    "IDLE_EXPIRE_SECONDS",
    "MAX_SEGMENT_SECONDS",
    "MIN_SEGMENT_SECONDS",
    "PAUSE_SECONDS",
    "POWER_CHECK_INTERVAL",
    "QUIET_RMS_THRESHOLD",
    "read_ac_power",
]
