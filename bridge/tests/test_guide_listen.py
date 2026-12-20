import itertools
import os
import sys
import threading
import time
import unittest
import wave
from array import array
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.guide_listen import (
    FRAME_BYTES,
    FRAME_SAMPLES,
    SAMPLE_RATE,
    UTTERANCE_MAX_FRAMES,
    WAIT_MAX_FRAMES,
    GuideListener,
)


def silent_frame():
    return bytes(FRAME_BYTES)


def tone_frame(amplitude=2000):
    samples = array("h", (amplitude if i % 2 == 0 else -amplitude for i in range(FRAME_SAMPLES)))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def noise_frame(amplitude=80):
    samples = array("h", (amplitude if i % 2 == 0 else -amplitude for i in range(FRAME_SAMPLES)))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def wait_idle(timeout=3.0):
    return wait_for(
        lambda: not any(
            t.is_alive() and t.name == "guide-listen" for t in threading.enumerate()
        ),
        timeout,
    )


class FakeStream:
    def __init__(
        self,
        chunks,
        *,
        overflow_at=None,
        error_at=None,
        short_at=None,
        block_at=None,
        block_entered=None,
        block_release=None,
        start_error=None,
    ):
        self._chunks = chunks if hasattr(chunks, "__next__") else iter(chunks)
        self.overflow_at = overflow_at
        self.error_at = error_at
        self.short_at = short_at
        self.block_at = block_at
        self.block_entered = block_entered or threading.Event()
        self.block_release = block_release or threading.Event()
        self.start_error = start_error
        self.reads = 0
        self.started = False
        self.stopped = False
        self.closed = False

    def read(self, frames):
        index = self.reads
        if self.block_at == index:
            self.block_entered.set()
            self.block_release.wait(5.0)
        self.reads += 1
        if self.error_at == index:
            raise OSError("device interrupted")
        if self.short_at == index:
            return bytes(FRAME_BYTES - 2), False
        try:
            chunk = next(self._chunks)
        except StopIteration:
            return b"", False
        return chunk, self.overflow_at == index

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


class FakeFactory:
    def __init__(self, builder=None):
        self.builder = builder
        self.calls = []
        self.streams = []

    def __call__(self, **kwargs):
        self.calls.append(dict(kwargs))
        stream = self.builder(**kwargs) if self.builder else FakeStream([])
        self.streams.append(stream)
        return stream


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.texts = []
        self.errors = []
        self.levels = []
        self.threads = []
        self.done = threading.Event()
        self.raise_on_text = False
        self.raise_on_level = False

    def on_text(self, text):
        with self.lock:
            self.texts.append(text)
            self.threads.append(threading.current_thread())
        self.done.set()
        if self.raise_on_text:
            raise RuntimeError("callback failed")

    def on_error(self, reason):
        with self.lock:
            self.errors.append(reason)
            self.threads.append(threading.current_thread())
        self.done.set()

    def on_level(self, level):
        with self.lock:
            self.levels.append(level)
            self.threads.append(threading.current_thread())
        if self.raise_on_level:
            raise RuntimeError("level callback failed")

    def terminal(self):
        return len(self.texts) + len(self.errors)


def make_transcriber(result="hello", error=None, release=None, on_call=None):
    state = SimpleNamespace(paths=[], entered=threading.Event())

    def transcribe(path):
        state.paths.append(path)
        if on_call is not None:
            on_call(path)
        state.entered.set()
        if release is not None:
            release.wait(5.0)
        if error is not None:
            raise error
        return result

    state.fn = transcribe
    return state


def wav_info(path):
    with wave.open(path, "rb") as wav:
        frames = wav.getnframes()
        return (
            wav.getnchannels(),
            wav.getsampwidth(),
            wav.getframerate(),
            frames,
            wav.readframes(frames),
        )


class GuideListenerTests(unittest.TestCase):
    def make_listener(self, transcribe, factory):
        listener = GuideListener(transcribe, stream_factory=factory)
        self.addCleanup(listener.close)
        return listener

    def finish(self, recorder, timeout=3.0):
        self.assertTrue(recorder.done.wait(timeout), "terminal callback not fired")
        self.assertTrue(wait_idle(timeout), "worker did not finish")
        time.sleep(0.02)

    def assert_one_terminal(self, recorder):
        self.assertEqual(recorder.terminal(), 1)

    def test_constants_match_spec(self):
        self.assertEqual((SAMPLE_RATE, FRAME_SAMPLES, FRAME_BYTES), (16000, 320, 640))
        self.assertEqual((WAIT_MAX_FRAMES, UTTERANCE_MAX_FRAMES), (600, 1250))

    def test_no_mic_on_import_or_init(self):
        factory = FakeFactory()
        listener = self.make_listener(make_transcriber().fn, factory)
        self.assertEqual(factory.calls, [])
        self.assertEqual(factory.streams, [])
        self.assertFalse(listener is None)

    def test_silence_timeout_12s_fails_without_transcribing(self):
        factory = FakeFactory(lambda **kw: FakeStream(itertools.repeat(silent_frame())))
        transcriber = make_transcriber()
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error, recorder.on_level)
        self.finish(recorder)
        self.assertEqual(recorder.errors, ["silence"])
        self.assertEqual(recorder.texts, [])
        self.assert_one_terminal(recorder)
        self.assertEqual(transcriber.paths, [])
        stream = factory.streams[0]
        self.assertEqual(stream.reads, WAIT_MAX_FRAMES)
        self.assertTrue(stream.started and stream.stopped and stream.closed)
        self.assertNotEqual(recorder.threads[0], threading.main_thread())

    def test_captures_one_utterance_writes_wav_and_cleans_temp(self):
        chunks = [silent_frame()] * 5 + [tone_frame()] * 20 + [silent_frame()] * 40
        factory = FakeFactory(lambda **kw: FakeStream(chunks))
        observed = {}

        def on_call(path):
            observed["closed_at_transcribe"] = factory.streams[0].closed
            observed["info"] = wav_info(path)
            observed["path"] = path

        transcriber = make_transcriber(" hello ", on_call=on_call)
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error)
        self.finish(recorder)

        self.assertEqual(recorder.texts, ["hello"])
        self.assertEqual(recorder.errors, [])
        self.assert_one_terminal(recorder)
        self.assertEqual(factory.calls[0], {
            "samplerate": 16000, "channels": 1, "dtype": "int16", "blocksize": 320,
        })
        stream = factory.streams[0]
        self.assertEqual(stream.reads, 55)
        self.assertTrue(observed["closed_at_transcribe"])
        self.assertTrue(stream.closed)
        channels, width, rate, frames, pcm = observed["info"]
        self.assertEqual((channels, width, rate), (1, 2, 16000))
        self.assertEqual(frames, 55 * FRAME_SAMPLES)
        self.assertEqual(len(pcm), 55 * FRAME_BYTES)
        self.assertEqual(pcm[:5 * FRAME_BYTES], bytes(5 * FRAME_BYTES))
        self.assertFalse(os.path.exists(observed["path"]))
        self.assertFalse(os.path.exists(transcriber.paths[0]))

    def test_preroll_and_trailing_silence_reset(self):
        chunks = (
            [silent_frame()] * 20
            + [tone_frame()] * 20
            + [silent_frame()] * 15
            + [tone_frame()] * 5
            + [silent_frame()] * 35
        )
        factory = FakeFactory(lambda **kw: FakeStream(chunks))
        inspected = {}
        transcriber = make_transcriber(
            "ok", on_call=lambda path: inspected.__setitem__("info", wav_info(path))
        )
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error)
        self.finish(recorder)

        self.assertEqual(recorder.texts, ["ok"])
        self.assertEqual(factory.streams[0].reads, 90)
        self.assertFalse(os.path.exists(transcriber.paths[0]))
        info = inspected["info"]
        self.assertEqual(info[3], 78 * FRAME_SAMPLES)
        pcm = info[4]
        self.assertEqual(pcm[:8 * FRAME_BYTES], bytes(8 * FRAME_BYTES))
        self.assertNotEqual(pcm[8 * FRAME_BYTES:9 * FRAME_BYTES], bytes(FRAME_BYTES))

    def test_noise_and_short_click_are_rejected_as_silence(self):
        cases = [
            ("noise", itertools.repeat(noise_frame(80)), WAIT_MAX_FRAMES),
            ("click", [tone_frame()] * 2 + [silent_frame()] * 30, 32),
        ]
        for name, chunks, expected_reads in cases:
            with self.subTest(name=name):
                factory = FakeFactory(lambda **kw: FakeStream(chunks))
                transcriber = make_transcriber()
                recorder = Recorder()
                listener = self.make_listener(transcriber.fn, factory)
                listener.listen(recorder.on_text, recorder.on_error)
                self.finish(recorder)
                self.assertEqual(recorder.errors, ["silence"])
                self.assertEqual(recorder.texts, [])
                self.assert_one_terminal(recorder)
                self.assertEqual(transcriber.paths, [])
                self.assertEqual(factory.streams[0].reads, expected_reads)
                self.assertTrue(factory.streams[0].closed)

    def test_utterance_cap_fails_with_cutoff(self):
        factory = FakeFactory(lambda **kw: FakeStream(itertools.repeat(tone_frame())))
        transcriber = make_transcriber()
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error)
        self.finish(recorder)
        self.assertEqual(recorder.errors, ["cutoff"])
        self.assertEqual(recorder.texts, [])
        self.assert_one_terminal(recorder)
        self.assertEqual(transcriber.paths, [])
        self.assertEqual(factory.streams[0].reads, 2 + UTTERANCE_MAX_FRAMES)
        self.assertTrue(factory.streams[0].closed)

    def test_overflow_fails_during_wait_and_speech(self):
        cases = [
            ("wait", [silent_frame()] * 10, 2),
            ("speech", [silent_frame()] * 5 + [tone_frame()] * 40, 10),
        ]
        for name, chunks, overflow_at in cases:
            with self.subTest(name=name):
                factory = FakeFactory(lambda **kw: FakeStream(chunks, overflow_at=overflow_at))
                transcriber = make_transcriber()
                recorder = Recorder()
                listener = self.make_listener(transcriber.fn, factory)
                listener.listen(recorder.on_text, recorder.on_error)
                self.finish(recorder)
                self.assertEqual(recorder.errors, ["overflow"])
                self.assertEqual(recorder.texts, [])
                self.assert_one_terminal(recorder)
                self.assertEqual(transcriber.paths, [])
                self.assertTrue(factory.streams[0].closed)

    def test_stream_cutoff_fails(self):
        speech = [silent_frame()] * 5 + [tone_frame()] * 40
        cases = [
            ("error", speech, {"error_at": 10}),
            ("short", [tone_frame()] * 10, {"short_at": 2}),
            ("end", [silent_frame()] * 2, {}),
        ]
        for name, chunks, kwargs in cases:
            with self.subTest(name=name):
                factory = FakeFactory(lambda **kw: FakeStream(chunks, **kwargs))
                transcriber = make_transcriber()
                recorder = Recorder()
                listener = self.make_listener(transcriber.fn, factory)
                listener.listen(recorder.on_text, recorder.on_error)
                self.finish(recorder)
                self.assertEqual(recorder.errors, ["cutoff"])
                self.assertEqual(recorder.texts, [])
                self.assert_one_terminal(recorder)
                self.assertEqual(transcriber.paths, [])
                self.assertTrue(factory.streams[0].closed)

    def test_device_failures_open_and_start(self):
        def boom(**kw):
            raise OSError("no microphone")

        cases = [
            ("open", FakeFactory(boom), False),
            ("start", FakeFactory(lambda **kw: FakeStream([], start_error=OSError("busy"))), True),
        ]
        for name, factory, has_stream in cases:
            with self.subTest(name=name):
                transcriber = make_transcriber()
                recorder = Recorder()
                listener = self.make_listener(transcriber.fn, factory)
                listener.listen(recorder.on_text, recorder.on_error)
                self.finish(recorder)
                self.assertEqual(recorder.errors, ["device"])
                self.assertEqual(recorder.texts, [])
                self.assert_one_terminal(recorder)
                self.assertEqual(transcriber.paths, [])
                if has_stream:
                    self.assertTrue(factory.streams[0].closed)
                self.assertNotEqual(recorder.threads[0], threading.main_thread())

    def test_transcription_failures_report_error_and_delete_temp(self):
        cases = [
            ("raises", RuntimeError("model missing")),
            ("empty", ""),
            ("spaces", "   "),
            ("none", None),
        ]
        for name, result in cases:
            with self.subTest(name=name):
                chunks = [tone_frame()] * 5 + [silent_frame()] * 30
                factory = FakeFactory(lambda **kw: FakeStream(chunks))
                transcriber = make_transcriber(result, error=result if isinstance(result, Exception) else None)
                recorder = Recorder()
                listener = self.make_listener(transcriber.fn, factory)
                listener.listen(recorder.on_text, recorder.on_error)
                self.finish(recorder)
                self.assertEqual(recorder.errors, ["transcription"])
                self.assertEqual(recorder.texts, [])
                self.assert_one_terminal(recorder)
                self.assertTrue(transcriber.paths)
                self.assertFalse(os.path.exists(transcriber.paths[0]))
                self.assertTrue(factory.streams[0].closed)

    def test_stop_during_blocking_read_is_nonblocking_and_suppresses_callbacks(self):
        entered = threading.Event()
        release = threading.Event()
        factory = FakeFactory(lambda **kw: FakeStream(
            itertools.repeat(silent_frame()),
            block_at=2, block_entered=entered, block_release=release,
        ))
        transcriber = make_transcriber()
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        start = time.monotonic()
        listener.listen(recorder.on_text, recorder.on_error, recorder.on_level)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertTrue(entered.wait(3.0))
        start = time.monotonic()
        listener.stop()
        self.assertLess(time.monotonic() - start, 0.5)
        release.set()
        self.assertTrue(wait_idle())
        time.sleep(0.02)
        self.assertEqual(recorder.texts, [])
        self.assertEqual(recorder.errors, [])
        self.assertEqual(transcriber.paths, [])
        self.assertTrue(factory.streams[0].closed)

    def test_stop_during_transcription_is_nonblocking_and_suppresses_late_callback(self):
        release = threading.Event()
        factory = FakeFactory(lambda **kw: FakeStream([tone_frame()] * 5 + [silent_frame()] * 30))
        transcriber = make_transcriber("late", release=release)
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error)
        self.assertTrue(transcriber.entered.wait(3.0))
        start = time.monotonic()
        listener.stop()
        self.assertLess(time.monotonic() - start, 0.5)
        release.set()
        self.assertTrue(wait_idle())
        time.sleep(0.02)
        self.assertEqual(recorder.texts, [])
        self.assertEqual(recorder.errors, [])
        self.assertEqual(recorder.terminal(), 0)
        self.assertFalse(os.path.exists(transcriber.paths[0]))
        self.assertTrue(factory.streams[0].closed)

    def test_close_is_nonblocking_suppresses_callbacks_and_disables_listen(self):
        release = threading.Event()
        factory = FakeFactory(lambda **kw: FakeStream([tone_frame()] * 5 + [silent_frame()] * 30))
        transcriber = make_transcriber("late", release=release)
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error)
        self.assertTrue(transcriber.entered.wait(3.0))
        start = time.monotonic()
        listener.close()
        self.assertLess(time.monotonic() - start, 0.5)
        release.set()
        self.assertTrue(wait_idle())
        time.sleep(0.02)
        self.assertEqual(recorder.terminal(), 0)
        self.assertFalse(os.path.exists(transcriber.paths[0]))

        recorder2 = Recorder()
        listener.listen(recorder2.on_text, recorder2.on_error)
        time.sleep(0.05)
        self.assertEqual(len(factory.calls), 1)
        self.assertEqual(recorder2.terminal(), 0)

    def test_close_during_read_closes_mic(self):
        entered = threading.Event()
        release = threading.Event()
        factory = FakeFactory(lambda **kw: FakeStream(
            itertools.repeat(silent_frame()),
            block_at=1, block_entered=entered, block_release=release,
        ))
        transcriber = make_transcriber()
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error)
        self.assertTrue(entered.wait(3.0))
        listener.close()
        release.set()
        self.assertTrue(wait_idle())
        time.sleep(0.02)
        self.assertEqual(recorder.terminal(), 0)
        self.assertEqual(transcriber.paths, [])
        self.assertTrue(factory.streams[0].closed)

    def test_second_listen_supersedes_first(self):
        entered = threading.Event()
        release = threading.Event()
        streams = []

        def builder(**kw):
            index = len(streams)
            if index == 0:
                stream = FakeStream(
                    itertools.repeat(silent_frame()),
                    block_at=0, block_entered=entered, block_release=release,
                )
            else:
                stream = FakeStream([tone_frame()] * 5 + [silent_frame()] * 30)
            streams.append(stream)
            return stream

        factory = FakeFactory(builder)
        transcriber = make_transcriber("second")
        first = Recorder()
        second = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(first.on_text, first.on_error)
        self.assertTrue(entered.wait(3.0))
        listener.listen(second.on_text, second.on_error)
        self.assertTrue(second.done.wait(3.0))
        self.assertEqual(second.texts, ["second"])
        self.assertEqual(second.errors, [])
        self.assertEqual(first.terminal(), 0)
        release.set()
        self.assertTrue(wait_idle())
        time.sleep(0.02)
        self.assertEqual(second.terminal(), 1)
        self.assertEqual(first.terminal(), 0)
        self.assertEqual(len(transcriber.paths), 1)
        self.assertFalse(os.path.exists(transcriber.paths[0]))
        self.assertTrue(streams[0].closed)
        self.assertTrue(streams[1].closed)

    def test_level_callback_is_throttled_on_worker_and_clamped(self):
        chunks = [silent_frame()] * 10 + [tone_frame()] * 5 + [silent_frame()] * 30
        factory = FakeFactory(lambda **kw: FakeStream(chunks))
        transcriber = make_transcriber("ok")
        recorder = Recorder()
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error, recorder.on_level)
        self.finish(recorder)
        self.assertEqual(recorder.texts, ["ok"])
        self.assertEqual(len(recorder.levels), 23)
        self.assertTrue(any(level == 0.0 for level in recorder.levels))
        self.assertTrue(any(level > 0.0 for level in recorder.levels))
        for level in recorder.levels:
            self.assertIsInstance(level, float)
            self.assertGreaterEqual(level, 0.0)
            self.assertLessEqual(level, 1.0)
        for thread in recorder.threads:
            self.assertNotEqual(thread, threading.main_thread())

    def test_level_and_text_callback_errors_do_not_break_cleanup(self):
        factory = FakeFactory(lambda **kw: FakeStream([tone_frame()] * 5 + [silent_frame()] * 30))
        transcriber = make_transcriber("ok")
        recorder = Recorder()
        recorder.raise_on_text = True
        recorder.raise_on_level = True
        listener = self.make_listener(transcriber.fn, factory)
        listener.listen(recorder.on_text, recorder.on_error, recorder.on_level)
        self.finish(recorder)
        self.assertEqual(recorder.texts, ["ok"])
        self.assertEqual(recorder.errors, [])
        self.assertFalse(os.path.exists(transcriber.paths[0]))
        self.assertTrue(factory.streams[0].closed)

    def test_listen_validates_callbacks(self):
        listener = GuideListener(make_transcriber().fn, stream_factory=FakeFactory())
        with self.assertRaises(TypeError):
            listener.listen(None, lambda reason: None)
        with self.assertRaises(TypeError):
            listener.listen(lambda text: None, None)
        with self.assertRaises(TypeError):
            listener.listen(lambda text: None, lambda reason: None, on_level="bad")
        with self.assertRaises(TypeError):
            GuideListener("not callable", stream_factory=FakeFactory())


if __name__ == "__main__":
    unittest.main()
