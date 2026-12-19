import math
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest

from bridge.voice_level import VoiceMeter, pcm_level


def _silence(samples=320):
    return bytes(samples * 2)


def _tone(db, samples=320, frequency=440.0, rate=16000):
    rms = 32768.0 * (10.0 ** (db / 20.0))
    amplitude = rms * math.sqrt(2.0)
    values = []
    for index in range(samples):
        value = int(round(amplitude * math.sin(2.0 * math.pi * frequency * index / rate)))
        values.append(max(-32768, min(32767, value)))
    return struct.pack(f"<{samples}h", *values)


class _Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class _Decoder:
    def __init__(self, pcm=b"", error=None):
        self.pcm = pcm
        self.error = error
        self.calls = []

    def decode(self, payload):
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        return self.pcm


class _Factory:
    def __init__(self, *decoders):
        self.decoders = list(decoders)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if not self.decoders:
            raise RuntimeError("no decoder")
        item = self.decoders.pop(0) if len(self.decoders) > 1 else self.decoders[0]
        if isinstance(item, BaseException):
            raise item
        return item


class PcmLevelTests(unittest.TestCase):
    def test_silence_is_zero(self):
        self.assertEqual(pcm_level(_silence()), 0.0)
        self.assertEqual(pcm_level(b""), 0.0)

    def test_loud_tone_is_one(self):
        self.assertAlmostEqual(pcm_level(_tone(-16.0)), 1.0, delta=0.02)
        self.assertEqual(pcm_level(_tone(-6.0)), 1.0)
        self.assertEqual(pcm_level(_tone(0.0)), 1.0)

    def test_linear_between_floor_and_ceiling(self):
        self.assertAlmostEqual(pcm_level(_tone(-34.0)), 0.5, delta=0.02)
        self.assertAlmostEqual(pcm_level(_tone(-43.0)), 0.25, delta=0.03)
        self.assertNotAlmostEqual(pcm_level(_tone(-34.0)), 0.0, delta=0.1)

    def test_below_floor_is_zero(self):
        self.assertEqual(pcm_level(_tone(-60.0)), 0.0)
        self.assertEqual(pcm_level(_tone(-80.0)), 0.0)

    def test_odd_pcm_is_rejected(self):
        with self.assertRaises(ValueError):
            pcm_level(b"\x01\x02\x03")


class VoiceMeterTests(unittest.TestCase):
    def meter(self, pcm=b"", clock=None):
        decoder = _Decoder(pcm)
        clock = clock if clock is not None else _Clock()
        emitted = []
        meter = VoiceMeter(
            emitted.append,
            decoder_factory=_Factory(decoder),
            clock=clock,
        )
        return meter, decoder, emitted, clock

    def test_silence_emits_zero(self):
        meter, decoder, emitted, _ = self.meter(_silence())
        meter.feed(b"\x01")
        self.assertEqual(decoder.calls, [b"\x01"])
        self.assertEqual(emitted, [0.0])

    def test_loud_tone_emits_about_one(self):
        meter, _, emitted, _ = self.meter(_tone(-6.0))
        meter.feed(b"\x01")
        self.assertEqual(emitted, [1.0])

    def test_keeps_loudest_and_emits_at_most_every_50_ms(self):
        clock = _Clock(0.0)
        loud = _tone(-16.0)
        medium = _tone(-34.0)
        quiet = _silence()
        decoder = _Decoder(loud)
        emitted = []
        meter = VoiceMeter(emitted.append, decoder_factory=_Factory(decoder), clock=clock)
        meter.feed(b"a")
        self.assertEqual(emitted, [1.0])
        clock.now = 0.01
        decoder.pcm = medium
        meter.feed(b"b")
        self.assertEqual(len(emitted), 1)
        clock.now = 0.02
        decoder.pcm = loud
        meter.feed(b"c")
        clock.now = 0.03
        decoder.pcm = quiet
        meter.feed(b"d")
        self.assertEqual(len(emitted), 1)
        clock.now = 0.05
        meter.feed(b"e")
        self.assertEqual(len(emitted), 2)
        self.assertAlmostEqual(emitted[1], 1.0, delta=0.02)
        clock.now = 0.06
        decoder.pcm = medium
        meter.feed(b"f")
        self.assertEqual(len(emitted), 2)
        clock.now = 0.10
        meter.feed(b"g")
        self.assertEqual(len(emitted), 3)
        self.assertAlmostEqual(emitted[2], 0.5, delta=0.02)

    def test_broken_decoder_switches_off_until_reset(self):
        broken = _Decoder(error=RuntimeError("decode failed"))
        good = _Decoder(_silence())
        factory = _Factory(broken, good)
        emitted = []
        clock = _Clock()
        meter = VoiceMeter(emitted.append, decoder_factory=factory, clock=clock)
        meter.feed(b"\x01")
        meter.feed(b"\x02")
        self.assertEqual(emitted, [])
        self.assertEqual(broken.calls, [b"\x01"])
        meter.reset()
        clock.now = 1.0
        meter.feed(b"\x03")
        self.assertEqual(emitted, [0.0])
        self.assertEqual(good.calls, [b"\x03"])
        self.assertEqual(factory.calls, 2)

    def test_factory_error_is_silent(self):
        factory = _Factory(RuntimeError("no backend"))
        emitted = []
        meter = VoiceMeter(emitted.append, decoder_factory=factory)
        meter.feed(b"\x01")
        meter.feed(b"\x02")
        self.assertEqual(emitted, [])
        self.assertEqual(factory.calls, 1)

    def test_bad_decoder_output_switches_off(self):
        for pcm in (b"\x01", None, "nope"):
            with self.subTest(pcm=pcm):
                meter, _, emitted, _ = self.meter(pcm)
                meter.feed(b"\x01")
                self.assertEqual(emitted, [])

    def test_emit_and_clock_errors_never_escape(self):
        def bad_emit(level):
            raise RuntimeError("ui gone")

        meter = VoiceMeter(bad_emit, decoder_factory=_Factory(_Decoder(_silence())))
        meter.feed(b"\x01")

        class BadClock:
            def __call__(self):
                raise RuntimeError("no clock")

        emitted = []
        meter = VoiceMeter(
            emitted.append, decoder_factory=_Factory(_Decoder(_silence())), clock=BadClock()
        )
        meter.feed(b"\x01")
        self.assertEqual(emitted, [])

    def test_each_meter_uses_its_own_decoder(self):
        first_decoder = _Decoder(_silence())
        second_decoder = _Decoder(_tone(-6.0))
        first = VoiceMeter(
            lambda level: None, decoder_factory=_Factory(first_decoder), clock=_Clock()
        )
        second = VoiceMeter(
            lambda level: None, decoder_factory=_Factory(second_decoder), clock=_Clock()
        )
        first.feed(b"\x01")
        second.feed(b"\x01")
        self.assertEqual(first_decoder.calls, [b"\x01"])
        self.assertEqual(second_decoder.calls, [b"\x01"])

    def test_reset_starts_new_recording(self):
        clock = _Clock(0.0)
        emitted = []
        decoder = _Decoder(_tone(-6.0))
        meter = VoiceMeter(emitted.append, decoder_factory=_Factory(decoder), clock=clock)
        meter.feed(b"\x01")
        self.assertEqual(emitted, [1.0])
        clock.now = 0.01
        decoder.pcm = _silence()
        meter.feed(b"\x02")
        self.assertEqual(emitted, [1.0])
        meter.reset()
        meter.feed(b"\x03")
        self.assertEqual(emitted, [1.0, 0.0])

    def test_rejects_non_callable_arguments(self):
        with self.assertRaises(TypeError):
            VoiceMeter(None)
        with self.assertRaises(TypeError):
            VoiceMeter(lambda level: None, decoder_factory=None)
        with self.assertRaises(TypeError):
            VoiceMeter(lambda level: None, clock=None)


if __name__ == "__main__":
    unittest.main()
