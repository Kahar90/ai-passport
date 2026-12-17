"""Cable output mode: decode Opus and feed an explicitly selected CABLE Input."""

from __future__ import annotations

import re
import threading
from typing import Any, Dict, List, Optional, Protocol, Sequence

from .protocol import TYPE_DONE, DictationStatus, status_packet

from .audio import (
    AudioError,
    AudioProcessor,
    FRAME_BYTES,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    validate_pcm,
)

PRIME_MS = 120
TAIL_MS = 60
PRIME_BYTES = SAMPLE_RATE * SAMPLE_WIDTH * PRIME_MS // 1000
TAIL_BYTES = SAMPLE_RATE * SAMPLE_WIDTH * TAIL_MS // 1000
_CABLE_INPUT_RE = re.compile(r"^cable input(?:\s*\([^()]*\)?)?$", re.IGNORECASE)
PREFERRED_HOSTAPI = "MME"


class AudioDeviceError(RuntimeError):
    """Raised when no valid CABLE Input output can be selected or used."""


def is_cable_input(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    return bool(_CABLE_INPUT_RE.match(name.strip()))


def _device_index(device: Dict[str, Any], position: int) -> int:
    value = device.get("index", position)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise AudioDeviceError("device index is not an integer") from exc


def select_cable_device(
    devices: Sequence[Dict[str, Any]],
    requested: Optional[str] = None,
) -> Dict[str, Any]:
    """Select an output-capable device named CABLE Input only."""

    if devices is None:
        raise AudioDeviceError("no audio devices reported")
    outputs: List[Dict[str, Any]] = []
    for position, device in enumerate(devices):
        if not isinstance(device, dict):
            continue
        try:
            channels = int(device.get("max_output_channels", 0))
        except (TypeError, ValueError):
            channels = 0
        if channels < 1:
            continue
        item = dict(device)
        item["index"] = _device_index(device, position)
        item["max_output_channels"] = channels
        outputs.append(item)

    if requested is not None:
        text = str(requested).strip()
        if not text:
            raise AudioDeviceError("empty audio device selection")
        matches: List[Dict[str, Any]] = []
        if text.isdigit():
            wanted = int(text)
            matches = [d for d in outputs if d["index"] == wanted]
        else:
            lowered = text.lower()
            matches = [
                d for d in outputs
                if isinstance(d.get("name"), str) and d["name"].strip().lower() == lowered
            ]
        if not matches:
            raise AudioDeviceError("selected audio output was not found")
        if len(matches) > 1:
            raise AudioDeviceError("audio device selection is ambiguous")
        chosen = matches[0]
        if not is_cable_input(chosen.get("name")):
            raise AudioDeviceError("selected output is not CABLE Input")
        return chosen

    candidates = [d for d in outputs if is_cable_input(d.get("name"))]
    if not candidates:
        raise AudioDeviceError("CABLE Input output not found")
    if len(candidates) > 1:
        candidates = [d for d in candidates if d.get("hostapi_name") == PREFERRED_HOSTAPI]
    if len(candidates) != 1:
        raise AudioDeviceError("multiple CABLE Input outputs found; select one explicitly")
    return candidates[0]


def query_output_devices(sd: Any) -> List[Dict[str, Any]]:
    """List sounddevice devices, each tagged with its host API name."""

    hostapis = [h.get("name") for h in sd.query_hostapis()]
    devices: List[Dict[str, Any]] = []
    for position, raw in enumerate(sd.query_devices()):
        device = dict(raw)
        device.setdefault("index", position)
        api = device.get("hostapi")
        if isinstance(api, int) and 0 <= api < len(hostapis):
            device["hostapi_name"] = hostapis[api]
        devices.append(device)
    return devices


class AudioOutput(Protocol):
    def start(self) -> None: ...

    def write_pcm(self, pcm: bytes) -> None: ...

    def drain(self) -> None: ...

    def abort(self) -> None: ...

    def close(self) -> None: ...


class SoundDeviceCableOutput:
    """Write 16 kHz mono s16 PCM to one validated CABLE Input index."""

    def __init__(self, device_index: int, *, device_name: Optional[str] = None) -> None:
        self._device_index = int(device_index)
        self._device_name = device_name
        self._stream: Any = None
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        try:
            import sounddevice as sd  # type: ignore
        except Exception as exc:
            raise AudioDeviceError("sounddevice is not installed") from exc
        try:
            devices = [dict(d) for d in sd.query_devices()]
        except Exception as exc:
            raise AudioDeviceError("sounddevice query failed") from exc
        chosen = select_cable_device(devices, str(self._device_index))
        if self._device_name is not None and chosen.get("name") != self._device_name:
            raise AudioDeviceError("CABLE Input selection changed")
        try:
            stream = sd.RawOutputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                device=self._device_index,
            )
            stream.start()
        except Exception as exc:
            raise AudioDeviceError("failed to open CABLE Input stream") from exc
        self._stream = stream
        self._started = True

    def write_pcm(self, pcm: bytes) -> None:
        pcm = validate_pcm(pcm)
        if not self._started or self._stream is None:
            raise AudioDeviceError("audio output is not started")
        try:
            self._stream.write(pcm)
        except Exception as exc:
            raise AudioDeviceError("CABLE Input write failed") from exc

    def drain(self) -> None:
        stream = self._stream
        if not self._started or stream is None:
            self._started = False
            self._stream = None
            return
        try:
            try:
                self._stream.write(b"\x00" * TAIL_BYTES)
            except Exception:
                pass
            try:
                stream.stop()
            finally:
                try:
                    stream.close()
                finally:
                    self._stream = None
                    self._started = False
        except Exception as exc:
            self._stream = None
            self._started = False
            raise AudioDeviceError("CABLE Input drain failed") from exc

    def abort(self) -> None:
        stream = self._stream
        self._stream = None
        self._started = False
        if stream is None:
            return
        try:
            abort = getattr(stream, "abort", None)
            if abort is not None:
                abort()
            else:
                stream.stop()
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def close(self) -> None:
        self.abort()


class CableSink:
    """Ordered Opus -> PCM -> gain/limit -> CABLE Input sink."""

    def __init__(
        self,
        decoder: Any,
        processor: AudioProcessor,
        output: AudioOutput,
        *,
        prime_bytes: int = PRIME_BYTES,
    ) -> None:
        if not isinstance(prime_bytes, int) or prime_bytes < 0 or prime_bytes % 2:
            raise ValueError("prime_bytes must be a non-negative even integer")
        if prime_bytes > SAMPLE_RATE * SAMPLE_WIDTH * 2:
            raise ValueError("prime_bytes is too large")
        self._decoder = decoder
        self._processor = processor
        self._output = output
        self._prime_bytes = prime_bytes
        self._active = False
        self._primed = False
        self._writes = 0

    @property
    def writes(self) -> int:
        return self._writes

    def begin(self) -> None:
        if self._active:
            self.abort()
        self._active = True
        self._primed = False
        self._writes = 0
        self._decoder.reset()

    def _ensure_primed(self) -> None:
        if self._primed:
            return
        self._output.start()
        if self._prime_bytes:
            self._output.write_pcm(b"\x00" * self._prime_bytes)
        self._primed = True

    def write(self, payload: bytes) -> None:
        if not self._active:
            self.begin()
        self._ensure_primed()
        pcm = self._decoder.decode(payload)
        processed = self._processor.process(pcm)
        if processed:
            self._output.write_pcm(processed)
            self._writes += 1

    def flush(self) -> None:
        if not self._active and not self._primed:
            return
        try:
            self._output.drain()
        finally:
            self._active = False
            self._primed = False
            self._decoder.reset()

    def abort(self) -> None:
        self._active = False
        self._primed = False
        try:
            self._output.abort()
        finally:
            self._decoder.reset()


class CableControl:
    """Hold the configured shortcut while relaying outbound BLE packets."""

    def __init__(
        self, key_controller: Any, outbound: Any, on_dictation_status: Any = None
    ) -> None:
        self._key = key_controller
        self._outbound = outbound
        self._on_dictation_status = on_dictation_status
        self._session_lock = threading.Lock()
        self._session: Optional[int] = None
        self.presses = 0
        self.releases = 0
        self.aborts = 0

    def press(self) -> None:
        self._key.press()
        self.presses += 1

    def release(self) -> None:
        self._key.release()
        self.releases += 1
        with self._session_lock:
            session = self._session
            self._session = None
        if session is not None:
            self._outbound.send(status_packet(session, DictationStatus.SENT))
            if self._on_dictation_status is not None:
                try:
                    self._on_dictation_status(DictationStatus.SENT)
                except Exception:
                    pass

    def abort(self) -> None:
        with self._session_lock:
            self._session = None
        try:
            self._key.abort()
        finally:
            self.aborts += 1

    def force_release(self) -> None:
        with self._session_lock:
            self._session = None
        self._key.force_release()

    def link_lost(self) -> None:
        with self._session_lock:
            self._session = None
        self._key.force_release()

    def send(self, packet: Any) -> None:
        if getattr(packet, "type", None) == TYPE_DONE:
            with self._session_lock:
                self._session = packet.session
        self._outbound.send(packet)


__all__ = [
    "AudioDeviceError",
    "AudioOutput",
    "CableControl",
    "CableSink",
    "FRAME_BYTES",
    "SoundDeviceCableOutput",
    "is_cable_input",
    "select_cable_device",
]
