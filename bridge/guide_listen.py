"""Opt-in hands-free voice turn for Passport Ask guides.

One explicit ``listen()`` opens the default mic once, records one utterance,
transcribes a temporary WAV locally and deletes it in ``finally``. No network,
logging or persistence.
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
import threading
from array import array
from collections import deque
from typing import Any, Callable, Optional

from bridge import audio

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * 2
# 12 s wait, 25 s cap
WAIT_MAX_FRAMES = 600
UTTERANCE_MAX_FRAMES = 1250
PREROLL_FRAMES = 10
ONSET_FRAMES = 2
TRAILING_SILENCE_FRAMES = 30
MIN_VOICED_FRAMES = 4
SPEECH_RMS = 500.0
LEVEL_EVERY = 2
ERR_SILENCE = "silence"
ERR_DEVICE = "device"
ERR_OVERFLOW = "overflow"
ERR_CUTOFF = "cutoff"
ERR_TRANSCRIPTION = "transcription"


def _rms(frame: bytes) -> float:
    samples = array("h")
    samples.frombytes(frame)
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return 0.0
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def _safe(callback: Callable[[Any], Any], value: Any) -> None:
    try:
        callback(value)
    except Exception:
        pass


class _Turn:
    __slots__ = ("cancel", "done")

    def __init__(self) -> None:
        self.cancel = threading.Event()
        self.done = False


class GuideListener:
    """Record one utterance per explicit listen() and transcribe it locally."""

    def __init__(
        self,
        transcribe: Callable[[str], str],
        *,
        stream_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        if not callable(transcribe):
            raise TypeError("transcribe must be callable")
        self._transcribe = transcribe
        self._stream_factory = stream_factory
        self._lock = threading.Lock()
        self._closed = False
        self._turn: Optional[_Turn] = None

    def listen(
        self,
        on_text: Callable[[str], Any],
        on_error: Callable[[str], Any],
        on_level: Optional[Callable[[float], Any]] = None,
    ) -> None:
        if not callable(on_text) or not callable(on_error):
            raise TypeError("on_text and on_error must be callable")
        if on_level is not None and not callable(on_level):
            raise TypeError("on_level must be callable")
        with self._lock:
            if self._closed:
                return
            if self._turn is not None:
                self._turn.cancel.set()
            turn = self._turn = _Turn()
            thread = threading.Thread(
                target=self._run,
                args=(turn, on_text, on_error, on_level),
                name="guide-listen",
                daemon=True,
            )
        try:
            thread.start()
        except Exception:
            self._finish(turn, on_error, ERR_DEVICE)

    def stop(self) -> None:
        with self._lock:
            self._cancel_locked()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cancel_locked()

    def _cancel_locked(self) -> None:
        turn, self._turn = self._turn, None
        if turn is not None:
            turn.cancel.set()

    def _alive(self, turn: _Turn) -> bool:
        with self._lock:
            return (
                not self._closed
                and self._turn is turn
                and not turn.cancel.is_set()
            )

    def _finish(
        self,
        turn: _Turn,
        callback: Callable[[str], Any],
        value: str,
    ) -> None:
        with self._lock:
            if (
                self._closed
                or self._turn is not turn
                or turn.cancel.is_set()
                or turn.done
            ):
                return
            turn.done = True
        _safe(callback, value)

    def _open_stream(self) -> Any:
        factory = self._stream_factory
        if factory is None:
            from sounddevice import RawInputStream

            factory = RawInputStream
        stream = factory(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=FRAME_SAMPLES,
        )
        if stream is None:
            raise RuntimeError("no input stream")
        return stream

    @staticmethod
    def _close_stream(stream: Any) -> None:
        for name in ("stop", "close"):
            try:
                getattr(stream, name)()
            except Exception:
                pass

    @staticmethod
    def _unlink(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    def _capture(
        self,
        turn: _Turn,
        stream: Any,
        on_level: Optional[Callable[[float], Any]],
    ) -> tuple[Optional[bytes], Optional[str]]:
        preroll = deque(maxlen=PREROLL_FRAMES)
        captured = bytearray()
        in_speech = False
        active_run = 0
        voiced = 0
        silence_run = 0
        post_frames = 0
        wait_frames = 0
        tick = 0
        while True:
            if not self._alive(turn):
                return None, None
            try:
                data, overflowed = stream.read(FRAME_SAMPLES)
                frame = bytes(data)
            except Exception:
                return None, ERR_CUTOFF
            if not self._alive(turn):
                return None, None
            if overflowed:
                return None, ERR_OVERFLOW
            if len(frame) != FRAME_BYTES:
                return None, ERR_CUTOFF
            rms = _rms(frame)
            if (
                on_level is not None
                and tick % LEVEL_EVERY == 0
                and self._alive(turn)
            ):
                _safe(on_level, float(min(1.0, rms / 32768.0)))
            tick += 1
            active = rms >= SPEECH_RMS
            if not in_speech:
                preroll.append(frame)
                wait_frames += 1
                active_run = active_run + 1 if active else 0
                if active_run >= ONSET_FRAMES:
                    in_speech = True
                    captured.extend(b"".join(preroll))
                    voiced = active_run
                elif wait_frames >= WAIT_MAX_FRAMES:
                    return None, ERR_SILENCE
                continue
            captured.extend(frame)
            post_frames += 1
            voiced += active
            silence_run = 0 if active else silence_run + 1
            if silence_run >= TRAILING_SILENCE_FRAMES:
                if voiced >= MIN_VOICED_FRAMES:
                    return bytes(captured), None
                return None, ERR_SILENCE
            if post_frames >= UTTERANCE_MAX_FRAMES:
                return None, ERR_CUTOFF

    def _run(
        self,
        turn: _Turn,
        on_text: Callable[[str], Any],
        on_error: Callable[[str], Any],
        on_level: Optional[Callable[[float], Any]],
    ) -> None:
        stream = None
        try:
            if not self._alive(turn):
                return
            try:
                stream = self._open_stream()
                start = getattr(stream, "start", None)
                if callable(start):
                    start()
                pcm, reason = self._capture(turn, stream, on_level)
            except Exception:
                pcm, reason = None, ERR_DEVICE
            finally:
                if stream is not None:
                    self._close_stream(stream)
            if reason is not None:
                self._finish(turn, on_error, reason)
            elif pcm is not None and self._alive(turn):
                self._deliver(turn, pcm, on_text, on_error)
        finally:
            with self._lock:
                if self._turn is turn:
                    self._turn = None

    def _deliver(
        self,
        turn: _Turn,
        pcm: bytes,
        on_text: Callable[[str], Any],
        on_error: Callable[[str], Any],
    ) -> None:
        wav_path = None
        try:
            fd, wav_path = tempfile.mkstemp(
                prefix="guide-listen-", suffix=".wav"
            )
            os.close(fd)
            audio.write_wav(wav_path, pcm)
        except Exception:
            if wav_path is not None:
                self._unlink(wav_path)
            self._finish(turn, on_error, ERR_DEVICE)
            return
        try:
            result = self._transcribe(wav_path) if self._alive(turn) else None
        except Exception:
            result = None
        finally:
            self._unlink(wav_path)
        if isinstance(result, str) and result.strip():
            self._finish(turn, on_text, result.strip())
        else:
            self._finish(turn, on_error, ERR_TRANSCRIPTION)


__all__ = [
    "ERR_CUTOFF",
    "ERR_DEVICE",
    "ERR_OVERFLOW",
    "ERR_SILENCE",
    "ERR_TRANSCRIPTION",
    "FRAME_BYTES",
    "FRAME_SAMPLES",
    "GuideListener",
    "SAMPLE_RATE",
    "UTTERANCE_MAX_FRAMES",
    "WAIT_MAX_FRAMES",
]
