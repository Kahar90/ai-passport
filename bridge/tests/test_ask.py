import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import io
import json
import subprocess
import threading
import unittest
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

from bridge.ask import (
    AskConversation,
    AskImage,
    AskResult,
    AskSource,
    AskTurn,
    MAX_IMAGE_BYTES,
    answer_spans,
    plain_answer,
)
from bridge.direct import (
    ASK_ONLINE_TIMEOUT,
    EDIT_MIN_TIMEOUT,
    EditError,
    MAX_EDIT_STDOUT_BYTES,
    MAX_TEXT_CHARS,
    DirectPipeline,
    DirectSink,
    MinutesAsker,
)
from bridge.protocol import (
    STATUS_ANSWERED,
    DictationStatus,
    STATUS_UPDATED,
)
from bridge.status import status_from_direct_event


class FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False
        self.error = None

    def write(self, chunk):
        if self.error is not None:
            raise self.error
        self.data += chunk

    def close(self):
        self.closed = True


class FakeStdout:
    def __init__(self, data=b""):
        self._stream = io.BytesIO(data)

    def read(self, size=-1):
        return self._stream.read(size)


class FakeProcess:
    def __init__(self, stdout=b"", returncode=0, wait_exc=None, write_error=None):
        self.stdin = FakeStdin()
        if write_error is not None:
            self.stdin.error = write_error
        self.stdout = FakeStdout(stdout)
        self.returncode = returncode
        self.wait_exc = wait_exc
        self.killed = False
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_exc is not None:
            exc = self.wait_exc
            self.wait_exc = None
            raise exc
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePopen:
    def __init__(self, process=None, launch_exc=None):
        self.process = process
        self.launch_exc = launch_exc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.launch_exc is not None:
            raise self.launch_exc
        return self.process


def make_payload(text="hello", instruction="translate to French", editable=True, history=None):
    payload = {"text": text, "instruction": instruction, "editable": editable}
    if history is not None:
        payload["history"] = history
    return payload


class AskConversationTests(unittest.TestCase):
    def test_start_reads_snapshot_text_and_editable(self):
        snapshot = SimpleNamespace(text="hello", editable=True)
        conversation = AskConversation.start(snapshot)
        self.assertIs(conversation.snapshot, snapshot)
        self.assertEqual(conversation.original_text, "hello")
        self.assertEqual(conversation.text, "hello")
        self.assertTrue(conversation.editable)
        self.assertEqual(conversation.turns, ())

        editable_false = SimpleNamespace(text="read only", editable=False)
        self.assertFalse(AskConversation.start(editable_false).editable)
        for value in (None, True):
            with self.subTest(editable=value):
                snap = SimpleNamespace(text="text", editable=value)
                self.assertTrue(AskConversation.start(snap).editable)
        missing = AskConversation.start(SimpleNamespace(text="text"))
        self.assertTrue(missing.editable)

    def test_request_builds_payload_with_last_twelve_turns(self):
        conversation = AskConversation.start(SimpleNamespace(text="hello"))
        for index in range(14):
            conversation = conversation.after(
                f"q{index}", AskResult("answer", f"a{index}")
            )
        payload = conversation.request("next")
        self.assertEqual(
            payload,
            {
                "text": "hello",
                "instruction": "next",
                "editable": True,
                "history": [
                    {"question": f"q{index}", "answer": f"a{index}"}
                    for index in range(2, 14)
                ],
                "web": True,
            },
        )
        self.assertEqual(len(payload["history"]), 12)

    def test_after_answer_keeps_text_and_appends_turn(self):
        conversation = AskConversation.start(SimpleNamespace(text="hello"))
        updated = conversation.after("translate", AskResult("answer", "bonjour"))
        self.assertEqual(conversation.turns, ())
        self.assertEqual(updated.text, "hello")
        self.assertEqual(updated.original_text, "hello")
        self.assertEqual(updated.turns, (AskTurn("translate", "bonjour"),))
        self.assertEqual(updated.snapshot, conversation.snapshot)

    def test_after_replace_updates_text_and_records_replacement_answer(self):
        conversation = AskConversation.start(SimpleNamespace(text="hello", editable=True))
        updated = conversation.after("formal", AskResult("replace", "Good day."))
        self.assertEqual(conversation.text, "hello")
        self.assertEqual(updated.text, "Good day.")
        self.assertEqual(updated.original_text, "hello")
        self.assertEqual(
            updated.turns,
            (AskTurn("formal", "Replaced the selection with: Good day.", mode="replace"),),
        )
        self.assertEqual(updated.request("more")["text"], "Good day.")

    def test_replace_answer_fits_max_length_for_follow_up_history(self):
        conversation = AskConversation.start(
            SimpleNamespace(text="hello", editable=True)
        )
        replacement = "x" * MAX_TEXT_CHARS
        updated = conversation.after(
            "formal", AskResult("replace", replacement)
        )
        self.assertEqual(updated.text, replacement)
        answer = updated.turns[0].answer
        self.assertLessEqual(len(answer), MAX_TEXT_CHARS)
        self.assertTrue(answer.startswith("Replaced the selection with: "))
        payload = updated.request("next")
        self.assertLessEqual(len(payload["history"][0]["answer"]), MAX_TEXT_CHARS)
        process = FakeProcess(
            stdout=json.dumps({"mode": "answer", "text": "ok"}).encode("utf-8")
        )
        fake = FakePopen(process)
        asker = MinutesAsker("C:/Apps/Minutes.exe", popen=fake)
        self.assertEqual(asker.ask(payload), AskResult("answer", "ok"))
        self.assertEqual(len(fake.calls), 1)

    def test_is_follow_up_checks_missing_or_matching_selection_text(self):
        conversation = AskConversation.start(SimpleNamespace(text="hello", editable=True))
        replaced = conversation.after("formal", AskResult("replace", "Good day."))
        for snapshot in (
            None,
            SimpleNamespace(),
            SimpleNamespace(text=None),
            SimpleNamespace(text=""),
            SimpleNamespace(text="hello"),
        ):
            with self.subTest(snapshot=snapshot):
                self.assertTrue(conversation.is_follow_up(snapshot))
        self.assertTrue(replaced.is_follow_up(SimpleNamespace(text="Good day.")))
        self.assertTrue(replaced.is_follow_up(SimpleNamespace(text="hello")))
        self.assertFalse(replaced.is_follow_up(SimpleNamespace(text="other")))

    def test_result_mode_and_frozen_dataclasses(self):
        self.assertEqual(AskResult("replace", "x").mode, "replace")
        self.assertEqual(AskResult("answer", "x").mode, "answer")
        for mode in ("", "edit", "unsure", None):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    AskResult(mode, "x")
        with self.assertRaises(FrozenInstanceError):
            AskResult("answer", "x").text = "y"
        conversation = AskConversation.start(SimpleNamespace(text="hello"))
        with self.assertRaises(FrozenInstanceError):
            conversation.text = "other"

    def test_image_conversation_payload_follow_up_and_sources(self):
        image = AskImage("image/jpeg", b"\xff\xd8\xff")
        conversation = AskConversation.from_image(image, web=False)
        self.assertIsNone(conversation.snapshot)
        self.assertEqual(conversation.original_text, "")
        self.assertEqual(conversation.text, "")
        self.assertFalse(conversation.editable)
        self.assertEqual(conversation.turns, ())
        self.assertIs(conversation.image, image)
        self.assertFalse(conversation.web)
        self.assertEqual(
            conversation.request("what is this?"),
            {
                "text": "",
                "instruction": "what is this?",
                "editable": False,
                "history": [],
                "web": False,
                "image": {
                    "mime": "image/jpeg",
                    "data": "/9j/",
                },
            },
        )
        for snapshot in (
            None,
            SimpleNamespace(),
            SimpleNamespace(text=None),
            SimpleNamespace(text=""),
        ):
            with self.subTest(snapshot=snapshot):
                self.assertTrue(conversation.is_follow_up(snapshot))
        self.assertFalse(conversation.is_follow_up(SimpleNamespace(text="other")))

        source = AskSource("Example", "https://example.com/page")
        updated = conversation.after(
            "what is this?", AskResult("answer", "A cat.", (source,))
        )
        self.assertIs(updated.image, image)
        self.assertFalse(updated.web)
        self.assertEqual(updated.turns[0].sources, (source,))
        follow_up = updated.request("more")
        self.assertEqual(follow_up["image"]["data"], "/9j/")
        self.assertEqual(
            follow_up["history"], [{"question": "what is this?", "answer": "A cat."}]
        )

    def test_image_and_source_validation(self):
        for mime in ("", "image/gif", None):
            with self.subTest(mime=mime):
                with self.assertRaises(ValueError):
                    AskImage(mime, b"x")
        for data in (b"", "text", b"x" * (MAX_IMAGE_BYTES + 1)):
            with self.subTest(data=type(data)):
                with self.assertRaises(ValueError):
                    AskImage("image/png", data)
        for title, url in (
            ("", "https://example.com"),
            ("   ", "https://example.com"),
            ("Title", "ftp://example.com"),
            ("Title", "javascript:alert(1)"),
            ("Title", "https://"),
            ("Title", "https://example.com/a b"),
            ("Title", 5),
        ):
            with self.subTest(title=title, url=url):
                with self.assertRaises(ValueError):
                    AskSource(title, url)
        image = AskImage("image/png", b"png")
        with self.assertRaises(FrozenInstanceError):
            image.mime = "image/jpeg"
        with self.assertRaises(ValueError):
            AskConversation.from_image("not an image")
        with self.assertRaises(ValueError):
            AskConversation.from_image(image, web="yes")
        with self.assertRaises(ValueError):
            AskResult("answer", "x", ["bad"])
        with self.assertRaises(ValueError):
            AskTurn("q", "a", sources=["bad"])


class AnswerMarkdownTests(unittest.TestCase):
    def test_bold_bullets_and_headings_become_runs_without_markers(self):
        text = "This is the **Eiffel Tower**.\n* **Height**: 330 m\n- Built 1889\n## Facts"
        self.assertEqual(
            answer_spans(text),
            (
                ("This is the ", False),
                ("Eiffel Tower", True),
                (".\n\u2022 ", False),
                ("Height", True),
                (": 330 m\n\u2022 Built 1889\n", False),
                ("Facts", True),
            ),
        )
        self.assertEqual(
            plain_answer(text),
            "This is the Eiffel Tower.\n\u2022 Height: 330 m\n\u2022 Built 1889\nFacts",
        )

    def test_plain_text_and_arithmetic_stay_unchanged(self):
        for text in ("2 ** 3 = 8", "a*b and *c*", "plain", "", "**", "# "):
            with self.subTest(text=text):
                self.assertEqual(plain_answer(text), text)


class MinutesAskerTests(unittest.TestCase):
    def make(self, process, exe="C:/Apps/Minutes.exe"):
        fake = FakePopen(process)
        return fake, MinutesAsker(exe, popen=fake)

    def test_success_replace_sends_exact_utf8_json(self):
        process = FakeProcess(
            stdout=json.dumps(
                {"mode": "replace", "text": "Bonjour."}, ensure_ascii=False
            ).encode("utf-8")
        )
        fake, asker = self.make(process)
        payload = make_payload(
            text="hello",
            instruction="translate to French",
            editable=True,
            history=[{"question": "formal", "answer": "Hello."}],
        )
        result = asker.ask(payload)
        self.assertEqual(result, AskResult("replace", "Bonjour."))
        self.assertEqual(fake.calls[0][0], ["C:/Apps/Minutes.exe", "--ask-selection", "--json"])
        kwargs = fake.calls[0][1]
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["stdin"], subprocess.PIPE)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(
            process.stdin.data,
            json.dumps(
                {
                    "text": "hello",
                    "instruction": "translate to French",
                    "editable": True,
                    "history": [{"question": "formal", "answer": "Hello."}],
                    "web": True,
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        self.assertTrue(process.stdin.closed)
        self.assertGreaterEqual(process.waits[0], EDIT_MIN_TIMEOUT)

    def test_success_answer_and_optional_history(self):
        process = FakeProcess(
            stdout=json.dumps({"mode": "answer", "text": "42"}, ensure_ascii=False).encode(
                "utf-8"
            )
        )
        fake, asker = self.make(process)
        result = asker.ask(make_payload(text="six times seven", editable=False))
        self.assertEqual(result, AskResult("answer", "42"))
        self.assertEqual(
            json.loads(process.stdin.data.decode("utf-8")),
            {
                "text": "six times seven",
                "instruction": "translate to French",
                "editable": False,
                "history": [],
                "web": True,
            },
        )

    def test_answer_sources_are_validated_limited_and_deduplicated(self):
        raw_sources = [
            {"title": "", "url": "https://empty-title.example"},
            {"title": "Bad scheme", "url": "ftp://example.com"},
            {"title": "No host", "url": "https://"},
            "not an object",
            {"title": "One", "url": "https://one.example"},
            {"title": "One again", "url": "https://one.example"},
            {"title": "Two", "url": "http://two.example"},
            {"title": "Three", "url": "https://three.example"},
            {"title": "Four", "url": "https://four.example"},
            {"title": "Five", "url": "https://five.example"},
            {"title": "Six", "url": "https://six.example"},
        ]
        process = FakeProcess(
            stdout=json.dumps(
                {"mode": "answer", "text": "ok", "sources": raw_sources}
            ).encode("utf-8")
        )
        _, asker = self.make(process)
        result = asker.ask(make_payload())
        self.assertEqual(
            result.sources,
            (
                AskSource("One", "https://one.example"),
                AskSource("Two", "http://two.example"),
                AskSource("Three", "https://three.example"),
                AskSource("Four", "https://four.example"),
                AskSource("Five", "https://five.example"),
            ),
        )
        for bad_sources in ("nope", {}, None):
            with self.subTest(bad_sources=bad_sources):
                process = FakeProcess(
                    stdout=json.dumps(
                        {"mode": "answer", "text": "ok", "sources": bad_sources}
                    ).encode("utf-8")
                )
                _, asker = self.make(process)
                self.assertEqual(asker.ask(make_payload()).sources, ())

    def test_image_payload_and_web_flag_are_forwarded(self):
        image = AskImage("image/png", b"\x89PNG")
        conversation = AskConversation.from_image(image, web=False)
        process = FakeProcess(
            stdout=json.dumps({"mode": "answer", "text": "A chart"}).encode("utf-8")
        )
        fake, asker = self.make(process)
        result = asker.ask(conversation.request("describe it"))
        self.assertEqual(result, AskResult("answer", "A chart"))
        sent = json.loads(process.stdin.data.decode("utf-8"))
        self.assertEqual(sent["text"], "")
        self.assertEqual(sent["editable"], False)
        self.assertIs(sent["web"], False)
        self.assertEqual(
            sent["image"], {"mime": "image/png", "data": "iVBORw=="}
        )
        self.assertEqual(len(fake.calls), 1)
        self.assertGreaterEqual(process.waits[0], ASK_ONLINE_TIMEOUT)

    def test_web_answers_get_the_online_timeout_and_offline_stay_short(self):
        online = FakeProcess(stdout=b'{"mode": "answer", "text": "x"}')
        _, asker = self.make(online)
        asker.ask(make_payload(text="short", editable=False))
        self.assertGreaterEqual(online.waits[0], ASK_ONLINE_TIMEOUT)
        offline = FakeProcess(stdout=b'{"mode": "answer", "text": "x"}')
        _, asker = self.make(offline)
        payload = make_payload(text="short", editable=False)
        payload["web"] = False
        asker.ask(payload)
        self.assertLess(offline.waits[0], ASK_ONLINE_TIMEOUT)

    def test_invalid_image_and_web_payloads_do_not_launch(self):
        process = FakeProcess(stdout=b'{"mode": "answer", "text": "x"}')
        fake, asker = self.make(process)
        good_image = {"mime": "image/jpeg", "data": "/9j/"}
        invalid = [
            {"text": "", "instruction": "q", "editable": False, "history": []},
            {
                "text": "",
                "instruction": "q",
                "editable": True,
                "history": [],
                "image": good_image,
            },
            {
                "text": "",
                "instruction": "q",
                "editable": False,
                "history": [],
                "image": "not an object",
            },
            {
                "text": "",
                "instruction": "q",
                "editable": False,
                "history": [],
                "image": {"mime": "image/gif", "data": "/9j/"},
            },
            {
                "text": "",
                "instruction": "q",
                "editable": False,
                "history": [],
                "image": {"mime": "image/jpeg", "data": "not base64!"},
            },
            {
                "text": "",
                "instruction": "q",
                "editable": False,
                "history": [],
                "image": {"mime": "image/jpeg", "data": ""},
            },
            {
                "text": "",
                "instruction": "q",
                "editable": False,
                "history": [],
                "image": {
                    "mime": "image/jpeg",
                    "data": "x" * (4 * ((MAX_IMAGE_BYTES + 2) // 3) + 8),
                },
            },
        ]
        for web in ("yes", 1, None):
            payload = make_payload()
            payload["web"] = web
            invalid.append(payload)
        for payload in invalid:
            with self.subTest(payload=str(payload)[:120]):
                with self.assertRaises(EditError):
                    asker.ask(payload)
        self.assertEqual(fake.calls, [])

    def test_image_answer_rejects_replace_output(self):
        process = FakeProcess(stdout=b'{"mode": "replace", "text": "changed"}')
        fake, asker = self.make(process)
        payload = {
            "text": "",
            "instruction": "q",
            "editable": False,
            "history": [],
            "image": {"mime": "image/jpeg", "data": "/9j/"},
        }
        with self.assertRaises(EditError):
            asker.ask(payload)
        self.assertEqual(len(fake.calls), 1)

    def test_read_only_selection_rejects_replace_output(self):
        process = FakeProcess(stdout=b'{"mode": "replace", "text": "changed"}')
        fake, asker = self.make(process)
        with self.assertRaises(EditError):
            asker.ask(make_payload(editable=False))
        self.assertEqual(len(fake.calls), 1)

    def test_invalid_output_raises_edit_error(self):
        cases = (
            (FakeProcess(stdout=b'{"mode": "answer", "text": "x"}', returncode=3), False),
            (FakeProcess(stdout=b""), False),
            (FakeProcess(stdout=b"not json"), False),
            (FakeProcess(stdout=b"[]"), False),
            (FakeProcess(stdout=b'{"text": "x"}'), False),
            (FakeProcess(stdout=b'{"mode": "other", "text": "x"}'), False),
            (FakeProcess(stdout=b'{"mode": "answer"}'), False),
            (FakeProcess(stdout=b'{"mode": "answer", "text": 5}'), False),
            (FakeProcess(stdout=b'{"mode": "answer", "text": ""}'), False),
            (FakeProcess(stdout=b'{"mode": "answer", "text": "   "}'), False),
            (FakeProcess(stdout=b'{"mode": "answer", "text": "a\\u0000b"}'), False),
            (FakeProcess(stdout=b'{"mode": "answer", "text": "\\ud800"}'), False),
            (FakeProcess(stdout=b'{"mode": "answer", "text": "\xff"}'), False),
            (
                FakeProcess(
                    stdout=b'{"mode": "answer", "text": "' + b"x" * (MAX_TEXT_CHARS + 1) + b'"}'
                ),
                False,
            ),
            (FakeProcess(stdout=b"x" * (MAX_EDIT_STDOUT_BYTES + 100)), False),
            (
                FakeProcess(wait_exc=subprocess.TimeoutExpired(["Minutes.exe"], 1.0)),
                True,
            ),
        )
        for process, should_kill in cases:
            with self.subTest(process=process):
                _, asker = self.make(process)
                with self.assertRaises(EditError):
                    asker.ask(make_payload())
                if should_kill:
                    self.assertTrue(process.killed)

    def test_launch_error_and_invalid_payload_do_not_launch(self):
        fake = FakePopen(launch_exc=OSError(2, "missing"))
        asker = MinutesAsker("C:/missing.exe", popen=fake)
        with self.assertRaises(EditError):
            asker.ask(make_payload())
        self.assertEqual(len(fake.calls), 1)

        process = FakeProcess(stdout=b'{"mode": "answer", "text": "x"}')
        fake, asker = self.make(process)
        invalid_payloads = (
            None,
            [],
            {},
            make_payload(text=""),
            make_payload(text=None),
            make_payload(instruction=""),
            make_payload(instruction=None),
            make_payload(text="bad\x00text"),
            make_payload(text="bad\ud800text"),
            make_payload(instruction="bad\x00text"),
            make_payload(text="x" * (MAX_TEXT_CHARS + 1)),
            make_payload(instruction="x" * (MAX_TEXT_CHARS + 1)),
        )
        for editable in (None, "yes", 1):
            payload = make_payload()
            payload["editable"] = editable
            invalid_payloads += (payload,)
        missing_editable = make_payload()
        del missing_editable["editable"]
        invalid_payloads += (missing_editable,)
        for history in (
            "nope",
            {},
            [{"question": "q", "answer": "a"}] * 13,
            ["turn"],
            [{"question": "q"}],
            [{"question": 5, "answer": "a"}],
            [{"question": "q", "answer": "bad\x00"}],
            [{"question": "q" * (MAX_TEXT_CHARS + 1), "answer": "a"}],
        ):
            invalid_payloads += (make_payload(history=history),)
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(EditError):
                    asker.ask(payload)
        self.assertEqual(fake.calls, [])

    def test_cancelled_asker_refuses_later_ask_without_launch(self):
        process = FakeProcess(stdout=b'{"mode": "answer", "text": "x"}')
        fake, asker = self.make(process)
        asker.cancel()
        asker.cancel()
        with self.assertRaises(EditError):
            asker.ask(make_payload())
        self.assertEqual(fake.calls, [])

    def test_validation(self):
        with self.assertRaises(Exception):
            MinutesAsker("")


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, frame):
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, text="make it formal"):
        self.text = text
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        return self.text


class FakeSelection:
    def __init__(self, text="hello", editable=True, replace_result=True):
        self.snapshot = SimpleNamespace(text=text, editable=editable)
        self.replace_result = replace_result
        self.replaces = []

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        return self.replace_result


class FakeFocus:
    def current(self):
        return 7


class FakePaster:
    def paste(self, text):
        raise AssertionError("paste must not run for asks")


class FakeAsker:
    def __init__(self, results=None, error=None):
        self.results = list(results or [])
        self.error = error
        self.payloads = []
        self.cancel_count = 0

    def ask(self, payload):
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        if not self.results:
            raise EditError("missing fake result")
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def cancel(self):
        self.cancel_count += 1


class PipelineAskTests(unittest.TestCase):
    def make(self, asker, selection=None, transcriber=None, web_enabled=None):
        self.transcriber = transcriber or FakeTranscriber()
        self.selection = selection if selection is not None else FakeSelection()
        self.events = []
        self.statuses = []
        self.recovery = []
        self.conversations = []
        return DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            editor=None,
            asker=asker,
            selection=self.selection,
            on_edit_recovery=lambda original, result: self.recovery.append(
                (original, result)
            ),
            on_conversation=lambda conversation, result: self.conversations.append(
                (conversation, result)
            ),
            web_enabled=web_enabled,
        )

    def run_edit(self, pipeline, snapshot, validator=None):
        if validator is None:
            validator = lambda token: True
        self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_answer_mode_emits_answered_and_never_replaces(self):
        selection = FakeSelection(text="six times seven", editable=True)
        asker = FakeAsker([AskResult("answer", "42")])
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertEqual(
            asker.payloads,
            [
                {
                    "text": "six times seven",
                    "instruction": "make it formal",
                    "editable": True,
                    "history": [],
                    "web": True,
                }
            ],
        )
        self.assertEqual(selection.replaces, [])
        self.assertEqual(
            self.statuses, [DictationStatus.EDITING, DictationStatus.ANSWERED(2)]
        )
        self.assertEqual(
            self.statuses[-1].sequence, (STATUS_ANSWERED << 24) | 2
        )
        self.assertIn(("answered", 2), self.events)
        self.assertEqual(pipeline.conversation.turns, (AskTurn("make it formal", "42"),))
        self.assertEqual(len(self.conversations), 1)
        self.assertIs(self.conversations[0][0], pipeline.conversation)
        self.assertEqual(self.conversations[0][1], AskResult("answer", "42"))
        self.assertEqual(self.recovery, [("six times seven", None)])
        self.assertIsNone(pipeline.last_edit_result)

    def test_replace_mode_replaces_selection_and_updates_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("replace", "Bonjour.")])
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertEqual(selection.replaces, [(selection.snapshot, "Bonjour.")])
        self.assertEqual(
            self.statuses,
            [DictationStatus.EDITING, DictationStatus.UPDATED(len("Bonjour."))],
        )
        self.assertEqual(pipeline.conversation.text, "Bonjour.")
        self.assertEqual(
            self.recovery, [("hello", None), ("hello", "Bonjour.")]
        )

    def test_follow_up_with_empty_snapshot_sends_history_and_never_selects(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker(
            [AskResult("answer", "bonjour"), AskResult("answer", "salut")]
        )
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.payloads), 2)
        self.assertEqual(
            asker.payloads[1],
            {
                "text": "hello",
                "instruction": "make it formal",
                "editable": True,
                "history": [
                    {"question": "make it formal", "answer": "bonjour"}
                ],
                "web": True,
            },
        )
        self.assertNotIn(("select_text", 0), self.events)
        self.assertEqual(
            self.statuses,
            [
                DictationStatus.EDITING,
                DictationStatus.ANSWERED(7),
                DictationStatus.EDITING,
                DictationStatus.ANSWERED(5),
            ],
        )
        self.assertEqual(len(pipeline.conversation.turns), 2)

    def test_follow_up_replace_with_empty_snapshot_uses_original_snapshot(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "bonjour"), AskResult("replace", "Hi")])
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.run_edit(pipeline, SimpleNamespace(text=None))
        finally:
            pipeline.close()
        self.assertEqual(selection.replaces, [(selection.snapshot, "Hi")])
        self.assertEqual(
            self.statuses[-1], DictationStatus.UPDATED(len("Hi"))
        )
        self.assertEqual(pipeline.conversation.original_text, "hello")

    def test_different_selection_starts_new_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "one"), AskResult("answer", "two")])
        pipeline = self.make(asker, selection=selection)
        second = SimpleNamespace(text="goodbye", editable=False)
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.run_edit(pipeline, second)
        finally:
            pipeline.close()
        self.assertEqual(
            asker.payloads[1],
            {
                "text": "goodbye",
                "instruction": "make it formal",
                "editable": False,
                "history": [],
                "web": True,
            },
        )
        self.assertIs(pipeline.conversation.snapshot, second)
        self.assertEqual(pipeline.conversation.original_text, "goodbye")

    def test_typed_follow_up_skips_transcription_and_requires_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "bonjour"), AskResult("answer", "be brief")])
        pipeline = self.make(asker, selection=selection)
        try:
            self.assertFalse(pipeline.submit_typed("be brief"))
            self.assertEqual(asker.payloads, [])
            self.assertEqual(self.statuses, [])

            self.run_edit(pipeline, selection.snapshot)
            self.assertTrue(pipeline.submit_typed("be brief"))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(self.transcriber.paths), 1)
        self.assertEqual(asker.payloads[1]["instruction"], "be brief")
        self.assertEqual(
            asker.payloads[1]["history"],
            [{"question": "make it formal", "answer": "bonjour"}],
        )
        self.assertEqual(
            self.statuses,
            [
                DictationStatus.EDITING,
                DictationStatus.ANSWERED(7),
                DictationStatus.EDITING,
                DictationStatus.ANSWERED(8),
            ],
        )
        self.assertEqual(len(pipeline.conversation.turns), 2)

    def test_image_follow_up_through_sink_begin_edit_and_flush(self):
        selection = FakeSelection(text="hello", editable=True)
        source = AskSource("Cats", "https://cats.example")
        asker = FakeAsker(
            [
                AskResult("answer", "A cat.", (source,)),
                AskResult("answer", "It is sleeping."),
            ]
        )
        pipeline = self.make(asker, selection=selection)
        sink = DirectSink(pipeline)
        image = AskImage("image/jpeg", b"\xff\xd8\xff")
        try:
            self.assertTrue(pipeline.start_image_conversation(image))
            sink.begin_edit(1, SimpleNamespace(text=""))
            sink.write(b"\x01")
            sink.flush()
            self.assertTrue(pipeline.wait_idle(5.0))
            first = asker.payloads[0]
            self.assertEqual(first["text"], "")
            self.assertEqual(first["instruction"], "make it formal")
            self.assertEqual(first["editable"], False)
            self.assertEqual(
                first["image"], {"mime": "image/jpeg", "data": "/9j/"}
            )
            self.assertTrue(first["web"])
            self.assertEqual(pipeline.conversation.turns[0].sources, (source,))
            self.assertIs(pipeline.conversation.image, image)
            self.assertEqual(pipeline.conversation.text, "")

            sink.begin_edit(2, SimpleNamespace(text=""))
            sink.write(b"\x01")
            sink.flush()
            self.assertTrue(pipeline.wait_idle(5.0))
            second = asker.payloads[1]
            self.assertEqual(second["text"], "")
            self.assertEqual(
                second["image"], {"mime": "image/jpeg", "data": "/9j/"}
            )
            self.assertEqual(
                second["history"],
                [{"question": "make it formal", "answer": "A cat."}],
            )
            self.assertEqual(len(pipeline.conversation.turns), 2)
            self.assertEqual(selection.replaces, [])
        finally:
            pipeline.close()

    def test_edit_created_conversation_reads_web_toggle(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = self.make(asker, selection=selection, web_enabled=lambda: False)
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.assertIs(pipeline.conversation.web, False)
            self.assertIs(asker.payloads[0]["web"], False)
        finally:
            pipeline.close()

    def test_web_enabled_falls_back_to_conversation_callback(self):
        selection = FakeSelection(text="hello", editable=True)

        class Controller:
            def __init__(self, web):
                self.web = web
                self.seen = []

            def web_enabled(self):
                return self.web

            def __call__(self, conversation, result):
                self.seen.append((conversation, result))

        controller = Controller(False)
        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            editor=None,
            asker=asker,
            selection=selection,
            on_conversation=controller,
        )
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.assertIs(pipeline.conversation.web, False)
            self.assertIs(asker.payloads[0]["web"], False)
        finally:
            pipeline.close()

        controller = Controller(False)
        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            editor=None,
            asker=asker,
            selection=selection,
            on_conversation=controller,
            web_enabled=lambda: True,
        )
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.assertIs(pipeline.conversation.web, True)
            self.assertIs(asker.payloads[0]["web"], True)
        finally:
            pipeline.close()

    def test_read_only_replace_is_rejected_and_conversation_unchanged(self):
        selection = FakeSelection(text="read only", editable=False)
        asker = FakeAsker([AskResult("replace", "changed")])
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertEqual(asker.payloads[0]["editable"], False)
        self.assertEqual(selection.replaces, [])
        self.assertEqual(
            self.statuses, [DictationStatus.EDITING, DictationStatus.EDIT_FAILED(0)]
        )
        self.assertIsNone(pipeline.conversation)
        self.assertIsNone(pipeline.last_edit_result)

    def test_asker_error_and_invalid_result_fail_closed(self):
        cases = (
            FakeAsker(error=EditError("no")),
            FakeAsker([SimpleNamespace(mode="answer", text="   ")]),
            FakeAsker([SimpleNamespace(mode="other", text="x")]),
            FakeAsker([SimpleNamespace(mode="answer", text="bad\x00text")]),
        )
        for asker in cases:
            with self.subTest(asker=asker):
                selection = FakeSelection(text="hello", editable=True)
                self.events = []
                self.statuses = []
                self.recovery = []
                self.conversations = []
                self.transcriber = FakeTranscriber()
                self.selection = selection
                pipeline = DirectPipeline(
                    FakeDecoder(),
                    self.transcriber,
                    FakePaster(),
                    FakeFocus(),
                    on_status=lambda name, number: self.events.append((name, number)),
                    on_dictation_status=self.statuses.append,
                    asker=asker,
                    selection=selection,
                )
                try:
                    self.run_edit(pipeline, selection.snapshot)
                finally:
                    pipeline.close()
                self.assertEqual(
                    self.statuses,
                    [DictationStatus.EDITING, DictationStatus.EDIT_FAILED(0)],
                )
                self.assertEqual(selection.replaces, [])
                self.assertIsNone(pipeline.conversation)
                self.assertIsNone(pipeline.last_edit_result)


class PipelineAskWireTests(unittest.TestCase):
    def make(self, asker, selection=None, web_enabled=None):
        self.selection = selection if selection is not None else FakeSelection()
        self.events = []
        self.statuses = []
        self.recovery = []
        self.conversations = []
        self.states = []
        return DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            editor=None,
            asker=asker,
            selection=self.selection,
            on_edit_recovery=lambda original, result: self.recovery.append(
                (original, result)
            ),
            on_conversation=lambda conversation, result: self.conversations.append(
                (conversation, result)
            ),
            on_ask_state=lambda state, question=None: self.states.append(
                (state, question)
            ),
            web_enabled=web_enabled,
        )

    def test_start_conversation_builds_empty_conversation_and_validates(self):
        pipeline = self.make(FakeAsker())
        try:
            snapshot = SimpleNamespace(text="hello", editable=True)
            self.assertTrue(pipeline.start_conversation(snapshot))
            conversation = pipeline.conversation
            self.assertIs(conversation.snapshot, snapshot)
            self.assertEqual(conversation.original_text, "hello")
            self.assertEqual(conversation.text, "hello")
            self.assertTrue(conversation.editable)
            self.assertEqual(conversation.turns, ())
            for bad in (
                None,
                SimpleNamespace(),
                SimpleNamespace(text=""),
                SimpleNamespace(text=None),
                SimpleNamespace(text="bad\x00"),
            ):
                with self.subTest(bad=bad):
                    self.assertFalse(pipeline.start_conversation(bad))
            self.assertIs(pipeline.conversation, conversation)
            with pipeline._lock:
                pipeline._busy = True
            try:
                self.assertFalse(
                    pipeline.start_conversation(SimpleNamespace(text="other"))
                )
            finally:
                with pipeline._lock:
                    pipeline._busy = False
            self.assertIs(pipeline.conversation, conversation)
        finally:
            pipeline.close()
        self.assertFalse(pipeline.start_conversation(SimpleNamespace(text="hello")))

        no_asker = self.make(None)
        try:
            self.assertFalse(
                no_asker.start_conversation(SimpleNamespace(text="hello"))
            )
            self.assertIsNone(no_asker.conversation)
        finally:
            no_asker.close()

    def test_start_image_conversation_builds_image_conversation_and_validates(self):
        image = AskImage("image/png", b"\x89PNG")
        pipeline = self.make(FakeAsker())
        try:
            self.assertTrue(pipeline.start_image_conversation(image))
            conversation = pipeline.conversation
            self.assertIsNone(conversation.snapshot)
            self.assertEqual(conversation.original_text, "")
            self.assertEqual(conversation.text, "")
            self.assertFalse(conversation.editable)
            self.assertIs(conversation.image, image)
            self.assertIs(conversation.web, True)
            for bad in (None, "image", b"bytes"):
                with self.subTest(bad=bad):
                    self.assertFalse(pipeline.start_image_conversation(bad))
            self.assertIs(pipeline.conversation, conversation)
            with pipeline._lock:
                pipeline._busy = True
            try:
                other = AskImage("image/jpeg", b"\xff\xd8\xff")
                self.assertFalse(pipeline.start_image_conversation(other))
            finally:
                with pipeline._lock:
                    pipeline._busy = False
            self.assertIs(pipeline.conversation, conversation)
        finally:
            pipeline.close()
        no_asker = self.make(None)
        try:
            self.assertFalse(no_asker.start_image_conversation(image))
            self.assertIsNone(no_asker.conversation)
        finally:
            no_asker.close()

    def test_web_toggle_used_when_creating_conversations(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker(
            [AskResult("answer", "one"), AskResult("answer", "two")]
        )
        pipeline = self.make(asker, selection, web_enabled=lambda: False)
        image = AskImage("image/jpeg", b"\xff\xd8\xff")
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertIs(pipeline.conversation.web, False)
            self.assertTrue(pipeline.submit_typed("first"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertIs(asker.payloads[0]["web"], False)
            pipeline.end_conversation()
            self.assertTrue(pipeline.start_image_conversation(image))
            self.assertIs(pipeline.conversation.web, False)
            self.assertIs(pipeline.conversation.image, image)
            self.assertTrue(pipeline.submit_typed("second"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertIs(asker.payloads[1]["web"], False)
            self.assertEqual(
                asker.payloads[1]["image"],
                {"mime": "image/jpeg", "data": "/9j/"},
            )
        finally:
            pipeline.close()

        def broken():
            raise RuntimeError("no config")

        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = self.make(asker, selection, web_enabled=broken)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertIs(pipeline.conversation.web, False)
            self.assertTrue(pipeline.submit_typed("question"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertIs(asker.payloads[0]["web"], False)
        finally:
            pipeline.close()

    def test_apply_answer_replaces_selection_for_editable_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "short")])
        pipeline = self.make(asker, selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("make shorter"))
            self.assertTrue(pipeline.wait_idle(5.0))
            conversation = pipeline.conversation
            self.assertEqual(
                conversation.turns,
                (AskTurn("make shorter", "short", mode="answer", typed=True),),
            )
            before = len(self.conversations)
            self.assertTrue(pipeline.apply_answer())
            self.assertEqual(selection.replaces, [(selection.snapshot, "short")])
            updated = pipeline.conversation
            self.assertEqual(updated.text, "short")
            self.assertEqual(updated.original_text, "hello")
            self.assertEqual(
                updated.turns[-1],
                AskTurn(
                    "make shorter",
                    "Replaced the selection with: short",
                    mode="replace",
                    typed=True,
                ),
            )
            self.assertEqual(pipeline.last_edit_result, "short")
            self.assertEqual(len(self.conversations), before + 1)
            self.assertEqual(self.conversations[-1][0], updated)
            self.assertEqual(
                self.conversations[-1][1], AskResult("replace", "short")
            )
            self.assertFalse(pipeline.apply_answer())
            self.assertEqual(selection.replaces, [(selection.snapshot, "short")])
            self.assertIs(pipeline.conversation, updated)
        finally:
            pipeline.close()

    def test_apply_answer_writes_plain_text_without_markdown(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "Use **per-call** timeouts")])
        pipeline = self.make(asker, selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("rewrite"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertTrue(pipeline.apply_answer())
            self.assertEqual(
                selection.replaces, [(selection.snapshot, "Use per-call timeouts")]
            )
        finally:
            pipeline.close()

    def test_apply_answer_rejects_read_only_and_failed_replace(self):
        selection = FakeSelection(text="read only", editable=False)
        asker = FakeAsker([AskResult("answer", "summary")])
        pipeline = self.make(asker, selection)
        try:
            self.assertFalse(pipeline.apply_answer())
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertFalse(pipeline.apply_answer())
            self.assertTrue(pipeline.submit_typed("summarize"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(pipeline.conversation.turns), 1)
            self.assertFalse(pipeline.apply_answer())
            self.assertEqual(selection.replaces, [])
            self.assertEqual(len(pipeline.conversation.turns), 1)
            self.assertIsNone(pipeline.last_edit_result)
        finally:
            pipeline.close()

        failing = FakeSelection(text="hello", editable=True, replace_result=False)
        asker = FakeAsker([AskResult("answer", "changed")])
        pipeline = self.make(asker, failing)
        try:
            self.assertTrue(pipeline.start_conversation(failing.snapshot))
            self.assertTrue(pipeline.submit_typed("change it"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertFalse(pipeline.apply_answer())
            self.assertEqual(failing.replaces, [(failing.snapshot, "changed")])
            self.assertEqual(pipeline.conversation.turns[-1].mode, "answer")
            self.assertEqual(pipeline.conversation.text, "hello")
        finally:
            pipeline.close()

    def test_on_ask_state_reports_thinking_done_and_failed(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = self.make(asker, selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("say ok"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(self.states, [("thinking", "say ok"), ("done", None)])
        finally:
            pipeline.close()

        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker(error=EditError("no"))
        pipeline = self.make(asker, selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("say ok"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(
                self.states, [("thinking", "say ok"), ("failed", None)]
            )
        finally:
            pipeline.close()

    def test_end_conversation_cancels_in_flight_ask_and_drops_callbacks(self):
        selection = FakeSelection(text="hello", editable=True)
        entered = threading.Event()
        release = threading.Event()

        class BlockingAsker:
            def __init__(self):
                self.cancelled = 0

            def ask(self, payload):
                entered.set()
                release.wait(5.0)
                return AskResult("answer", "late answer")

            def cancel(self):
                self.cancelled += 1

        asker = BlockingAsker()
        pipeline = self.make(asker, selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("slow question"))
            self.assertTrue(entered.wait(5.0))
            pipeline.end_conversation()
            release.set()
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertIsNone(pipeline.conversation)
            self.assertEqual(self.conversations, [])
            self.assertEqual(self.states, [("thinking", "slow question")])
            self.assertEqual(selection.replaces, [])
            self.assertNotIn(("answered", 1), self.events)
            self.assertNotIn(("done", None), self.states)
            self.assertNotIn(("failed", None), self.states)
        finally:
            release.set()
            pipeline.close()

    def test_sink_begin_edit_reports_listening_only_with_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        pipeline = self.make(FakeAsker(), selection)
        sink = DirectSink(pipeline)
        try:
            snapshot = SimpleNamespace(text="hello")
            sink.begin_edit(1, snapshot)
            self.assertEqual(self.states, [])
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            sink.begin_edit(2, snapshot)
            self.assertEqual(self.states, [("listening", None)])
        finally:
            pipeline.close()

    def test_on_conversation_object_receives_attach_and_ask_state(self):
        class Controller:
            def __init__(self):
                self.pipeline = None
                self.states = []
                self.conversations = []

            def attach_pipeline(self, pipeline):
                self.pipeline = pipeline

            def on_ask_state(self, state, question=None):
                self.states.append((state, question))

            def __call__(self, conversation, result):
                self.conversations.append((conversation, result))

        controller = Controller()
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: None,
            editor=None,
            asker=asker,
            selection=selection,
            on_conversation=controller,
        )
        try:
            self.assertIs(controller.pipeline, pipeline)
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("hi"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(controller.states, [("thinking", "hi"), ("done", None)])
            self.assertEqual(len(controller.conversations), 1)
        finally:
            pipeline.close()


class AnsweredProtocolTests(unittest.TestCase):
    def test_answered_overlay_label(self):
        from bridge.overlay import EDIT_RESULTS, OUTCOMES

        self.assertIn("answered", OUTCOMES)
        self.assertEqual(EDIT_RESULTS["answered"][0], "Answer ready")

    def test_answered_status_code_and_factory(self):
        self.assertEqual(STATUS_ANSWERED, 11)
        status = DictationStatus.ANSWERED(5)
        self.assertEqual(status, DictationStatus(11, 5))
        self.assertEqual(status.sequence, (11 << 24) | 5)
        self.assertEqual(DictationStatus.ANSWERED(0), DictationStatus(11, 0))
        self.assertEqual(
            status_from_direct_event("answered", 5), DictationStatus.ANSWERED(5)
        )
        with self.assertRaises(ValueError):
            DictationStatus.ANSWERED(-1)


if __name__ == "__main__":
    unittest.main()
