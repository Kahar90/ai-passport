"""The computer's own microphone, in the form that the Passport's recordings have.

The rest of Passport takes 60 ms Opus packets of 16 kHz mono sound. Sending the
PC's sound through the same door means one way to dictate, not two.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, List, Optional

from .arrays import np
from .audio import FRAME_BYTES, FRAME_MS, SAMPLE_RATE
from .room import Room

BIT_RATE = 16000  # 120 bytes in 60 ms, the most that a packet may hold
BLOCK_MS = 20
DELAY_SAMPLES = 104  # what comes out of Opus is 6.5 ms late
# Speech is louder than this, and much louder than the quietest moment so far.
SPEECH_RMS = 120.0
SPEECH_OVER_ROOM = 3.0
# Two loud blocks in a row: a key click is one.
SPEECH_BLOCKS = 2
# A muted microphone gives zeros, or a few steps of noise. A silent room gives more.
SILENT_PEAK = 4


class MicError(RuntimeError):
    """The microphone can't be opened."""


def _mapper(sd: Any) -> Optional[int]:
    """The device that always means Windows's current default microphone.

    PortAudio lists the devices once, so a headset plugged in later would be missed.
    """

    try:
        for index, device in enumerate(sd.query_devices()):
            if device["max_input_channels"] > 0 and "Sound Mapper" in device["name"]:
                return index
    except Exception:
        pass
    return None


def available() -> bool:
    """Whether Windows has a microphone at all. Opens nothing."""
    try:
        import sounddevice as sd

        return any(device["max_input_channels"] > 0 and "Sound Mapper" not in device["name"]
                   for device in sd.query_devices())
    except Exception:
        return False


def open_stream(callback: Callable[..., None]) -> Any:
    import sounddevice as sd

    def attempt() -> Any:
        stream = sd.RawInputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", device=_mapper(sd),
            blocksize=SAMPLE_RATE * BLOCK_MS // 1000, callback=callback,
        )
        stream.start()
        return stream

    try:
        return attempt()
    except Exception:
        # The list of devices can be from before a headset came or went. A new one takes 0.2 s,
        # so the log says why this opening was slow.
        print("event mic_devices_again 1", flush=True)
        sd._terminate()
        sd._initialize()
        return attempt()


class PcMic:
    """Gives every block of sound to ``on_sound`` until stop(). One use each."""

    def __init__(
        self, on_sound: Callable[[bytes], None], open_stream: Optional[Callable[..., Any]] = None
    ) -> None:
        self._on_sound = on_sound
        self._open = open_stream or globals()["open_stream"]
        self._stream: Any = None
        self._running = True
        self._loud = 0
        self._room = 0.0
        self._quiet = Room()
        self.delay = 0.06  # how old sound can be when it arrives
        self.speech = False
        self.peak = 0

    def start(self) -> None:
        try:
            self._stream = self._open(self._block)
            self.delay = float(getattr(self._stream, "latency", 0.04)) + BLOCK_MS / 1000
        except Exception as exc:
            raise MicError(type(exc).__name__) from exc

    @property
    def quiet_blocks(self) -> int:
        """Blocks in a row, up to now, with nothing but the quiet room in them."""
        return self._quiet.still

    def _block(self, data: Any, _frames: int, _time: Any, _status: Any) -> None:
        if not self._running:
            return
        sound = bytes(data)
        samples = np.frombuffer(sound, dtype="<i2").astype("float32")
        if samples.size:
            self.peak = max(self.peak, int(np.abs(samples).max()))
            level = float(np.sqrt(np.mean(samples * samples)))
            if level:  # some microphones start with zeros
                self._room = min(self._room or level, level)
            loud = level >= max(SPEECH_RMS, self._room * SPEECH_OVER_ROOM)
            self._loud = self._loud + 1 if loud else 0
            self._quiet.hear(sound)
            if self._loud >= SPEECH_BLOCKS:
                self.speech = True
        self._on_sound(sound)

    def stop(self) -> None:
        """No sound arrives any more once this returns. Closing goes on by itself."""
        self._running = False
        stream, self._stream = self._stream, None
        if stream is None:
            return

        def close() -> None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

        threading.Thread(target=close, name="passport-mic-close", daemon=True).start()


class OpusFrames:
    """Turns sound into packets like the Passport's."""

    def __init__(self) -> None:
        import av

        self._av = av
        self._rest = bytearray()
        self._at = 0
        codec = av.CodecContext.create("libopus", "w")
        codec.sample_rate = SAMPLE_RATE
        codec.layout = "mono"
        codec.format = "s16"
        codec.bit_rate = BIT_RATE
        codec.options = {"frame_duration": str(FRAME_MS), "vbr": "off", "application": "voip"}
        codec.open()
        self._codec = codec

    def feed(self, sound: bytes) -> List[bytes]:
        self._rest += sound
        packets: List[bytes] = []
        while len(self._rest) >= FRAME_BYTES:
            packets += self._encode(bytes(self._rest[:FRAME_BYTES]))
            del self._rest[:FRAME_BYTES]
        return packets

    @property
    def samples(self) -> int:
        """How much sound came in, and with it the moment by which the receiver is late."""
        return self._at + len(self._rest) // 2 + DELAY_SAMPLES

    def finish(self) -> List[bytes]:
        """The last packets, with silence behind a frame that isn't full."""
        packets: List[bytes] = []
        if self._rest:
            packets += self._encode(bytes(self._rest.ljust(FRAME_BYTES, b"\0")))
            self._rest.clear()
        return packets + [bytes(packet) for packet in self._codec.encode(None)]

    def _encode(self, sound: bytes) -> List[bytes]:
        samples = np.frombuffer(sound, dtype="<i2").reshape(1, -1)
        frame = self._av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
        frame.sample_rate = SAMPLE_RATE
        frame.pts = self._at
        self._at += samples.shape[1]
        return [bytes(packet) for packet in self._codec.encode(frame)]


__all__ = ["MicError", "OpusFrames", "PcMic", "SILENT_PEAK", "available", "open_stream"]
