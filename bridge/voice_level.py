"""Microphone loudness for the orb, decoded from Opus frames beside the pipeline."""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Optional

from .arrays import np

from .audio import create_opus_decoder

LEVEL_FLOOR_DB = -52.0
LEVEL_CEILING_DB = -16.0
LEVEL_INTERVAL = 0.05
FULL_SCALE = 32768.0


def pcm_level(pcm: bytes) -> float:
    """Map s16le mono PCM RMS from -52..-16 dBFS linearly onto 0..1."""

    if len(pcm) % 2:
        raise ValueError("PCM is not 16-bit aligned")
    if not pcm:
        return 0.0
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    rms = float(np.sqrt(np.mean(samples * samples)))
    if rms <= 0.0:
        return 0.0
    db = 20.0 * math.log10(rms / FULL_SCALE)
    level = (db - LEVEL_FLOOR_DB) / (LEVEL_CEILING_DB - LEVEL_FLOOR_DB)
    if not math.isfinite(level) or level <= 0.0:
        return 0.0
    if level >= 1.0:
        return 1.0
    return float(level)


class VoiceMeter:
    """Decode frames with a private decoder and emit the loudest level every 50 ms."""

    def __init__(
        self,
        emit: Callable[[float], None],
        decoder_factory: Callable[[], Any] = create_opus_decoder,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not callable(emit):
            raise TypeError("emit must be callable")
        if not callable(decoder_factory):
            raise TypeError("decoder_factory must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._emit = emit
        self._decoder_factory = decoder_factory
        self._clock = clock
        self._decoder: Any = None
        self._disabled = False
        self._pending = 0.0
        self._last_emit: Optional[float] = None

    def reset(self) -> None:
        """Start a fresh recording and re-enable a disabled meter."""

        self._decoder = None
        self._disabled = False
        self._pending = 0.0
        self._last_emit = None

    def feed(self, payload: bytes) -> None:
        if self._disabled:
            return
        try:
            decoder = self._decoder
            if decoder is None:
                decoder = self._decoder_factory()
                if decoder is None:
                    raise RuntimeError("no decoder")
                self._decoder = decoder
            pcm = decoder.decode(payload)
            if not isinstance(pcm, (bytes, bytearray, memoryview)):
                raise TypeError("decoder returned non-bytes")
            level = pcm_level(bytes(pcm))
        except Exception:
            self._disabled = True
            return
        try:
            now = float(self._clock())
        except Exception:
            return
        if level > self._pending:
            self._pending = level
        if self._last_emit is None or now - self._last_emit >= LEVEL_INTERVAL:
            value = self._pending
            self._pending = 0.0
            self._last_emit = now
            try:
                self._emit(value)
            except Exception:
                pass


__all__ = ["VoiceMeter", "LEVEL_FLOOR_DB", "LEVEL_CEILING_DB", "LEVEL_INTERVAL", "pcm_level"]
