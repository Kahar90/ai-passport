"""Turns a whole recording into text, for when fast dictation can't.

It starts a speech engine of its own, works without a graphics card too, and ends the engine
afterwards, so an engine that got stuck during fast dictation has no part in it.
"""

from __future__ import annotations

import wave
from typing import Any, Callable, List, Optional

from . import speech
from .arrays import np
from .audio import SAMPLE_RATE, SAMPLE_WIDTH
from .direct import MAX_TEXT_CHARS, MAX_TRANSCRIBE_TIMEOUT, TranscriptionError
from .engine import EngineMissing
from .worker import TranscriptWorker, WorkerError, s16le_to_f32le

# The model is trained on short recordings, so a long one is cut where it is quietest.
PART_SECONDS = 30
SEARCH_SECONDS = 10
GAP = SAMPLE_RATE // 8


def parts(pcm: bytes) -> List[bytes]:
    """The recording in pieces of at most 30 seconds, cut in pauses."""

    samples = np.frombuffer(pcm, dtype="<i2")
    found, start = [], 0
    while len(samples) - start > PART_SECONDS * SAMPLE_RATE:
        end = start + PART_SECONDS * SAMPLE_RATE
        window = samples[end - SEARCH_SECONDS * SAMPLE_RATE : end].astype(np.float64)
        total = np.cumsum(window * window)
        cut = end - len(window) + int(np.argmin(total[GAP:] - total[:-GAP])) + GAP // 2
        found.append(samples[start:cut].tobytes())
        start = cut
    found.append(samples[start:].tobytes())
    return found


def read_wav(path: str) -> bytes:
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (SAMPLE_RATE, 1, SAMPLE_WIDTH):
                raise TranscriptionError("not a recording of Passport")
            return wav.readframes(wav.getnframes())
    except (OSError, EOFError, wave.Error) as exc:
        raise TranscriptionError("the recording can't be read") from exc


class FileTranscriber:
    def __init__(
        self,
        exe: str,
        *,
        timeout: float = 30.0,
        settings: Callable[[], Optional[speech.SpeechSettings]] = speech.load_settings,
        worker: Callable[[str], Any] = TranscriptWorker,
    ) -> None:
        if not 0.0 < timeout <= MAX_TRANSCRIBE_TIMEOUT:
            raise ValueError("timeout out of range")
        self._exe, self._timeout, self._settings, self._worker = exe, timeout, settings, worker

    def transcribe(self, wav_path: str) -> str:
        pcm = read_wav(wav_path)
        settings = self._settings()
        if settings is None:
            raise EngineMissing("no speech model")
        try:
            text = self._hear(pcm, settings, "Auto")
        except WorkerError as first:
            # A graphics driver that crashed, or a card without room for the model.
            print(f"transcribe_again {first}", flush=True)
            try:
                text = self._hear(pcm, settings, "Cpu")
            except WorkerError as exc:
                raise TranscriptionError(str(exc), 124 if "timed out" in str(exc) else 0) from exc
        if len(text) > MAX_TEXT_CHARS:
            raise TranscriptionError("text too large")
        return text

    def _hear(self, pcm: bytes, settings: speech.SpeechSettings, backend: str) -> str:
        worker = self._worker(self._exe)
        try:
            worker.ensure_loaded(settings.model_path, backend=backend)
            texts = []
            for part in parts(pcm):
                seconds = len(part) / (SAMPLE_WIDTH * SAMPLE_RATE)
                # A processor can take several times as long as the speech itself.
                texts.append(worker.transcribe(
                    s16le_to_f32le(part),
                    vocabulary=settings.vocabulary,
                    timeout=min(MAX_TRANSCRIBE_TIMEOUT, self._timeout + 4 * seconds),
                ).strip())
            return " ".join(text for text in texts if text)
        finally:
            worker.close()


__all__ = ["FileTranscriber", "parts", "read_wav"]
