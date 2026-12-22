"""Audio helpers: Opus decoding (PyAV preferred), PCM gain/limiting and WAV.

Third-party imports are lazy so the CLI, protocol and session modules stay
usable without dependencies installed.
"""

from __future__ import annotations

import io
import math
import struct
import wave
from array import array
from typing import Any, Callable, Optional, Protocol

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2
FRAME_MS = 60
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH
# The Passport stops a recording at 300 s (HS_RECORD_MAX_MS); the extra seconds absorb the
# frame or two that can be in flight when it stops.
MAX_PCM_SECONDS = 305
MAX_PCM_BYTES = SAMPLE_RATE * SAMPLE_WIDTH * MAX_PCM_SECONDS


class AudioError(RuntimeError):
    """Raised for invalid audio data or decoder failures."""


class DecoderUnavailable(AudioError):
    """Raised when no Opus decoder backend can be loaded."""


class DecoderBackend(Protocol):
    def decode(self, payload: bytes) -> bytes: ...

    def reset(self) -> None: ...


class _PyAvBackend:
    """Opus decoder built on PyAV's bundled FFmpeg."""

    def __init__(self, av_module: Any = None) -> None:
        if av_module is None:
            try:
                import av as av_module  # type: ignore
            except Exception as exc:  # pragma: no cover - depends on env
                raise DecoderUnavailable("PyAV (av) is not installed") from exc
        self._av = av_module
        self._codec = self._create_codec()
        self._resampler = self._create_resampler()

    def _create_resampler(self) -> Any:
        sound = {"format": "s16", "layout": "mono", "rate": SAMPLE_RATE}
        try:
            # FFmpeg starts one thread for each processor core otherwise, for every recording.
            return self._av.AudioResampler(threads=1, **sound)
        except TypeError:  # an older PyAV
            return self._av.AudioResampler(**sound)

    def _create_codec(self) -> Any:
        av = self._av
        last_error: Optional[BaseException] = None
        for name in ("libopus", "opus"):
            try:
                codec = av.CodecContext.create(name, "r")
                try:
                    codec.sample_rate = 48000
                    codec.layout = "mono"
                    codec.format = "s16"
                except Exception:
                    pass
                return codec
            except Exception as exc:
                last_error = exc
        raise DecoderUnavailable("no Opus decoder in PyAV/FFmpeg") from last_error

    def _frame_pcm(self, frame: Any) -> bytes:
        samples = int(getattr(frame, "samples", 0))
        if samples < 0:
            raise AudioError("invalid decoded sample count")
        byte_count = samples * SAMPLE_WIDTH
        if byte_count > FRAME_SAMPLES * SAMPLE_WIDTH * 8:
            raise AudioError("decoded frame too large")
        planes = getattr(frame, "planes", None)
        if not planes:
            raise AudioError("decoded frame has no planes")
        raw = bytes(planes[0])
        if len(raw) < byte_count:
            raise AudioError("decoded frame truncated")
        return raw[:byte_count]

    def decode(self, payload: bytes) -> bytes:
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise AudioError("payload must be bytes")
        payload = bytes(payload)
        if not payload:
            raise AudioError("empty Opus packet")
        av = self._av
        try:
            packet = av.Packet(payload)
            frames = self._codec.decode(packet)
            out = bytearray()
            for frame in frames:
                for resampled in self._resampler.resample(frame):
                    out.extend(self._frame_pcm(resampled))
        except AudioError:
            raise
        except Exception as exc:
            raise AudioError("Opus decode failed") from exc
        if len(out) > MAX_PCM_BYTES:
            raise AudioError("decoded audio too large")
        return bytes(out)

    def reset(self) -> None:
        self._codec = self._create_codec()
        self._resampler = self._create_resampler()


def create_opus_decoder(av_module: Any = None) -> "_OpusDecoder":
    """Create a decoder, preferring PyAV's bundled FFmpeg when available."""

    return _OpusDecoder(backend_factory=_lazy_pyav_backend_factory(av_module))


def _lazy_pyav_backend_factory(av_module: Any = None) -> Callable[[], DecoderBackend]:
    def factory() -> DecoderBackend:
        return _PyAvBackend(av_module)

    return factory


class _OpusDecoder:
    """Stateful stream decoder with a lazily created backend."""

    def __init__(self, backend: Optional[DecoderBackend] = None,
                 backend_factory: Optional[Callable[[], DecoderBackend]] = None) -> None:
        if backend is not None and backend_factory is not None:
            raise ValueError("pass either backend or backend_factory")
        self._backend = backend
        self._factory = backend_factory
        self._started = backend is not None

    @property
    def available(self) -> bool:
        if self._started:
            return True
        try:
            self._ensure()
            return True
        except DecoderUnavailable:
            return False

    def _ensure(self) -> DecoderBackend:
        if not self._started:
            if self._factory is None:
                raise DecoderUnavailable("no decoder backend configured")
            self._backend = self._factory()
            self._started = True
        assert self._backend is not None
        return self._backend

    def decode(self, payload: bytes) -> bytes:
        backend = self._ensure()
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise AudioError("payload must be bytes")
        payload = bytes(payload)
        if not payload or len(payload) > 120:
            raise AudioError("Opus packet must be 1..120 bytes")
        pcm = backend.decode(payload)
        if not isinstance(pcm, (bytes, bytearray, memoryview)):
            raise AudioError("decoder returned non-bytes")
        pcm = bytes(pcm)
        if len(pcm) % SAMPLE_WIDTH:
            raise AudioError("decoded PCM is not 16-bit aligned")
        if len(pcm) > MAX_PCM_BYTES:
            raise AudioError("decoded audio too large")
        return pcm

    def reset(self) -> None:
        if self._started and self._backend is not None:
            self._backend.reset()
        elif self._factory is not None:
            self._backend = None
            self._started = False


def normalize_gain(gain_db: float) -> float:
    if isinstance(gain_db, bool) or not isinstance(gain_db, (int, float)):
        raise AudioError("gain must be numeric")
    gain_db = float(gain_db)
    if not math.isfinite(gain_db) or gain_db < -60.0 or gain_db > 30.0:
        raise AudioError("gain must be between -60 and +30 dB")
    return gain_db


def normalize_limit(limit: float) -> float:
    if isinstance(limit, bool) or not isinstance(limit, (int, float)):
        raise AudioError("limit must be numeric")
    limit = float(limit)
    if not math.isfinite(limit) or limit <= 0.0 or limit > 1.0:
        raise AudioError("limit must be in (0, 1]")
    return limit


class AudioProcessor:
    """Adjustable gain with a hard peak limiter, operating on s16le mono PCM."""

    def __init__(self, gain_db: float = 0.0, limit: float = 0.95) -> None:
        self.gain_db = normalize_gain(gain_db)
        self.limit = normalize_limit(limit)
        self._gain = 10.0 ** (self.gain_db / 20.0)
        self._ceiling = int(round(32767.0 * self.limit))
        self._floor = -self._ceiling

    def process(self, pcm: bytes) -> bytes:
        if not isinstance(pcm, (bytes, bytearray, memoryview)):
            raise AudioError("PCM must be bytes")
        pcm = bytes(pcm)
        if len(pcm) % SAMPLE_WIDTH:
            raise AudioError("PCM must be 16-bit aligned")
        if len(pcm) > MAX_PCM_BYTES:
            raise AudioError("PCM too large")
        if not pcm:
            return b""
        from .arrays import np

        raw = np.frombuffer(pcm, dtype="<i2")
        if self._gain == 1.0:
            if int(raw.min()) >= self._floor and int(raw.max()) <= self._ceiling:
                return pcm
            return np.clip(raw, self._floor, self._ceiling).tobytes()
        samples = raw.astype(np.float64)
        scaled = np.round(samples * self._gain)
        np.clip(scaled, self._floor, self._ceiling, out=scaled)
        return scaled.astype("<i2").tobytes()


def validate_pcm(pcm: bytes) -> bytes:
    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise AudioError("PCM must be bytes")
    pcm = bytes(pcm)
    if len(pcm) % SAMPLE_WIDTH:
        raise AudioError("PCM must be 16-bit aligned")
    if len(pcm) > MAX_PCM_BYTES:
        raise AudioError("PCM too large")
    return pcm


def pcm_to_wav_bytes(pcm: bytes) -> bytes:
    pcm = validate_pcm(pcm)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


def write_wav(path: str, pcm: bytes) -> None:
    pcm = validate_pcm(pcm)
    with wave.open(path, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)


__all__ = [
    "AudioError",
    "AudioProcessor",
    "DecoderBackend",
    "DecoderUnavailable",
    "FRAME_BYTES",
    "FRAME_MS",
    "FRAME_SAMPLES",
    "MAX_PCM_BYTES",
    "SAMPLE_RATE",
    "create_opus_decoder",
    "normalize_gain",
    "normalize_limit",
    "pcm_to_wav_bytes",
    "validate_pcm",
    "write_wav",
]
