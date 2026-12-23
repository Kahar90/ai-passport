import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from random import Random
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.arrays import np
from bridge.audio import AudioError
from bridge.direct import DirectControl, DirectPipeline, DirectSink
from bridge.room import Room
from bridge.fast import (
    FAIL_EMPTY_RESULT, FAIL_POWER, FAIL_WORKER_LOAD, FastDictation, _join_tail,
)
from bridge.status import status_from_direct_event
from bridge.worker import WorkerCancelled, WorkerError, WorkerSettings

MODEL_PATH = os.path.abspath("model.gguf")
SAMPLE_FRAMES = 960  # 60 ms at 16 kHz
S = bytes([1])
Z = bytes([0])
Q = bytes([2])
W = bytes([3])  # a whisper: below the level of a quiet room's limit, above the room


class FakeDecoder:
    def __init__(self, fail=False):
        self.fail = fail
        self.resets = 0
        self.decodes = 0
        self.payloads = []

    def reset(self):
        self.resets += 1

    def decode(self, payload):
        if self.fail:
            raise AudioError("bad frame")
        self.decodes += 1
        self.payloads.append(bytes(payload))
        marker = payload[0] if payload else 0
        value = {S[0]: 2000, Q[0]: 30, W[0]: 90, Z[0]: 0}.get(marker, 1000)
        return struct.pack("<h", value) * SAMPLE_FRAMES


class FakeWorker:
    def __init__(self, exe=""):
        self.exe = exe
        self.ensure_calls = []
        self.runs = []
        self.closed = 0
        self.interrupted = 0
        self.load_error = None
        self.error_on_run = None
        self.error = None
        self.responses = None
        self.block = False
        self.release = threading.Event()
        self.run_started = threading.Event()
        self.closed_event = threading.Event()

    def ensure_loaded(self, model_path, *, gpu_device=None, cancel_event=None, poll=None):
        self.gpu_device = gpu_device
        self.ensure_calls.append(model_path)
        if poll is not None:
            poll()
        if self.load_error is not None:
            raise self.load_error

    def transcribe(
        self,
        pcm_f32,
        *,
        vocabulary=(),
        audio_seconds=None,
        timeout=None,
        cancel_event=None,
        poll=None,
    ):
        self.runs.append(
            {
                "pcm": bytes(pcm_f32),
                "vocabulary": tuple(vocabulary),
                "audio_seconds": audio_seconds,
                "timeout": timeout,
            }
        )
        self.run_started.set()
        index = len(self.runs)
        if poll is not None:
            poll()
        if self.block:
            while not self.release.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    raise WorkerCancelled("cancelled")
                if poll is not None:
                    poll()
                time.sleep(0.01)
            if cancel_event is not None and cancel_event.is_set():
                raise WorkerCancelled("cancelled")
        else:
            if poll is not None:
                poll()
        if self.error_on_run is not None and index == self.error_on_run:
            raise self.error or WorkerError("run failed")
        if self.responses is not None and index - 1 < len(self.responses):
            return self.responses[index - 1]
        return "s%d" % index

    def close(self):
        self.closed += 1
        self.closed_event.set()

    def interrupt(self):
        self.interrupted += 1


class WorkerFactory:
    def __init__(self, **config):
        self.config = config
        self.instances = []

    def __call__(self, exe):
        worker = FakeWorker(exe)
        for key, value in self.config.items():
            setattr(worker, key, value)
        self.instances.append(worker)
        return worker


class FakeTranscriber:
    def __init__(self, text="fallback", error=None):
        self.text = text
        self.error = error
        self.paths = []
        self.existed = []

    def transcribe(self, path):
        self.paths.append(path)
        self.existed.append(os.path.isfile(path))
        if self.error is not None:
            raise self.error
        return self.text


class FakePaster:
    def __init__(self, error=None):
        self.error = error
        self.texts = []

    def paste(self, text):
        if self.error is not None:
            raise self.error
        self.texts.append(text)


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakePolisher:
    def __init__(self, result="POLISHED"):
        self.result = result
        self.inputs = []

    def polish(self, text):
        self.inputs.append(text)
        return self.result


class FakeOutbound:
    def __init__(self):
        self.sent = []

    def send(self, packet):
        self.sent.append(packet)


def speech(count):
    return [S] * count


def silence(count):
    return [Z] * count


def quiet(count):
    return [Q] * count


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class FastDictationTests(unittest.TestCase):
    def build_engine(
        self,
        *,
        power_check=None,
        settings_loader=None,
        factory=None,
        **kwargs,
    ):
        self.decoders = []

        def make_decoder():
            decoder = FakeDecoder()
            self.decoders.append(decoder)
            return decoder

        factory = factory if factory is not None else WorkerFactory()
        self.factory = factory
        settings_loader = settings_loader or (
            lambda: WorkerSettings(MODEL_PATH, ("KPro",))
        )
        power_check = power_check or (lambda: True)
        kwargs.setdefault("keep_awake_seconds", 1e9)  # only its own test wants these runs
        engine = FastDictation(
            "C:/Apps/Minutes.exe",
            decoder_factory=make_decoder,
            settings_loader=settings_loader,
            power_check=power_check,
            worker_factory=factory,
            **kwargs,
        )
        self.addCleanup(engine.close)
        return engine

    def run_session(self, engine, frames, timeout=5.0):
        session = engine.begin_session()
        for frame in frames:
            session.append(frame)
        session.finalize()
        return session, session.wait_result(timeout)

    @mock.patch("bridge.fast.AHEAD_FROM_SECONDS", 1e9)  # only the cuts matter here
    def test_lazy_load_early_run_before_release_and_final_tail(self):
        engine = self.build_engine()
        self.assertEqual(self.factory.instances, [])
        session = engine.begin_session()
        self.assertEqual(len(self.decoders), 1)
        for frame in speech(68) + silence(4):
            session.append(frame)
        self.assertTrue(wait_until(lambda: bool(self.factory.instances), 3.0))
        worker = self.factory.instances[0]
        self.assertTrue(worker.run_started.wait(3.0))
        self.assertEqual(worker.ensure_calls, [MODEL_PATH])
        self.assertEqual(len(worker.runs), 1)
        self.assertFalse(session.is_terminal())
        for frame in speech(10):
            session.append(frame)
        session.finalize()
        result = session.wait_result(3.0)
        self.assertEqual(result, "s1 s2")
        self.assertEqual(len(worker.ensure_calls), 1)
        self.assertEqual(len(self.decoders), 1)
        self.assertEqual(self.decoders[0].payloads[0], S)

    def test_reuses_worker_across_presses_with_a_new_decoder(self):
        engine = self.build_engine()
        _, first = self.run_session(engine, speech(5))
        self.assertEqual(first, "s1")
        worker = self.factory.instances[0]
        self.assertEqual(len(worker.ensure_calls), 1)
        self.assertEqual(worker.closed, 0)
        _, second = self.run_session(engine, speech(3))
        self.assertEqual(second, "s2")
        self.assertEqual(len(self.factory.instances), 1)
        self.assertEqual(worker.ensure_calls, [MODEL_PATH])
        self.assertEqual(len(self.decoders), 2)
        self.assertIsNot(self.decoders[0], self.decoders[1])
        self.assertNotEqual(self.decoders[0].payloads, [])
        self.assertNotEqual(self.decoders[1].payloads, [])
        engine.close()
        self.assertGreaterEqual(worker.closed, 1)

    def test_changing_gpu_rechecks_device_before_reusing_model(self):
        settings = [WorkerSettings(MODEL_PATH)]
        factory = WorkerFactory()
        engine = self.build_engine(factory=factory, settings_loader=lambda: settings[0])
        self.run_session(engine, speech(3))
        key = '["vulkan","id","first"]'
        settings[0] = WorkerSettings(MODEL_PATH, gpu_device=key)
        self.run_session(engine, speech(3))
        self.assertEqual(len(factory.instances), 2)
        self.assertGreaterEqual(factory.instances[0].closed, 1)
        self.assertEqual(factory.instances[1].gpu_device, key)

    def test_only_known_ac_with_compatible_settings_uses_worker(self):
        for power in (False, None):
            with self.subTest(power=power):
                factory = WorkerFactory()
                engine = self.build_engine(
                    factory=factory, power_check=lambda value=power: value
                )
                session, result = self.run_session(engine, speech(3))
                self.assertIsNone(result)
                self.assertEqual(factory.instances, [])
                self.assertFalse(engine.warm)
                self.assertTrue(session.is_terminal())
                self.assertFalse(session.is_cancelled())

        for loader in (
            lambda: None,
            lambda: (_ for _ in ()).throw(RuntimeError("bad settings")),
        ):
            with self.subTest(loader=loader):
                factory = WorkerFactory()
                engine = self.build_engine(factory=factory, settings_loader=loader)
                _, result = self.run_session(engine, speech(3))
                self.assertIsNone(result)
                self.assertEqual(factory.instances, [])

        factory = WorkerFactory()
        engine = self.build_engine(factory=factory, settings_loader=lambda: None)
        _, result = self.run_session(engine, speech(2))
        self.assertIsNone(result)
        self.assertEqual(factory.instances, [])

    def test_idle_expiry_closes_worker_and_next_press_reloads(self):
        factory = WorkerFactory()
        engine = self.build_engine(
            factory=factory, idle_seconds=0.15, power_interval=5.0
        )
        _, result = self.run_session(engine, speech(2))
        self.assertEqual(result, "s1")
        worker = factory.instances[0]
        self.assertTrue(worker.closed_event.wait(2.0))
        self.assertFalse(engine.warm)
        _, result = self.run_session(engine, speech(2))
        self.assertEqual(result, "s1")
        self.assertEqual(len(factory.instances), 2)

    def test_periodic_power_check_closes_worker_on_unplug_or_unknown(self):
        for off_value in (False, None):
            with self.subTest(off_value=off_value):
                state = {"ac": True}
                calls = []

                def power():
                    calls.append(state["ac"])
                    return state["ac"]

                factory = WorkerFactory()
                engine = self.build_engine(
                    factory=factory,
                    power_check=power,
                    power_interval=0.08,
                    idle_seconds=10.0,
                )
                _, result = self.run_session(engine, speech(2))
                self.assertEqual(result, "s1")
                worker = factory.instances[0]
                self.assertTrue(wait_until(lambda: len(calls) >= 2, 2.0))
                self.assertEqual(worker.closed, 0)
                state["ac"] = off_value
                self.assertTrue(worker.closed_event.wait(2.0))
                self.assertFalse(engine.warm)

    def test_unplug_while_recording_cancels_active_session(self):
        state = {"ac": True}
        factory = WorkerFactory()
        engine = self.build_engine(
            factory=factory,
            power_check=lambda: state["ac"],
            power_interval=0.05,
            idle_seconds=10.0,
        )
        session = engine.begin_session()
        session.append(S)
        self.assertTrue(wait_until(lambda: engine.warm, 2.0))
        worker = factory.instances[0]
        state["ac"] = False
        self.assertTrue(wait_until(session.is_terminal, 2.0))
        self.assertTrue(worker.closed_event.is_set())
        session.finalize()
        self.assertIsNone(session.wait_result(1.0))
        self.assertTrue(worker.closed_event.wait(2.0))

    def test_unplug_while_continuously_feeding_silence_closes_worker(self):
        state = {"ac": True}
        factory = WorkerFactory()
        engine = self.build_engine(
            factory=factory,
            power_check=lambda: state["ac"],
            power_interval=0.05,
            idle_seconds=10.0,
        )
        session = engine.begin_session()
        session.append(Z)
        self.assertTrue(wait_until(lambda: engine.warm, 2.0))
        worker = factory.instances[0]
        stop = threading.Event()

        def feed():
            while not stop.is_set():
                session.append(Z)

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        try:
            state["ac"] = False
            self.assertTrue(wait_until(session.is_terminal, 2.0))
            self.assertTrue(worker.closed_event.is_set())
        finally:
            stop.set()
            feeder.join(1.0)
        session.finalize()
        self.assertIsNone(session.wait_result(1.0))
        self.assertTrue(worker.closed_event.wait(2.0))
        self.assertFalse(engine.warm)

    @mock.patch("bridge.fast.AHEAD_FROM_SECONDS", 1e9)
    def test_continuous_speech_runs_early_keeps_every_sample_and_reuses_worker(self):
        engine = self.build_engine()
        session = engine.begin_session()
        frames = (speech(91) + quiet(1) + speech(52)) * 4
        for frame in frames:
            session.append(frame)
        self.assertTrue(wait_until(lambda: self.factory.instances and
                                   len(self.factory.instances[0].runs) >= 3))
        session.finalize()
        text = session.wait_result(5)
        worker, = self.factory.instances
        self.assertEqual(text, " ".join(f"s{i+1}" for i in range(len(worker.runs))))
        # A 60 ms gap is shorter than the normal pause threshold.
        self.assertAlmostEqual(worker.runs[0]["audio_seconds"], 5.52, delta=0.04)
        decoded = b"".join(struct.pack("<f", (2000 if f == S else 30) / 32768)
                           * SAMPLE_FRAMES for f in frames)
        self.assertEqual(b"".join(run["pcm"] for run in worker.runs), decoded)
        self.assertFalse(worker.closed)
        self.run_session(engine, speech(4))
        self.assertEqual(len(self.factory.instances), 1)
        self.assertEqual(len(worker.ensure_calls), 1)

    def test_a_pause_before_the_key_goes_up_has_the_text_ready(self):
        session = self.build_engine().begin_session()
        for frame in speech(20) + quiet(2):
            session.append(frame)
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].runs))
        for frame in quiet(1):
            session.append(frame)
        session.finalize()
        self.assertEqual(session.wait_result(5), "s1")
        self.assertEqual(len(self.factory.instances[0].runs), 1)

    @mock.patch("bridge.fast.AHEAD_FROM_SECONDS", 1e9)
    def test_the_text_so_far_is_told_at_a_pause_and_not_after_the_key_is_up(self):
        told = []
        session = self.build_engine().begin_session(on_pause=told.append)
        for frame in speech(20) + quiet(2):
            session.append(frame)
        self.assertTrue(wait_until(lambda: told))
        self.assertEqual(set(told), {"s1"})
        count = len(told)
        session.finalize()
        self.assertEqual(session.wait_result(5), "s1")
        session.tell_pause("late")
        self.assertEqual(len(told), count)

    def test_words_after_a_pause_are_not_lost(self):
        session = self.build_engine().begin_session()
        for frame in speech(20) + quiet(2):
            session.append(frame)
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].runs))
        for frame in speech(10):
            session.append(frame)
        session.finalize()
        self.assertEqual(session.wait_result(5), "s2")
        self.assertAlmostEqual(self.factory.instances[0].runs[1]["audio_seconds"], 32 * 0.06, delta=0.03)

    def test_a_soft_word_after_a_pause_is_not_lost(self):
        session = self.build_engine().begin_session()
        for frame in speech(20) + quiet(2):
            session.append(frame)
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].runs))
        for frame in [W] * 5:
            session.append(frame)
        session.finalize()
        session.wait_result(5)
        self.assertAlmostEqual(self.factory.instances[0].runs[-1]["audio_seconds"], 27 * 0.06, delta=0.03)

    def heard(self, *parts):
        """The seconds of sound that the last run got, for (level, blocks of 60 ms) parts."""
        session = self.build_engine().begin_session()
        self.decoders[-1].decode = lambda payload: struct.pack("<h", payload[0] * 10) * SAMPLE_FRAMES
        for level, blocks in parts:
            for _ in range(blocks):
                session.append(bytes([level // 10]))
        session.finalize()
        session.wait_result(5)
        return self.factory.instances[-1].runs[-1]["audio_seconds"]

    def test_a_quieter_word_after_a_fading_one_is_not_lost(self):
        # The fade would once have raised the limit so far that the second word was "quiet".
        fade = ((2000, 10), (300, 1), (50, 1), (30, 1))
        for pause, word in ((20, 50), (10, 60), (20, 40), (10, 30)):
            with self.subTest(pause=pause, word=word):
                parts = fade + ((pause, 4), (word, 6))
                whole = sum(blocks for _level, blocks in parts) * 0.06
                heard = self.heard(*parts)
                self.assertAlmostEqual(heard, whole, delta=0.03)

    def test_the_soft_end_of_a_word_is_not_taken_for_the_room(self):
        # It is level for 180 ms, and only then the real room shows.
        parts = ((2000, 10), (50, 3), (30, 1), (10, 1))
        self.assertGreaterEqual(self.heard(*parts), 14 * 0.06)

    def talk_on(self, *texts):
        """Speech without a pause, released after an ahead run. Returns the runs and the text."""
        engine = self.build_engine(factory=WorkerFactory(responses=list(texts)))
        session = engine.begin_session()
        for frame in speech(50):
            session.append(frame)
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].runs))
        for frame in speech(12):
            session.append(frame)
        session.finalize()
        text = session.wait_result(5)
        return [run["audio_seconds"] for run in self.factory.instances[0].runs], text

    def test_only_the_end_is_left_when_the_user_talks_on(self):
        runs, text = self.talk_on(
            "Please ask the team to send their no", "the team to send their notes today.")
        self.assertEqual(text, "Please ask the team to send their notes today.")
        self.assertEqual(len(runs), 2)
        self.assertAlmostEqual(runs[1], 62 * 0.06 - (runs[0] - 1.6), delta=0.03)

    def test_silence_that_fills_the_last_packet_is_not_the_room(self):
        # A room with some hiss; the zeros behind it would look like a much quieter room.
        rng = np.random.default_rng(1)
        room = lambda level: (rng.normal(size=960) * level).astype("<i2").tobytes()
        session = self.build_engine().begin_session()
        self.decoders[-1].decode = lambda payload: bytes(payload)
        for level in [2000] * 20 + [20] * 4:
            session.append(room(level))
        session.recorded = 24 * 960 + 320
        session.append(room(20)[:640] + bytes(1280))
        session.append(bytes(1920))
        session.finalize()
        self.assertEqual(session.wait_result(5), "s1")
        self.assertEqual(len(self.factory.instances[0].runs), 1)

    def test_a_word_hardly_louder_than_the_hiss_is_not_the_room(self):
        rng = np.random.default_rng(1)
        room = Room()
        hear = lambda level: room.hear((rng.normal(size=320) * level).astype("<i2").tobytes())
        for level in [2000] * 20 + [9] * 12:
            hear(level)
        self.assertGreaterEqual(room.still, 6)
        for level in [13] * 5:
            hear(level)
        self.assertLess(room.still, 6)

    def test_a_quiet_room_behind_the_last_cut_is_not_heard(self):
        session, text = self.run_session(self.build_engine(), speech(48) + quiet(8))
        self.assertEqual(text, "s1")
        self.assertEqual(len(self.factory.instances[0].runs), 1)

    def test_nothing_new_is_heard_ahead_once_the_key_is_up(self):
        session = self.build_engine().begin_session()
        session.ending = True
        for frame in speech(60):
            session.append(frame)
        session.finalize()
        self.assertEqual(session.wait_result(5), "s1")
        self.assertEqual(len(self.factory.instances[0].runs), 1)

    def test_no_cut_when_the_key_goes_up_or_a_pause_begins_just_then(self):
        for last, key_up in ((speech(8), True), (quiet(6), False)):
            with self.subTest(key_up=key_up):
                session = self.build_engine().begin_session()
                for frame in speech(131):  # 7.9 of the 8 seconds after which a cut comes
                    session.append(frame)
                self.assertTrue(wait_until(lambda: len(session._levels) == 131 * 3))
                session.ending = key_up
                for frame in last:
                    session.append(frame)
                session.finalize()
                self.assertTrue(session.wait_result(5))
                self.assertEqual(session.segment_count, 1)

    def test_the_graphics_card_gets_no_silence_once_the_key_is_up(self):
        session = self.build_engine(keep_awake_seconds=0.05).begin_session()
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].runs))
        session.ending = True
        time.sleep(0.05)
        runs = len(self.factory.instances[0].runs)
        time.sleep(0.2)
        self.assertEqual(len(self.factory.instances[0].runs), runs)
        session.cancel()

    def test_a_pause_after_a_long_sentence_hears_only_its_end(self):
        engine = self.build_engine(factory=WorkerFactory(responses=[
            "Please ask the team to send their no", "the team to send their notes today."]))
        session = engine.begin_session()
        for frame in speech(50):
            session.append(frame)
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].runs))
        worker = self.factory.instances[0]
        for frame in speech(12) + quiet(3):
            session.append(frame)
        self.assertTrue(wait_until(lambda: len(worker.runs) == 2))
        session.finalize()
        self.assertEqual(session.wait_result(5), "Please ask the team to send their notes today.")
        self.assertEqual(len(worker.runs), 2)
        self.assertLess(worker.runs[1]["audio_seconds"], worker.runs[0]["audio_seconds"])

    def test_texts_that_do_not_fit_are_heard_as_a_whole(self):
        for tail in ("something else was said here", "", "the team the team to send"):
            with self.subTest(tail=tail):
                runs, text = self.talk_on(
                    "Please ask the team to send their no", tail, "The whole text.")
                self.assertEqual(text, "The whole text.")
                self.assertAlmostEqual(runs[-1], 62 * 0.06, delta=0.03)

    def test_joining_never_guesses(self):
        for ahead, tail, joined in (
            ("I think we should go ho", "I think we should go home now.", "I think we should go home now."),
            ("one two three four fi", "Two, three four five.", None),  # two shared words only
            ("say no no no no no", "no no no no thanks", None),  # which "no" is which?
            ("we met Anna and then Bob and Carl left ea", "Anna and then Rob and Karl left early", None),
            ("It is fine but the end is lo", "the end is long.", None),
            ("Please ask the team to send their no", "the team to send", None),  # a word is missing
            ("A B C D E F", "A B C D E F G", "A B C D E F G"),
            ("The code is one two three four", "one two three four one two three four", None),
            ("Then dial one two three four one two three fo", "three four one two three four five", None),
            ("The code is one two three one two three", "one two three one two three thanks", None),
            ("I said no no no", "no no no thanks", None),
            ("It is for O'Neil for one mo", "O'Neil for one more O'Neil for one more", None),
            ("Please call the shop and ask for the pri", "in the stop and ask for the price", None),
            ("It is fine, but the end is lo", "but the end is long. Bye.", "It is fine, but the end is long. Bye."),
        ):
            with self.subTest(ahead=ahead):
                self.assertEqual(_join_tail(ahead, tail), joined)

    def test_joining_gives_the_whole_sentence_or_nothing(self):
        random = Random(1)
        joined = 0
        for words in ("one two three four no", "O'Neil for one more call thanks"):
            for _ in range(3000):
                said = random.choices(words.split(), k=random.randint(8, 16))
                end = random.randint(6, len(said) - 1)
                ahead, tail = said[:end], said[end - random.randint(2, 6) :]
                ahead[-1] = ahead[-1][: random.randint(1, len(ahead[-1]))]
                tail[0] = tail[0][random.randint(0, len(tail[0]) - 1) :]
                text = _join_tail(" ".join(ahead), " ".join(tail))
                if text is not None:
                    self.assertEqual(text, " ".join(said))
                    joined += 1
        self.assertGreater(joined, 300)

    def test_no_model_is_loaded_after_the_end(self):
        asked, go = threading.Event(), threading.Event()

        def slow_settings():
            asked.set()
            go.wait(3)
            return WorkerSettings(MODEL_PATH, ())

        engine = self.build_engine(settings_loader=slow_settings)
        engine.warm_up()
        asked.wait(3)
        closing = threading.Thread(target=engine.close)
        closing.start()
        self.assertTrue(wait_until(lambda: engine._closing))
        go.set()
        closing.join(5)
        self.assertTrue(all(not worker.ensure_calls and worker.closed for worker in self.factory.instances))

    def test_the_graphics_card_is_kept_awake_only_while_the_user_talks(self):
        engine = self.build_engine(keep_awake_seconds=0.05)
        engine.warm_up()
        self.assertTrue(wait_until(lambda: self.factory.instances and engine._worker_loaded))
        worker, = self.factory.instances
        time.sleep(0.15)
        self.assertEqual(worker.runs, [])
        session = engine.begin_session()
        self.assertTrue(wait_until(lambda: len(worker.runs) >= 3))
        for frame in speech(4):
            session.append(frame)
        session.finalize()
        self.assertTrue(session.wait_result(5).startswith("s"))
        self.assertNotIn(" ", session.wait_result(5))  # the silent runs add no words
        done = len(worker.runs)
        time.sleep(0.15)
        self.assertEqual(len(worker.runs), done)

    def test_a_quiet_room_is_not_transcribed_ahead(self):
        session = self.build_engine().begin_session()
        for frame in quiet(30):
            session.append(frame)
        time.sleep(0.1)
        self.assertEqual([run for worker in self.factory.instances for run in worker.runs], [])
        session.cancel()

    def test_the_model_is_loaded_before_the_first_dictation(self):
        engine = self.build_engine()
        engine.warm_up()
        self.assertTrue(wait_until(lambda: self.factory.instances and self.factory.instances[0].ensure_calls))
        self.run_session(engine, speech(4))
        worker, = self.factory.instances
        self.assertEqual(worker.ensure_calls, [MODEL_PATH])

    def test_no_model_is_loaded_on_battery(self):
        engine = self.build_engine(power_check=lambda: False)
        engine.warm_up()
        time.sleep(0.1)
        self.assertEqual(self.factory.instances, [])

    def test_ambiguous_boundary_uses_joint_audio_instead_of_deleting_a_word(self):
        for combined in ("We did it before lunch.", "We did it before, before lunch."):
            with self.subTest(combined=combined):
                factory = WorkerFactory(responses=["We did it before.", "Before lunch.", "unclear", combined])
                engine = self.build_engine(factory=factory)
                _, text = self.run_session(engine, speech(150))
                self.assertEqual(text, combined)
                first, second, check, retry = factory.instances[0].runs
                self.assertEqual(retry["pcm"], first["pcm"] + second["pcm"])
                self.assertFalse(factory.instances[0].closed)

    def test_short_recheck_requires_context_on_both_sides(self):
        for probe, expected in (
            ("review them before we send", "review them before we send"),
            ("review them before before we send", "review them before. Before we send"),
        ):
            with self.subTest(probe=probe):
                factory = WorkerFactory(responses=["review them before.", "Before we send", probe])
                engine = self.build_engine(factory=factory)
                _, text = self.run_session(engine, speech(160))
                self.assertEqual(text, expected)
                first, second, check = factory.instances[0].runs
                self.assertLessEqual(check["audio_seconds"], 3.2)
                self.assertEqual(check["pcm"], first["pcm"][-102400:] + second["pcm"][:102400])

    def test_ambiguous_symbols_use_full_pair_audio(self):
        for left, right, full in (
            ("Please use C++.", "C for this project", "Please use C++ for this project"),
            ("Increase by 20%.", "20 next year", "Increase by 20% next year"),
            ("Please choose 3.", "$3 per item", "Please choose $3 per item"),
        ):
            with self.subTest(left=left):
                factory = WorkerFactory(responses=[left, right, full, full])
                engine = self.build_engine(factory=factory)
                _, text = self.run_session(engine, speech(160))
                self.assertEqual(text, full)
                self.assertEqual(len(factory.instances[0].runs), 4)

    def test_pause_separated_repetition_does_not_trigger_a_retry(self):
        factory = WorkerFactory(responses=["Thank you.", "You are welcome."])
        engine = self.build_engine(factory=factory)
        _, text = self.run_session(engine, speech(68) + silence(4) + speech(20))
        self.assertEqual(text, "Thank you. You are welcome.")
        self.assertEqual(len(factory.instances[0].runs), 2)

    def test_constant_level_audio_still_runs_in_bounded_segments(self):
        engine = self.build_engine()
        _, text = self.run_session(engine, speech(1000))
        worker, = self.factory.instances
        self.assertTrue(text)
        lengths = [r["audio_seconds"] for r in worker.runs]
        self.assertGreater(len(lengths), 7)
        self.assertLessEqual(max(lengths), 9.0)
        self.assertAlmostEqual(sum(lengths), 60.0)
        self.assertFalse(worker.closed)

    def test_silence_is_handled_and_quiet_speech_is_not_dropped(self):
        engine = self.build_engine()
        session, result = self.run_session(engine, silence(80))
        self.assertIsNone(result)
        worker = self.factory.instances[0]
        self.assertEqual(worker.runs, [])

        engine = self.build_engine()
        session = engine.begin_session()
        for frame in speech(5) + silence(85):
            session.append(frame)
        session.finalize()
        self.assertEqual(session.wait_result(3.0), "s1")
        self.assertEqual(len(self.factory.instances[0].runs), 1)

        engine = self.build_engine()
        session, result = self.run_session(engine, quiet(10))
        self.assertEqual(result, "s1")
        self.assertEqual(len(self.factory.instances[0].runs), 1)
        self.assertGreater(len(self.factory.instances[0].runs[0]["pcm"]), 0)

    def test_wordless_middle_segment_is_heard_again_with_the_next(self):
        factory = WorkerFactory(responses=["first", "", "third"])
        engine = self.build_engine(
            factory=factory,
            min_segment_seconds=0.2,
            pause_seconds=0.06,
            max_segment_seconds=5.0,
        )
        session = engine.begin_session()
        for frame in speech(4) + [Z] + speech(4) + [Z] + speech(4):
            session.append(frame)
        session.finalize()
        self.assertEqual(session.wait_result(3.0), "first third")
        runs = factory.instances[0].runs
        self.assertEqual(len(runs), 3)
        self.assertTrue(runs[2]["pcm"].startswith(runs[1]["pcm"]))
        self.assertGreater(len(runs[2]["pcm"]), len(runs[1]["pcm"]))

    def test_wordless_tail_is_heard_again_with_the_last_segment(self):
        factory = WorkerFactory(responses=["make this", "", "make this shorter"])
        engine = self.build_engine(
            factory=factory,
            min_segment_seconds=0.2,
            pause_seconds=0.06,
            max_segment_seconds=5.0,
        )
        session = engine.begin_session()
        for frame in speech(4) + [Z] + speech(4):
            session.append(frame)
        session.finalize()
        self.assertEqual(session.wait_result(3.0), "make this shorter")
        runs = factory.instances[0].runs
        self.assertEqual(runs[2]["pcm"], runs[0]["pcm"] + runs[1]["pcm"])

    def test_only_wordless_audio_falls_back(self):
        factory = WorkerFactory(responses=["", "", ""])
        engine = self.build_engine(factory=factory)
        session, result = self.run_session(engine, speech(2))
        self.assertIsNone(result)
        self.assertEqual(session.failure, FAIL_EMPTY_RESULT)
        self.assertFalse(session.silent)  # it was loud, so a second pass is worth it

    def test_a_quiet_room_counts_as_silent(self):
        engine = self.build_engine(factory=WorkerFactory(responses=["", "", ""]))
        session, result = self.run_session(engine, silence(10))
        self.assertIsNone(result)
        self.assertTrue(session.silent)

    def test_failures_and_bad_results_fail_back(self):
        factory = WorkerFactory(load_error=WorkerError("load"))
        engine = self.build_engine(factory=factory)
        session, result = self.run_session(engine, speech(2))
        self.assertIsNone(result)
        self.assertEqual(session.failure, FAIL_WORKER_LOAD)
        self.assertTrue(factory.instances[0].closed_event.wait(2.0))

        factory = WorkerFactory(error_on_run=2, error=WorkerError("run"))
        engine = self.build_engine(
            factory=factory,
            min_segment_seconds=0.2,
            pause_seconds=0.06,
            max_segment_seconds=5.0,
        )
        session = engine.begin_session()
        for frame in speech(4) + [Z] + speech(4):
            session.append(frame)
        session.finalize()
        self.assertIsNone(session.wait_result(3.0))
        self.assertEqual(len(factory.instances[0].runs), 2)
        self.assertTrue(factory.instances[0].closed_event.wait(2.0))

        for response in ("", "   ", "bad\x00text"):
            with self.subTest(response=response):
                engine = self.build_engine(
                    factory=WorkerFactory(responses=[response])
                )
                _, result = self.run_session(engine, speech(2))
                self.assertIsNone(result)

    def test_wait_timeout_fails_back_and_cancels_work(self):
        factory = WorkerFactory(block=True)
        engine = self.build_engine(factory=factory)
        session = engine.begin_session()
        for frame in speech(2):
            session.append(frame)
        session.finalize()
        self.assertTrue(wait_until(lambda: bool(factory.instances), 2.0))
        worker = factory.instances[0]
        self.assertTrue(worker.run_started.wait(2.0))
        self.assertIsNone(session.wait_result(0.1))
        self.assertFalse(session.is_cancelled())
        self.assertTrue(wait_until(lambda: worker.closed > 0, 2.0))

    def test_external_cancel_discards_partial_work_and_closes_worker(self):
        factory = WorkerFactory(block=True)
        engine = self.build_engine(factory=factory)
        session = engine.begin_session()
        for frame in speech(2):
            session.append(frame)
        session.finalize()
        self.assertTrue(wait_until(lambda: bool(factory.instances), 2.0))
        worker = factory.instances[0]
        self.assertTrue(worker.run_started.wait(2.0))
        session.cancel()
        self.assertIsNone(session.wait_result(1.0))
        self.assertTrue(session.is_cancelled())
        self.assertTrue(wait_until(lambda: worker.closed > 0, 2.0))
        self.assertFalse(engine.warm)


class RecordingSession:
    def __init__(self):
        self.appended = []
        self.finalized = 0
        self.cancelled = 0

    def append(self, payload):
        self.appended.append(bytes(payload))

    def finalize(self):
        self.finalized += 1

    def cancel(self):
        self.cancelled += 1


class RecordingFast:
    def __init__(self):
        self.sessions = []
        self.begin_calls = 0

    def begin_session(self, **hooks):
        self.hooks = hooks
        self.begin_calls += 1
        session = RecordingSession()
        self.sessions.append(session)
        return session


class RecordingPipeline:
    def __init__(self, accepted=True):
        self.accepted = accepted
        self.calls = []
        self.edit_calls = []

    def submit(self, frames, token, expected_hwnd, validator=None, session=None):
        self.calls.append((tuple(frames), token, expected_hwnd, validator, session))
        return self.accepted

    def submit_edit(self, frames, token, snapshot, validator=None, session=None, window=0):
        self.edit_calls.append((tuple(frames), token, snapshot, validator, session))
        return self.accepted


class DirectSinkFastWiringTests(unittest.TestCase):
    def test_flush_passes_session_and_finalizes(self):
        fast = RecordingFast()
        pipeline = RecordingPipeline(accepted=True)
        sink = DirectSink(pipeline, fast=fast)
        sink.begin(4, 9, lambda token: True)
        sink.write(b"\x01")
        sink.write(b"\x02")
        sink.flush()
        session = fast.sessions[0]
        self.assertEqual(session.appended, [b"\x01", b"\x02"])
        self.assertEqual(session.finalized, 1)
        self.assertEqual(session.cancelled, 0)
        self.assertEqual(len(pipeline.calls), 1)
        frames, token, hwnd, _, passed = pipeline.calls[0]
        self.assertEqual(frames, (b"\x01", b"\x02"))
        self.assertEqual((token, hwnd), (4, 9))
        self.assertIs(passed, session)

    def test_pauses_are_told_only_while_polishing_is_on(self):
        for polishes in (True, False):
            with self.subTest(polishes):
                fast, pipeline = RecordingFast(), RecordingPipeline()
                pipeline._should_polish = lambda: polishes
                pipeline.polish_ahead = lambda text: None
                DirectSink(pipeline, fast=fast).begin(1, 7)
                self.assertEqual(fast.hooks, {"on_pause": pipeline.polish_ahead} if polishes else {})

    def test_rejected_overflow_and_abort_cancel_session(self):
        fast = RecordingFast()
        pipeline = RecordingPipeline(accepted=False)
        sink = DirectSink(pipeline, fast=fast)
        sink.begin(1, 7)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(fast.sessions[-1].cancelled, 1)
        self.assertEqual(fast.sessions[-1].finalized, 1)

        fast = RecordingFast()
        pipeline = RecordingPipeline(accepted=True)
        sink = DirectSink(pipeline, fast=fast, max_frames=1)
        sink.begin(1, 7)
        sink.write(b"\x01")
        sink.write(b"\x02")
        self.assertEqual(fast.sessions[-1].cancelled, 1)
        sink.flush()
        self.assertEqual(pipeline.calls, [])

        fast = RecordingFast()
        pipeline = RecordingPipeline(accepted=True)
        sink = DirectSink(pipeline, fast=fast)
        sink.begin(1, 7)
        sink.write(b"\x01")
        sink.abort()
        self.assertEqual(fast.sessions[-1].cancelled, 1)
        sink.flush()
        self.assertEqual(pipeline.calls, [])

    def test_edit_streams_into_fast_session(self):
        fast = RecordingFast()
        pipeline = RecordingPipeline(accepted=True)
        sink = DirectSink(pipeline, fast=fast)
        sink.begin_edit(2, "snapshot", lambda token: True)
        sink.write(b"\x01")
        sink.flush()
        session = fast.sessions[0]
        self.assertEqual(session.appended, [b"\x01"])
        self.assertEqual(session.finalized, 1)
        self.assertEqual(session.cancelled, 0)
        self.assertIs(pipeline.edit_calls[0][4], session)
        self.assertEqual(pipeline.calls, [])

    def test_rejected_edit_cancels_fast_session(self):
        fast = RecordingFast()
        sink = DirectSink(RecordingPipeline(accepted=False), fast=fast)
        sink.begin_edit(2, "snapshot", lambda token: True)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(fast.sessions[0].cancelled, 1)


class PipelineFastIntegrationTests(unittest.TestCase):
    def make_pipeline(
        self,
        engine,
        *,
        transcriber=None,
        paster=None,
        focus=None,
        temp_dir=None,
        polisher=None,
        polish_enabled=None,
    ):
        statuses = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            focus or FakeFocus(),
            on_status=lambda name, number: statuses.append((name, number)),
            temp_dir=temp_dir,
            polisher=polisher,
            polish_enabled=polish_enabled,
        )
        self.addCleanup(pipeline.close)
        sink = DirectSink(pipeline, fast=engine)
        return pipeline, sink, statuses

    def test_fast_result_replaces_transcriber_and_pastes_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = FastDictationTests.build_engine(self)
        transcriber = FakeTranscriber("fallback")
        paster = FakePaster()
        pipeline, sink, statuses = self.make_pipeline(
            engine,
            transcriber=transcriber,
            paster=paster,
            temp_dir=tmp.name,
        )
        sink.begin(1, 7, lambda token: token == 1)
        for frame in speech(68) + silence(4) + speech(10):
            sink.write(frame)
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, ["s1 s2"])
        self.assertEqual(transcriber.paths, [])
        self.assertIn(("fast_segments", 2), statuses)
        self.assertIsNone(status_from_direct_event("fast_segments", 2))
        self.assertIn(("pasted", len("s1 s2")), statuses)
        self.assertEqual(os.listdir(tmp.name), [])

    def test_polish_runs_on_fast_result(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = FastDictationTests.build_engine(self)
        transcriber = FakeTranscriber("fallback")
        paster = FakePaster()
        polisher = FakePolisher()
        pipeline, sink, _ = self.make_pipeline(
            engine,
            transcriber=transcriber,
            paster=paster,
            temp_dir=tmp.name,
            polisher=polisher,
            polish_enabled=lambda: True,
        )
        sink.begin(1, 7, lambda token: token == 1)
        for frame in speech(2):
            sink.write(frame)
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(polisher.inputs, ["s1"])
        self.assertEqual(paster.texts, ["POLISHED"])
        self.assertEqual(transcriber.paths, [])

    def test_power_or_fast_failure_uses_original_full_file_path(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = FastDictationTests.build_engine(
            self, power_check=lambda: False
        )
        transcriber = FakeTranscriber("fallback")
        paster = FakePaster()
        pipeline, sink, statuses = self.make_pipeline(
            engine,
            transcriber=transcriber,
            paster=paster,
            temp_dir=tmp.name,
        )
        sink.begin(1, 7, lambda token: token == 1)
        for frame in speech(3):
            sink.write(frame)
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, ["fallback"])
        self.assertEqual(len(transcriber.paths), 1)
        self.assertEqual(transcriber.existed, [True])
        self.assertIn(("fast_fallback", FAIL_POWER), statuses)
        self.assertIsNone(status_from_direct_event("fast_fallback", 0))
        self.assertIn(("pasted", len("fallback")), statuses)

    def test_continuous_segment_failure_closes_worker_before_fallback(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        factory = WorkerFactory(error_on_run=2, error=WorkerError("run"))
        engine = FastDictationTests.build_engine(
            self,
            factory=factory,
            min_segment_seconds=0.2,
            pause_seconds=0.06,
            max_segment_seconds=0.5,
        )
        transcriber = FakeTranscriber("fallback")
        closed_at_fallback = []
        original = transcriber.transcribe

        def transcribe(path):
            closed_at_fallback.append(factory.instances[0].closed)
            return original(path)

        transcriber.transcribe = transcribe
        paster = FakePaster()
        pipeline, sink, _ = self.make_pipeline(
            engine,
            transcriber=transcriber,
            paster=paster,
            temp_dir=tmp.name,
        )
        sink.begin(1, 7, lambda token: token == 1)
        for frame in speech(4) + [Z] + speech(10):
            sink.write(frame)
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, ["fallback"])
        self.assertEqual(len(closed_at_fallback), 1)
        self.assertGreaterEqual(closed_at_fallback[0], 1)

    def test_empty_fast_result_falls_back_not_empty_text(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        factory = WorkerFactory(responses=[""])
        engine = FastDictationTests.build_engine(self, factory=factory)
        transcriber = FakeTranscriber("fallback")
        paster = FakePaster()
        pipeline, sink, _ = self.make_pipeline(
            engine,
            transcriber=transcriber,
            paster=paster,
            temp_dir=tmp.name,
        )
        sink.begin(1, 7, lambda token: token == 1)
        for frame in speech(2):
            sink.write(frame)
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(transcriber.paths, [transcriber.paths[0]])
        self.assertEqual(paster.texts, ["fallback"])

    def test_abort_cancels_fast_job_never_pastes_or_falls_back(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        factory = WorkerFactory(block=True)
        engine = FastDictationTests.build_engine(self, factory=factory)
        transcriber = FakeTranscriber("fallback")
        paster = FakePaster()
        pipeline, sink, _ = self.make_pipeline(
            engine,
            transcriber=transcriber,
            paster=paster,
            temp_dir=tmp.name,
        )
        outbound = FakeOutbound()
        control = DirectControl(
            sink, FakeFocus(7), outbound, pipeline=pipeline
        )
        control.press()
        for frame in speech(2):
            sink.write(frame)
        sink.flush()
        self.assertTrue(wait_until(lambda: bool(factory.instances), 2.0))
        worker = factory.instances[0]
        self.assertTrue(worker.run_started.wait(2.0))
        control.abort()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, [])
        self.assertEqual(transcriber.paths, [])
        self.assertTrue(wait_until(lambda: worker.closed > 0, 2.0))

    def test_rejected_pipeline_job_cancels_explicit_session(self):
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
        )
        pipeline.close()
        session = RecordingSession()
        self.assertFalse(
            pipeline.submit([b"\x01"], 1, 7, lambda token: True, session=session)
        )
        self.assertEqual(session.cancelled, 1)


if __name__ == "__main__":
    unittest.main()
