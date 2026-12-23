"""Opt-in fast local dictation for direct mode on known AC power.

A single reusable Minutes worker is owned by :class:`FastDictation` and driven
from one dedicated serial background thread, so BLE callbacks only append
Opus frames and never wait on decoding or process IO.  Each press gets its own
decoder and accumulates non-overlapping audio segments, which are transcribed
at pauses or local minima in speech energy. A failure returns no text, so
the pipeline can retry the original full recording.
"""

from __future__ import annotations

import ctypes
import math
import queue
import re
import sys
import threading
import time
from typing import Any, Callable, List, Optional, Set, Tuple

from .audio import MAX_PCM_BYTES, SAMPLE_RATE, SAMPLE_WIDTH, create_opus_decoder
from .direct import MAX_TEXT_CHARS, _is_supported_text
from .room import BLOCKS as EARLY_BLOCKS
from .room import Room
from .worker import (
    TranscriptWorker,
    WorkerSettings,
    load_worker_settings,
    s16le_to_f32le,
)

# Loading the model takes over 2 seconds. It holds about 2 GB of the graphics card's memory.
IDLE_EXPIRE_SECONDS = 1800.0
POWER_CHECK_INTERVAL = 5.0
# A graphics card that rests for over a second takes twice as long for the next text. So it
# gets a moment of silence to work on now and then, only while the user talks.
KEEP_AWAKE_SECONDS = 0.8
SILENCE = bytes(4 * SAMPLE_RATE * 3 // 10)
MIN_SEGMENT_SECONDS = 4.0
PAUSE_SECONDS = 0.24
MAX_SEGMENT_SECONDS = 8.0
# Somebody who talks on without a pause gets a text ahead of time too, once this much is open
# and then after each further part. At release only the end is left to hear, together with this
# much of what came before it, so that both texts can be joined at words that they share.
AHEAD_FROM_SECONDS = 3.0
AHEAD_EVERY_SECONDS = 1.5
OVERLAP_SECONDS = 1.6
JOIN_WORDS = 3
ENERGY_BLOCK_MS = 20
ENERGY_BLOCK_SAMPLES = SAMPLE_RATE * ENERGY_BLOCK_MS // 1000
ENERGY_BLOCK_BYTES = ENERGY_BLOCK_SAMPLES * SAMPLE_WIDTH
QUIET_RMS_THRESHOLD = 100.0
CLOSE_JOIN_SECONDS = 5.0
WORD = r"[\w'\u2019]+"
MAX_FAST_RESULT_CHARS = MAX_TEXT_CHARS

# Why a session fell back to the full-file pass; logged as `fast_fallback <code>`.
FAIL_UNKNOWN = 0
FAIL_POWER = 1
FAIL_SETTINGS = 2
FAIL_WORKER_LOAD = 3
FAIL_DECODE = 4
FAIL_TOO_LONG = 5
FAIL_EMPTY_SEGMENT = 6
FAIL_EMPTY_JOIN = 7
FAIL_WORKER = 8
FAIL_BAD_OUTPUT = 9
FAIL_EMPTY_RESULT = 10
FAIL_TIMEOUT = 11
FAIL_INTERNAL = 12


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


def _quietest_boundary(levels: List[float], minimum: int) -> int:
    """Prefer a low-energy 120 ms gap over a single dip inside a syllable."""
    # Leave up to 800 ms for the next phrase, including a possible final word.
    last = max(minimum, len(levels) - 800 // ENERGY_BLOCK_MS)
    first = max(minimum, len(levels) - 3000 // ENERGY_BLOCK_MS)
    radius = 60 // ENERGY_BLOCK_MS
    if first >= last or first < radius:
        return min(last, len(levels))
    return min(
        range(last, first - 1, -1),
        key=lambda i: sum(levels[i - radius : i + radius]),
    )


def _resolve_boundary(left: str, right: str, probe: str) -> Optional[str]:
    """Only remove a duplicate if the surrounding words agree on both sides."""
    before = list(re.finditer(r"\w+", left))
    after = list(re.finditer(r"\w+", right))
    if len(before) < 3 or len(after) < 3:
        return None
    prefix = [m.group().casefold() for m in before[-3:]]
    suffix = [m.group().casefold() for m in after[1:3]]
    heard = re.findall(r"\w+", probe.casefold())
    hits = []
    for repeat in (False, True):
        phrase = prefix + ([prefix[-1]] if repeat else []) + suffix
        for i in range(len(heard) - len(phrase) + 1):
            if heard[i : i + len(phrase)] == phrase:
                hits.append(repeat)
    if len(hits) != 1:
        return None
    if hits[0]:
        return left.rstrip() + " " + right.lstrip()
    end = before[-1].end()
    discarded = left[end:] + right[:after[0].start()]
    if discarded.strip(" .,!?:;\t\n\r"):
        return None
    return left[:end] + right[after[0].end():]


def _join_tail(ahead: str, tail: str) -> Optional[str]:
    """``ahead`` up to the last words that both texts share, then the rest of ``tail``.

    The last word of the one and the first word of the other may be cut in half, so they
    don't count. None when the texts differ near the seam or the place isn't certain.
    """

    before, after = list(re.finditer(WORD, ahead)), list(re.finditer(WORD, tail))
    left = [m.group().casefold() for m in before]
    right = [m.group().casefold() for m in after]

    def places(words: List[str], shared: List[str]) -> List[int]:
        return [i for i in range(len(words)) if words[i : i + JOIN_WORDS] == shared]

    def fits(at: int) -> bool:
        """Whether the tail can begin at this word of ``ahead``."""
        shared = left[at:]
        return (
            len(shared) <= len(right)
            and shared[1:-1] == right[1 : len(shared) - 1]
            and (len(shared) > 2 or right[1].startswith(shared[1]))
        )

    for left_out in (1, 2):  # words at the end of ``ahead`` that the tail replaces
        i = len(left) - left_out - JOIN_WORDS
        shared = left[max(i, 0) : i + JOIN_WORDS]
        found = places(right, shared)
        if i < 0 or not found or found == [0]:
            continue
        j = found[0]
        if len(set(shared)) < JOIN_WORDS or len(found) > 1 or len(places(left, shared)) > 1:
            return None  # said more than once
        if j - 1 > i or left[i - j + 1 : i] != right[1:j]:
            return None  # the tail begins inside ``ahead``, so all of it up to here is there too
        if any(fits(at) for at in range(len(left) - 1) if at != i - j):
            return None  # with words said twice, the tail could begin somewhere else too
        if len(right) - (j + JOIN_WORDS) < left_out:
            return None  # the tail must have something for every word that it replaces
        return ahead[: before[i + JOIN_WORDS - 1].end()] + tail[after[j + JOIN_WORDS - 1].end() :]
    return None


class FastSession:
    """Decoder, buffers and segment transcripts for one press."""

    def __init__(
        self,
        engine: "FastDictation",
        decoder: Any,
        on_text: Optional[Callable[[str], None]] = None,
        on_pause: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._engine = engine
        self._decoder = decoder
        self._on_text = on_text
        # Gets the whole text so far when the user pauses: it is the final one if they let go now.
        self._on_pause = on_pause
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
        self.segment_count = 0
        self._vocabulary: Tuple[str, ...] = ()
        self._model_path: Optional[str] = None
        self._ready = False
        self._analysis_pending = bytearray()
        self._segment_pcm = bytearray()
        self._levels: List[float] = []
        self._boundary: Optional[Tuple[str, bytes]] = None
        self._quiet_samples = 0
        # (blocks, text) of the open segment, transcribed as soon as the user pauses: they stop
        # talking before they let go of the key, so the text is often there when they do.
        # It counts only while everything after it is surely the quiet room.
        self._early: Optional[Tuple[int, str]] = None
        self._room = Room()
        # The newest text of the open segment that was heard as a whole, whatever was said
        # after it. Later texts are joined to it and never to each other.
        self._ahead: Optional[Tuple[int, str]] = None
        # How many samples were recorded, when silence was put behind them to fill a packet.
        # That silence is not the room, so it says nothing about the pause before it.
        self.recorded: Optional[int] = None
        self.ending = False  # the key is up and only the last sound is still on its way
        self._decoded_bytes = 0
        self._carry = b""
        self._last_audio = b""
        self.failure = FAIL_UNKNOWN
        self.loudest = 0.0
        # Nothing louder than a quiet room, so a second pass won't find words.
        self.silent = False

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
            self._finalized = self.ending = True
        self._engine._enqueue(("finalize", self))

    def take_pending(self) -> List[bytes]:
        with self._lock:
            self._drain_queued = False
            if not self._pending:
                return []
            frames = self._pending
            self._pending = []
            return frames

    def add_text(self, text: str, *, replace_last: bool) -> bool:
        with self._lock:
            if self._state != "active":
                return False
            if replace_last:
                self._texts[-1] = text
            else:
                self._texts.append(text)
            joined = " ".join(part for part in self._texts if part)
            on_text = self._on_text
        if on_text is not None:
            try:
                on_text(joined)
            except Exception:
                pass
        return True

    def tell_pause(self, newest: str = "") -> None:
        if self._on_pause is None or self.ending or self._carry:
            return
        with self._lock:
            parts = [*self._texts, newest]
        text = " ".join(part.strip() for part in parts if part and part.strip())
        if text:
            try:
                self._on_pause(text)
            except Exception:
                pass

    def discard_audio(self) -> None:
        with self._lock:
            self._pending = []
            self._segment_pcm = bytearray()
            self._analysis_pending = bytearray()
            self._levels.clear()
            self._boundary = None
            self._quiet_samples = 0
            self._early = None
            self._ahead = None
            self._carry = b""
            self._last_audio = b""
            self._decoder = None

    def fail(self, reason: int = FAIL_UNKNOWN) -> None:
        notify = False
        with self._lock:
            if self._state == "active":
                self._state = "failed"
                self.failure = reason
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
            self.segment_count = len(self._texts)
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
                    self.failure = FAIL_TIMEOUT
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
        keep_awake_seconds: float = KEEP_AWAKE_SECONDS,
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
        self._keep_awake_seconds = keep_awake_seconds
        self._last_run = self._clock() - KEEP_AWAKE_SECONDS
        self._closing = False
        self._stop_loading = threading.Event()
        self._worker: Optional[Any] = None
        self._worker_model: Optional[str] = None
        self._worker_device: Optional[str] = None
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

    def begin_session(
        self,
        on_text: Optional[Callable[[str], None]] = None,
        on_pause: Optional[Callable[[str], None]] = None,
    ) -> FastSession:
        try:
            decoder = self._decoder_factory()
        except Exception:
            decoder = None
        session = FastSession(self, decoder, on_text=on_text, on_pause=on_pause)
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
            session.fail(FAIL_INTERNAL)
            return session
        self._enqueue(("prepare", session))
        return session

    def warm_up(self) -> None:
        """Load the model before the first dictation needs it. Returns at once."""

        with self._lock:
            if self._closing:
                return
            self._start_thread_locked()
        self._enqueue(("warm",))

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
        if active and self._worker_loaded and not self._ending():
            deadlines.append(self._last_run + self._keep_awake_seconds - now)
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
                    if kind == "warm":
                        self._load_model(
                            self._load_settings(), self._stop_loading, self._poll_power
                        )
                    elif kind == "prepare" and isinstance(session, FastSession):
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
                        session.fail(FAIL_INTERNAL)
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
        if active and now - self._last_run >= self._keep_awake_seconds and not self._ending():
            self._keep_awake()
        if not active and now - last_used >= self._idle_seconds:
            self._close_worker()

    def _ending(self) -> bool:
        """The last run comes any moment, so nothing else may be in its way."""

        with self._lock:
            return any(session.ending for session in self._active_sessions)

    def _keep_awake(self) -> None:
        with self._lock:
            worker = self._worker if self._worker_loaded else None
        if worker is None:
            return
        try:
            worker.transcribe(
                SILENCE, audio_seconds=0.3, cancel_event=self._stop_loading, poll=self._poll_power
            )
        except Exception:
            self._close_worker()
        self._last_run = self._clock()

    def _mark_power_lost(self) -> None:
        with self._lock:
            sessions = list(self._active_sessions)
        for session in sessions:
            session.fail(FAIL_POWER)

    def _lose_power(self) -> None:
        self._close_worker()
        self._mark_power_lost()

    def _fail_session(self, session: FastSession, reason: int) -> None:
        if session.is_terminal():
            return
        self._close_worker()
        session.fail(reason)

    def _poll_worker_io(self, session: FastSession) -> None:
        if not session.is_terminal():
            self._poll_power()

    def _poll_power(self) -> None:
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

    def _load_settings(self) -> Any:
        """The settings that fast dictation can use, or None."""

        try:
            settings = self._settings_loader()
        except Exception:
            return None
        model_path = getattr(settings, "model_path", None)
        vocabulary = getattr(settings, "vocabulary", ())
        if (
            not isinstance(model_path, str)
            or not model_path
            or not isinstance(vocabulary, (tuple, list))
            or any(not isinstance(word, str) for word in vocabulary)
        ):
            return None
        return settings

    def _load_model(
        self,
        settings: Any,
        cancel_event: Optional[threading.Event],
        poll: Optional[Callable[[], None]],
    ) -> bool:
        """Have the worker hold the model. False without mains power or settings."""

        if settings is None or self._power_status() is not True:
            return False
        model_path = settings.model_path
        gpu_device = getattr(settings, "gpu_device", None)
        with self._lock:
            worker = self._worker
            ready = (
                worker is not None
                and self._worker_loaded
                and self._worker_model == model_path
                and self._worker_device == gpu_device
            )
        if not ready:
            if worker is not None:
                self._close_worker()
            worker = self._worker_factory(self._exe)
            with self._lock:
                closing = self._closing
                if not closing:
                    self._worker = worker
                    self._worker_model = model_path
                    self._worker_device = gpu_device
                    self._worker_loaded = False
            if closing:
                worker.close()
                return False
            worker.ensure_loaded(
                model_path, gpu_device=gpu_device, cancel_event=cancel_event, poll=poll
            )
            if self._power_status() is not True:
                self._close_worker()
                return False
            with self._lock:
                self._worker_loaded = True
        now = self._clock()
        with self._lock:
            self._last_used = now
            self._next_power_check = now + self._power_interval
        return True

    def _prepare_session(self, session: FastSession) -> None:
        if session.is_terminal():
            return
        if self._power_status() is not True:
            self._close_worker()
            session.fail(FAIL_POWER)
            return
        settings = self._load_settings()
        if settings is None:
            self._close_worker()
            session.fail(FAIL_SETTINGS)
            return
        if session.is_terminal():
            return
        try:
            if not self._load_model(
                settings, session.cancel_event, lambda: self._poll_worker_io(session)
            ):
                self._close_worker()
                session.fail(FAIL_POWER)
                return
            session.prepare_ready(settings.model_path, tuple(settings.vocabulary))
        except Exception:
            self._close_worker()
            session.fail(FAIL_WORKER_LOAD)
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
                self._fail_session(session, FAIL_DECODE)
                return False
            try:
                chunk = decoder.decode(frame)
            except Exception:
                self._fail_session(session, FAIL_DECODE)
                return False
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                self._fail_session(session, FAIL_DECODE)
                return False
            data = bytes(chunk)
            if len(data) % SAMPLE_WIDTH:
                self._fail_session(session, FAIL_DECODE)
                return False
            if session._decoded_bytes + len(data) > MAX_PCM_BYTES:
                self._fail_session(session, FAIL_TOO_LONG)
                return False
            if session.recorded is not None:
                data = data[: max(0, session.recorded * SAMPLE_WIDTH - session._decoded_bytes)]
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

    def _note_level(self, session: FastSession, block: bytes) -> float:
        level = session._room.hear(block)
        session._levels.append(level)
        session.loudest = max(session.loudest, level)
        if not session._room.still:
            session._early = None
        return level

    def _consume_block(self, session: FastSession, block: bytes) -> bool:
        session._segment_pcm.extend(block)
        level = self._note_level(session, block)
        session._quiet_samples = (
            session._quiet_samples + ENERGY_BLOCK_SAMPLES if level <= self._quiet_rms else 0
        )
        samples = len(session._levels) * ENERGY_BLOCK_SAMPLES
        if samples >= self._min_samples and session._quiet_samples >= self._pause_samples:
            if not self._send_prefix(session, len(session._levels)):
                return False
            session.tell_pause()
            return True
        # Not when the key is up or a pause may have begun: all of it is heard then anyway.
        waits = session.ending or level * 10 < session.loudest
        if samples >= self._max_samples + (SAMPLE_RATE if waits else 0):
            minimum = math.ceil(self._min_samples / ENERGY_BLOCK_SAMPLES)
            split = _quietest_boundary(session._levels, minimum)
            return self._send_prefix(session, split)
        if session._room.still == EARLY_BLOCKS and max(session._levels) > self._quiet_rms:
            pcm = session._carry + bytes(session._segment_pcm)
            ahead = None if session._carry else session._ahead
            text = self._hear_tail(session, ahead, pcm)
            if text is None:
                if not self._hear_ahead(session):
                    return False
                text = session._ahead[1]
            session._early = (len(session._levels), text)
            session.tell_pause(text)
        elif self._talks_on(session):
            return self._hear_ahead(session)
        return True

    def _hear_ahead(self, session: FastSession) -> bool:
        text = self._recognize(session, session._carry + bytes(session._segment_pcm))
        if text is None:
            return False
        session._ahead = (len(session._levels), text)
        return True

    @staticmethod
    def _talks_on(session: FastSession) -> bool:
        blocks = len(session._levels)
        known = session._ahead[0] if session._ahead else 0
        return (
            blocks * ENERGY_BLOCK_SAMPLES >= AHEAD_FROM_SECONDS * SAMPLE_RATE
            and (blocks - known) * ENERGY_BLOCK_SAMPLES >= AHEAD_EVERY_SECONDS * SAMPLE_RATE
            and not session._room.still
            and not session.ending
            and not session._pending
        )

    def _hear_tail(self, session: FastSession, ahead: Any, pcm: bytes) -> Optional[str]:
        """The text of ``pcm`` from hearing only its end, or None to hear all of it."""

        if ahead is None or len(re.findall(WORD, ahead[1])) < 2 * JOIN_WORDS:
            return None
        start = ahead[0] * ENERGY_BLOCK_BYTES - int(OVERLAP_SECONDS * SAMPLE_RATE) * SAMPLE_WIDTH
        if start < SAMPLE_RATE * SAMPLE_WIDTH:  # under a second to save
            return None
        tail = self._recognize(session, pcm[start:])
        return _join_tail(ahead[1], tail) if tail else None

    def _send_prefix(self, session: FastSession, blocks: int, last: bool = False) -> bool:
        # Only the prefix leaves the queue. The next run starts at the exact
        # sample after the split, even if release arrives during inference.
        only_room = last and session._texts and session._room.still >= blocks
        size = blocks * ENERGY_BLOCK_BYTES
        pcm = bytes(session._segment_pcm[:size])
        peak = max(session._levels[:blocks])
        del session._segment_pcm[:size]
        del session._levels[:blocks]
        session._quiet_samples = min(
            session._quiet_samples, len(session._levels) * ENERGY_BLOCK_SAMPLES
        )
        previous = session._boundary
        session._boundary = None
        early, session._early = session._early, None
        ahead, session._ahead = session._ahead, None
        if session._carry:
            ahead = None
            pcm = session._carry + pcm
            session._carry = b""
            peak = max(peak, self._quiet_rms + 1.0)
        elif only_room:
            return True  # the pause behind the last cut
        if peak == 0:
            return True
        if early is not None and early[0] <= blocks:
            text = early[1]  # only quiet came after it
        else:
            text = self._hear_tail(session, ahead, pcm) if last else None
            if text is None:
                text = self._recognize(session, pcm)
        if text is None:
            return False
        if not text.strip():
            if peak <= self._quiet_rms:
                return True
            if len(pcm) > 2 * self._max_samples * SAMPLE_WIDTH:
                self._fail_session(session, FAIL_EMPTY_SEGMENT)
                return False
            # A breath, click or noise with no words. Hear it again with its
            # neighbour, so a word that was in it is not lost.
            session._carry = pcm
            return True

        # Only a forced boundary needs a recheck. Keep at most one prior
        # segment, never a growing history of joined audio.
        words = re.findall(r"\w+", text.casefold())
        if previous and words:
            left, audio = previous
            if re.findall(r"\w+", left.casefold())[-1] == words[0]:
                side = int(1.6 * SAMPLE_RATE) * SAMPLE_WIDTH
                probe = self._recognize(session, audio[-side:] + pcm[:side])
                if probe is None:
                    return False
                joined = _resolve_boundary(left, text, probe)
                if joined is None:
                    joined = self._recognize(session, audio + pcm)
                if not joined or not joined.strip():
                    self._fail_session(session, FAIL_EMPTY_JOIN)
                    return False
                session._last_audio = audio + pcm
                return session.add_text(joined, replace_last=True)
        if session._levels and words:
            session._boundary = (text, pcm)
        session._last_audio = pcm
        return session.add_text(text, replace_last=False)

    def _recognize(self, session: FastSession, pcm_s16: bytes) -> Optional[str]:
        if session.is_terminal():
            return None
        if self._power_status() is not True:
            self._lose_power()
            if not session.is_terminal():
                session.fail(FAIL_POWER)
            return None
        if not session.is_ready():
            self._fail_session(session, FAIL_WORKER)
            return None
        with self._lock:
            worker = self._worker
            loaded = self._worker_loaded
            model = self._worker_model
        if worker is None or not loaded or model != session._model_path:
            self._fail_session(session, FAIL_WORKER)
            return None
        try:
            f32 = s16le_to_f32le(pcm_s16)
        except Exception:
            self._fail_session(session, FAIL_INTERNAL)
            return None
        audio_seconds = len(pcm_s16) / (SAMPLE_WIDTH * float(SAMPLE_RATE))
        try:
            text = worker.transcribe(
                f32,
                vocabulary=session._vocabulary,
                audio_seconds=audio_seconds,
                cancel_event=session.cancel_event,
                poll=lambda: self._poll_worker_io(session),
            )
        except Exception:
            self._close_worker()
            if not session.is_terminal():
                session.fail(FAIL_WORKER)
            return None
        if session.is_terminal():
            return None
        if (
            not isinstance(text, str)
            or len(text) > MAX_FAST_RESULT_CHARS
            or not _is_supported_text(text)
        ):
            self._fail_session(session, FAIL_BAD_OUTPUT)
            return None
        now = self._clock()
        with self._lock:
            self._last_used = self._last_run = now
        return text

    def _resolve_tail(self, session: FastSession) -> bool:
        """Hear a wordless final chunk again together with the chunk before it."""
        tail = session._carry
        session._carry = b""
        with session._lock:
            has_text = bool(session._texts)
        if not has_text or not session._last_audio:
            return True
        text = self._recognize(session, session._last_audio + tail)
        if text is None:
            return False
        if text.strip():
            return session.add_text(text, replace_last=True)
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
                self._fail_session(session, FAIL_DECODE)
                session.discard_audio()
                return
            session._segment_pcm.extend(leftover)
            self._note_level(session, leftover)
        if session._levels and not self._send_prefix(
            session, len(session._levels), last=True
        ):
            session.discard_audio()
            return
        if session._carry and not self._resolve_tail(session):
            session.discard_audio()
            return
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
            session.silent = not text and session.loudest <= self._quiet_rms
            self._fail_session(session, FAIL_EMPTY_RESULT)
            session.discard_audio()
            return
        session.finish_success(text)
        session.discard_audio()

    def close(self) -> None:
        with self._lock:
            self._closing = True
            self._stop_loading.set()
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
