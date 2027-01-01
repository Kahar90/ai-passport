import json
import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.ask import MAX_TEXT_CHARS
from bridge.direct import DirectControl, DirectPipeline, DirectSink
from bridge.polish import Polisher
from bridge.protocol import DictationStatus
from bridge.speech import Polishing
from bridge.status import status_from_direct_event


def wait_until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.005)
    return False


class Service:
    """A stand-in for the AI service, on this computer."""

    def __init__(self, test, reply=None):
        self.reply = reply or (lambda request: f"Tidy {request['messages'][1]['content']}.")
        self.status = 200
        self.finish = "stop"
        self.requests = []
        self.opened = 0
        self.closed = 0
        self.hold = None  # an event that the answer waits for
        service = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                service.opened += 1
                super().setup()

            def finish(self):
                service.closed += 1
                try:
                    super().finish()
                except OSError:
                    pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                service.requests.append((self.path, self.headers["Authorization"], body))
                if service.hold is not None:
                    service.hold.wait(10)
                answer = service.reply(body)
                data = answer if isinstance(answer, bytes) else json.dumps({"choices": [
                    {"finish_reason": service.finish, "message": {"content": answer}}]}).encode()
                try:
                    self.send_response(service.status)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *_):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)

    def texts(self):
        return [body["messages"][1]["content"] for _path, _key, body in self.requests]

    def polisher(self, words=(), key="sk-1"):
        return Polisher(lambda: Polishing(self.address, "fast", key), lambda: list(words))


class PolisherTests(unittest.TestCase):
    def setUp(self):
        self.service = Service(self)
        self.polisher = self.service.polisher()

    def test_the_text_goes_to_the_service_and_comes_back_tidy(self):
        self.assertEqual(self.polisher.polish_outcome("hello"), ("Tidy hello.", "polished"))
        path, key, body = self.service.requests[0]
        self.assertEqual((path, key, body["model"]), ("/v1/chat/completions", "Bearer sk-1", "fast"))

    def test_words_of_the_user_go_along(self):
        self.service.polisher(["KPro", "Caf\u00e9"]).polish("hello")
        self.assertIn('["KPro","Caf\u00e9"]', self.service.requests[0][2]["messages"][0]["content"])

    def test_whatever_goes_wrong_the_original_comes_back(self):
        cases = {
            "no words": lambda: setattr(self.service, "reply", lambda _: "  \u200b "),
            "broken answer": lambda: setattr(self.service, "reply", lambda _: b"{broken"),
            "no text": lambda: setattr(self.service, "reply", lambda _: b'{"choices": []}'),
            "half a character": lambda: setattr(self.service, "reply", lambda _: "bad\ud800"),
            "much too long": lambda: setattr(self.service, "reply", lambda _: "x" * (MAX_TEXT_CHARS + 1)),
            "cut off": lambda: (setattr(self.service, "reply", lambda _: "Hel"),
                                setattr(self.service, "finish", "length")),
            "refused": lambda: setattr(self.service, "status", 401),
        }
        for name, prepare in cases.items():
            with self.subTest(name):
                self.service.finish, self.service.status = "stop", 200
                prepare()
                self.assertEqual(self.polisher.polish_outcome("Exact \u539f\u6587"),
                                 ("Exact \u539f\u6587", "fallback"))

    def test_nothing_is_sent_without_a_key_or_without_words(self):
        self.assertEqual(self.service.polisher(key="").polish("hello"), "hello")
        for text in ("", "  ", "bad\x00", "bad\ud800", "x" * (MAX_TEXT_CHARS + 1)):
            self.assertEqual(self.polisher.polish_outcome(text), (text, "fallback"))
        self.assertEqual(self.service.requests, [])

    def test_no_service_there(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            address = f"http://127.0.0.1:{free.getsockname()[1]}"
        for address in (address, "nonsense", "ftp://x"):
            polisher = Polisher(lambda: Polishing(address, "fast", "sk-1"), list)
            self.assertEqual(polisher.polish_outcome("hello"), ("hello", "fallback"))
            self.assertIsNotNone(polisher.check(Polishing(address, "fast", "sk-1")))

    def test_thoughts_of_the_model_are_left_out(self):
        self.service.reply = lambda _: "<think>The user said hello.</think>\n\nHello."
        self.assertEqual(self.polisher.polish("hello"), "Hello.")

    def test_a_service_that_refuses_the_effort_setting_is_asked_without_it(self):
        def reply(request):
            self.service.status = 400 if "reasoning_effort" in request else 200
            return "Hello."

        self.service.reply = reply
        self.assertEqual(self.polisher.polish("hello"), "Hello.")
        self.assertEqual(self.polisher.polish("hello"), "Hello.")
        self.assertEqual(len(self.service.requests), 3)

    def test_a_slow_service_does_not_hold_up_the_text(self):
        self.service.hold = threading.Event()
        self.addCleanup(self.service.hold.set)
        with mock.patch("bridge.polish.MIN_TIMEOUT", 0.2):
            self.assertEqual(self.polisher.polish_outcome("hello"), ("hello", "timeout"))

    def test_the_user_skips_polishing(self):
        self.service.hold = threading.Event()
        self.addCleanup(self.service.hold.set)
        skip = threading.Event()
        threading.Timer(0.1, skip.set).start()
        start = time.monotonic()
        self.assertEqual(self.polisher.polish_outcome("hello", cancel_event=skip), ("hello", "skipped"))
        self.assertLess(time.monotonic() - start, 2)

    def test_the_connection_opened_during_the_talk_is_used(self):
        self.polisher.get_ready()
        self.assertTrue(wait_until(lambda: self.polisher._waiting))
        self.assertEqual(self.polisher.polish("hello"), "Tidy hello.")
        self.assertEqual(self.service.opened, 1)

    def test_a_connection_that_died_during_the_talk_is_replaced(self):
        self.polisher.get_ready()
        self.assertTrue(wait_until(lambda: self.polisher._waiting))
        self.polisher._waiting[1].sock.shutdown(socket.SHUT_RDWR)
        self.assertEqual(self.polisher.polish("hello"), "Tidy hello.")

    def test_a_text_polished_at_the_last_pause_is_not_sent_again(self):
        self.polisher.get_ready()
        self.polisher.polish_ahead("hello")
        self.assertEqual(self.polisher.polish("hello"), "Tidy hello.")
        self.assertEqual(self.service.texts(), ["hello"])

    def test_more_words_after_the_pause_are_polished_as_a_whole(self):
        self.polisher.get_ready()
        self.polisher.polish_ahead("hello")
        self.assertEqual(self.polisher.polish("hello there"), "Tidy hello there.")

    def test_a_failure_at_the_pause_is_tried_again(self):
        self.service.status = 500
        self.polisher.get_ready()
        self.polisher.polish_ahead("hello")
        self.assertTrue(wait_until(lambda: self.polisher._ahead._done.is_set()))
        self.service.status = 200
        self.assertEqual(self.polisher.polish("hello"), "Tidy hello.")

    def test_nothing_is_sent_at_a_pause_without_a_dictation(self):
        self.polisher.polish_ahead("hello")
        self.polisher.get_ready()
        self.polisher.let_go()
        self.polisher.polish_ahead("hello")
        time.sleep(0.05)
        self.assertEqual(self.service.requests, [])

    def test_the_test_of_new_settings_says_what_is_wrong(self):
        service = Polishing(self.service.address, "fast", "sk-2")
        self.assertIsNone(self.polisher.check(service))
        self.service.status = 401
        self.assertEqual(self.polisher.check(service).status, 401)


class PolishingTranscriberTests(unittest.TestCase):
    def test_a_recovered_dictation_is_polished_too(self):
        from passport import _PolishingTranscriber

        heard = mock.Mock(transcribe=lambda path: "hello")
        polisher = Service(self).polisher()
        self.assertEqual(_PolishingTranscriber(heard, polisher).transcribe("a.wav"), "Tidy hello.")


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, payload):
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, text="hello", on_transcribe=None):
        self.text = text
        self.on_transcribe = on_transcribe

    def transcribe(self, path):
        if self.on_transcribe is not None:
            self.on_transcribe()
        return self.text


class FakePaster:
    def __init__(self):
        self.texts = []

    def paste(self, text):
        self.texts.append(text)


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakePolisher:
    def __init__(self, result="Polished.", error=None, on_polish=None):
        self.result = result
        self.error = error
        self.on_polish = on_polish
        self.inputs = []

    def polish(self, text):
        self.inputs.append(text)
        if self.on_polish is not None:
            self.on_polish()
        if self.error is not None:
            raise self.error
        return self.result


class PipelinePolishTests(unittest.TestCase):
    def make(
        self,
        transcriber=None,
        polisher=None,
        enabled=True,
        focus=None,
        paster=None,
    ):
        events = []
        statuses = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber("bonjour Kubernetes"),
            paster or FakePaster(),
            focus or FakeFocus(7),
            on_status=lambda name, number: events.append((name, number)),
            on_dictation_status=statuses.append,
            polisher=polisher or FakePolisher("Bonjour, Kubernetes."),
            polish_enabled=lambda: enabled,
        )
        return pipeline, events, statuses

    def run_job(self, pipeline, validator=None):
        if validator is None:
            validator = lambda token: True
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_polishes_valid_text_and_reports_polishing_status(self):
        paster = FakePaster()
        polisher = FakePolisher("Bonjour, Kubernetes.")
        pipeline, events, statuses = self.make(polisher=polisher, paster=paster)
        try:
            self.run_job(pipeline)
        finally:
            pipeline.close()
        self.assertEqual(polisher.inputs, ["bonjour Kubernetes"])
        self.assertEqual(paster.texts, ["Bonjour, Kubernetes."])
        self.assertIn(("polishing", 0), events)
        self.assertIn(("pasted", len("Bonjour, Kubernetes.")), events)
        self.assertIn(DictationStatus.TRANSCRIBING, statuses)
        self.assertIn(DictationStatus.TYPED(len("Bonjour, Kubernetes.")), statuses)

    def test_disabled_polish_skips_polisher(self):
        paster = FakePaster()
        polisher = FakePolisher()
        pipeline, events, _statuses = self.make(
            transcriber=FakeTranscriber("raw text"),
            polisher=polisher,
            enabled=False,
            paster=paster,
        )
        try:
            self.run_job(pipeline)
        finally:
            pipeline.close()
        self.assertEqual(polisher.inputs, [])
        self.assertEqual(paster.texts, ["raw text"])
        self.assertNotIn(("polishing", 0), events)

    def test_a_connection_opened_ahead_is_closed_however_the_recording_ends(self):
        def talk(sink, control):
            control.press()
            for _ in range(8):
                sink.write(b"\x01")

        def turned_off(sink, control, state):
            state["on"] = False
            sink.flush()

        def cancelled(sink, control, state):
            control.abort()

        def link_lost(sink, control, state):
            control.link_lost()

        def too_long(sink, control, state):
            sink._max_frames = 8
            sink.write(b"\x01")

        def another_window(sink, control, state):
            state["focus"].hwnd = 9
            sink.flush()

        def no_words(sink, control, state):
            state["transcriber"].text = ""
            sink.flush()

        for end in (turned_off, cancelled, link_lost, too_long, another_window, no_words):
            with self.subTest(end=end.__name__):
                service = Service(self)
                polisher = service.polisher()
                state = {"on": True, "focus": FakeFocus(7), "transcriber": FakeTranscriber("raw")}
                paster = FakePaster()
                pipeline = DirectPipeline(
                    FakeDecoder(), state["transcriber"], paster, state["focus"],
                    polisher=polisher, polish_enabled=lambda: state["on"])
                sink = DirectSink(pipeline)
                control = DirectControl(sink, state["focus"], None, pipeline=pipeline)
                try:
                    talk(sink, control)
                    self.assertTrue(wait_until(lambda: service.opened == 1 and polisher._waiting))
                    end(sink, control, state)
                    self.assertTrue(pipeline.wait_idle(5))
                    self.assertTrue(wait_until(lambda: service.closed == service.opened))
                    self.assertEqual(paster.texts, ["raw"] if end is turned_off else [])
                finally:
                    pipeline.close()

    def test_a_connection_that_the_next_dictation_waits_for_stays(self):
        service = Service(self)
        polisher = service.polisher()
        on = [False]
        pipeline = DirectPipeline(
            FakeDecoder(), FakeTranscriber("raw"), FakePaster(), FakeFocus(7),
            polisher=polisher, polish_enabled=lambda: on[0])
        self.addCleanup(pipeline.close)

        def next_one_begins(_text):
            on[0] = True
            pipeline.expect_dictation()
            self.assertTrue(wait_until(lambda: service.opened == 1 and polisher._waiting))
            on[0] = False

        pipeline._paster.paste = next_one_begins
        self.run_job(pipeline)
        time.sleep(0.05)
        self.assertEqual(service.closed, 0)

    def test_polish_error_or_invalid_result_falls_back_to_exact_original(self):
        for polisher in (
            FakePolisher(error=RuntimeError("boom")),
            FakePolisher(""),
            FakePolisher("bad\x00result"),
            FakePolisher("bad\ud800"),
            FakePolisher("x" * (MAX_TEXT_CHARS + 1)),
        ):
            with self.subTest(polisher=polisher.result):
                paster = FakePaster()
                source = "Exact \u539f\u6587 Kubernetes"
                pipeline, _events, _statuses = self.make(
                    transcriber=FakeTranscriber(source),
                    polisher=polisher,
                    paster=paster,
                )
                try:
                    self.run_job(pipeline)
                finally:
                    pipeline.close()
                self.assertEqual(paster.texts, [source])

    def test_cancel_after_transcription_skips_polishing(self):
        valid = [True]

        def cancel():
            valid[0] = False

        paster = FakePaster()
        polisher = FakePolisher()
        pipeline, events, _statuses = self.make(
            transcriber=FakeTranscriber("hello", on_transcribe=cancel),
            polisher=polisher,
            paster=paster,
        )
        try:
            self.run_job(pipeline, validator=lambda token: valid[0])
        finally:
            pipeline.close()
        self.assertEqual(polisher.inputs, [])
        self.assertEqual(paster.texts, [])
        self.assertIn(("cancelled", 0), events)

    def test_cancel_during_polishing_skips_paste(self):
        valid = [True]
        paster = FakePaster()

        def cancel():
            valid[0] = False

        polisher = FakePolisher("changed", on_polish=cancel)
        pipeline, events, _statuses = self.make(
            polisher=polisher,
            paster=paster,
        )
        try:
            self.run_job(pipeline, validator=lambda token: valid[0])
        finally:
            pipeline.close()
        self.assertEqual(len(polisher.inputs), 1)
        self.assertEqual(paster.texts, [])
        self.assertIn(("cancelled", 0), events)

    def test_focus_change_during_polishing_skips_paste(self):
        focus = FakeFocus(7)
        paster = FakePaster()

        def move_focus():
            focus.hwnd = 8

        polisher = FakePolisher("changed", on_polish=move_focus)
        pipeline, events, _statuses = self.make(
            polisher=polisher,
            focus=focus,
            paster=paster,
        )
        try:
            self.run_job(pipeline)
        finally:
            pipeline.close()
        self.assertEqual(len(polisher.inputs), 1)
        self.assertEqual(paster.texts, [])
        self.assertIn(("focus_changed", 0), events)

    def test_polishing_event_maps_to_transcribing_for_the_device(self):
        self.assertEqual(
            status_from_direct_event("polishing", 0), DictationStatus.TRANSCRIBING
        )


if __name__ == "__main__":
    unittest.main()
