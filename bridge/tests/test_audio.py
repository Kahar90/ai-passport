import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import struct
import tempfile
import unittest
import wave

from bridge import audio
from bridge.audio import (
    FRAME_BYTES,
    FRAME_MS,
    AudioError,
    AudioProcessor,
    DecoderUnavailable,
    MAX_PCM_BYTES,
    SAMPLE_RATE,
    _OpusDecoder,
    create_opus_decoder,
    normalize_gain,
    normalize_limit,
    pcm_to_wav_bytes,
    validate_pcm,
    write_wav,
)


class FakeFrame:
    def __init__(self, samples, raw):
        self.samples = samples
        self.planes = [raw]


class FakeResampler:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def resample(self, frame):
        return [FakeFrame(960, b"\x01\x00" * 960)]


class FakeCodec:
    def __init__(self, fail_decode=False):
        self.fail_decode = fail_decode

    def decode(self, packet):
        if self.fail_decode:
            raise RuntimeError("decode failed")
        return [object()]


class FakeCodecContextFactory:
    names = []

    def create(self, name, mode):
        self.names.append(name)
        if name != "libopus":
            raise ValueError("codec unavailable")
        return FakeCodec()


class FakeAvModule:
    def __init__(self):
        self.context = FakeCodecContextFactory()
        self.CodecContext = self.context
        self.AudioResampler = FakeResampler
        self.Packet = lambda payload: payload


class FakeAvModuleNoLibopus:
    def __init__(self):
        class Context:
            def create(self, name, mode):
                if name != "opus":
                    raise ValueError("missing")
                return FakeCodec()

        self.CodecContext = Context()
        self.AudioResampler = FakeResampler
        self.Packet = lambda payload: payload


class FakeAvModuleBroken:
    def __init__(self):
        class Context:
            def create(self, name, mode):
                raise ValueError("no decoder")

        self.CodecContext = Context()
        self.AudioResampler = FakeResampler
        self.Packet = lambda payload: payload


class FakeBackend:
    def __init__(self, pcm=b"\x01\x00" * 4, fail=False):
        self.pcm = pcm
        self.fail = fail
        self.resets = 0
        self.decodes = 0

    def decode(self, payload):
        if self.fail:
            raise AudioError("backend failed")
        self.decodes += 1
        return self.pcm

    def reset(self):
        self.resets += 1


class CreateOpusDecoderTests(unittest.TestCase):
    def test_a_recording_takes_one_thread_not_one_for_each_core(self):
        try:
            import av
        except ImportError:
            self.skipTest("PyAV is not installed")
        backend = audio._PyAvBackend(av)
        backend.reset()
        self.assertEqual(backend._resampler.threads, 1)

    def test_create_opus_decoder_does_not_treat_factory_as_backend(self):
        av = FakeAvModule()
        decoder = create_opus_decoder(av)
        self.assertTrue(decoder.available)
        pcm = decoder.decode(b"\x01\x02")
        self.assertEqual(len(pcm), 960 * 2)
        self.assertEqual(av.context.names, ["libopus"])
        decoder.reset()
        self.assertEqual(len(decoder.decode(b"\x03")), 1920)

    def test_falls_back_to_opus_codec_name(self):
        decoder = create_opus_decoder(FakeAvModuleNoLibopus())
        self.assertTrue(decoder.available)
        self.assertEqual(len(decoder.decode(b"\x01")), 1920)

    def test_broken_av_module_reports_unavailable(self):
        decoder = create_opus_decoder(FakeAvModuleBroken())
        self.assertFalse(decoder.available)
        with self.assertRaises(DecoderUnavailable):
            decoder.decode(b"\x01")

    def test_lazy_factory_not_called_until_use(self):
        calls = []
        backend = FakeBackend()

        def factory():
            calls.append(1)
            return backend

        decoder = _OpusDecoder(backend_factory=factory)
        self.assertEqual(calls, [])
        self.assertEqual(decoder.decode(b"\x01\x02"), backend.pcm)
        self.assertEqual(calls, [1])
        decoder.reset()
        self.assertEqual(backend.resets, 1)

    def test_backend_and_factory_are_exclusive(self):
        with self.assertRaises(ValueError):
            _OpusDecoder(backend=FakeBackend(), backend_factory=lambda: FakeBackend())


class DecoderValidationTests(unittest.TestCase):
    def test_payload_length_and_type_validation(self):
        decoder = _OpusDecoder(backend=FakeBackend())
        with self.assertRaises(AudioError):
            decoder.decode(b"")
        with self.assertRaises(AudioError):
            decoder.decode(b"x" * 121)
        with self.assertRaises(AudioError):
            decoder.decode("notbytes")
        self.assertEqual(len(decoder.decode(b"x" * 120)), 8)

    def test_backend_return_validation(self):
        decoder = _OpusDecoder(backend=FakeBackend(pcm="bad"))
        with self.assertRaises(AudioError):
            decoder.decode(b"\x01")
        decoder = _OpusDecoder(backend=FakeBackend(pcm=b"\x01\x02\x03"))
        with self.assertRaises(AudioError):
            decoder.decode(b"\x01")
        decoder = _OpusDecoder(backend=FakeBackend(pcm=b"\x00" * (MAX_PCM_BYTES + 2)))
        with self.assertRaises(AudioError):
            decoder.decode(b"\x01")

    def test_backend_error_is_propagated(self):
        decoder = _OpusDecoder(backend=FakeBackend(fail=True))
        with self.assertRaises(AudioError):
            decoder.decode(b"\x01")


class AudioProcessorTests(unittest.TestCase):
    def pcm(self, *values):
        return b"".join(struct.pack("<h", v) for v in values)

    def unpack(self, pcm):
        return list(struct.unpack("<" + "h" * (len(pcm) // 2), pcm))

    def test_gain_and_limiter(self):
        processor = AudioProcessor(gain_db=6.0206, limit=0.5)
        out = processor.process(self.pcm(1000, -1000, 30000, -32768))
        ceiling = int(round(32767.0 * 0.5))
        values = self.unpack(out)
        self.assertAlmostEqual(values[0], 2000, delta=2)
        self.assertAlmostEqual(values[1], -2000, delta=2)
        self.assertEqual(values[2], ceiling)
        self.assertEqual(values[3], -ceiling)

    def test_zero_gain_preserves_samples(self):
        processor = AudioProcessor(gain_db=0.0, limit=1.0)
        pcm = self.pcm(0, 1, -1, 32767, -32768)
        self.assertEqual(self.unpack(processor.process(pcm)), [0, 1, -1, 32767, -32767])

    def test_unity_gain_returns_in_range_input_unchanged_and_limits_peaks(self):
        processor = AudioProcessor()
        self.assertEqual(processor._gain, 1.0)
        quiet = self.pcm(0, 123, -456, 10000, -10000)
        self.assertIs(processor.process(quiet), quiet)
        loud = self.pcm(0, 32767, -32768)
        self.assertEqual(
            self.unpack(processor.process(loud)),
            [0, processor._ceiling, processor._floor],
        )

    def test_empty_and_unaligned(self):
        processor = AudioProcessor()
        self.assertEqual(processor.process(b""), b"")
        with self.assertRaises(AudioError):
            processor.process(b"\x00")
        with self.assertRaises(AudioError):
            processor.process("bad")
        with self.assertRaises(AudioError):
            processor.process(b"\x00" * (MAX_PCM_BYTES + 2))

    def test_normalization_bounds(self):
        self.assertEqual(normalize_gain(-60), -60.0)
        self.assertEqual(normalize_gain(30), 30.0)
        self.assertEqual(normalize_limit(1), 1.0)
        for bad in (-61, 31, float("nan"), float("inf"), True, "1"):
            with self.assertRaises(AudioError):
                normalize_gain(bad)
        for bad in (0, -0.1, 1.1, float("nan"), False, "0.5"):
            with self.assertRaises(AudioError):
                normalize_limit(bad)


class WavTests(unittest.TestCase):
    def test_pcm_to_wav_bytes_header(self):
        data = pcm_to_wav_bytes(b"\x01\x00" * 10)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "test.wav")
            with open(path, "wb") as handle:
                handle.write(data)
            with wave.open(path, "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertEqual(wav.getframerate(), SAMPLE_RATE)
                self.assertEqual(wav.readframes(10), b"\x01\x00" * 10)

    def test_write_wav_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.wav")
            write_wav(path, b"\x00\x00" * 5)
            self.assertTrue(os.path.isfile(path))
            with wave.open(path, "rb") as wav:
                self.assertEqual(wav.getnframes(), 5)
        with self.assertRaises(AudioError):
            validate_pcm(b"\x00")
        with self.assertRaises(AudioError):
            validate_pcm(b"\x00" * (MAX_PCM_BYTES + 2))

    def test_a_full_five_minute_recording_with_extra_frames_is_accepted(self):
        five_minutes_and_two_frames = FRAME_BYTES * (5 * 60 * 1000 // FRAME_MS + 2)
        validate_pcm(b"\x00" * five_minutes_and_two_frames)


if __name__ == "__main__":
    unittest.main()
