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
    resolve_direct_copy,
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
                    {"question": "q0", "answer": "a0"},
                    *[
                        {"question": f"q{index}", "answer": f"a{index}"}
                        for index in range(3, 14)
                    ],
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

    def test_companion_fields_and_is_companion(self):
        conversation = AskConversation.companion(1234, web=False)
        self.assertEqual(conversation.window, 1234)
        self.assertIsNone(conversation.snapshot)
        self.assertEqual(conversation.original_text, "")
        self.assertEqual(conversation.text, "")
        self.assertFalse(conversation.editable)
        self.assertEqual(conversation.turns, ())
        self.assertIsNone(conversation.image)
        self.assertFalse(conversation.web)
        self.assertTrue(conversation.is_companion)
        self.assertFalse(AskConversation.start(SimpleNamespace(text="hi")).is_companion)
        self.assertFalse(
            AskConversation.from_image(AskImage("image/png", b"x")).is_companion
        )
        for bad in (-1, True, "5", None):
            with self.subTest(window=bad):
                with self.assertRaises(ValueError):
                    AskConversation.companion(bad)
        with self.assertRaises(ValueError):
            AskConversation.companion(5, web="yes")
        zero = AskConversation.companion(0)
        self.assertEqual(zero.window, 0)
        self.assertTrue(zero.is_companion)

    def test_request_adds_screen_only_for_companion_with_screen(self):
        companion = AskConversation.companion(7)
        screen = AskImage("image/jpeg", b"\xff\xd8jpeg")
        self.assertEqual(
            companion.request("what is this?", screen),
            {
                "text": "",
                "instruction": "what is this?",
                "editable": False,
                "history": [],
                "web": True,
                "screen": {"mime": "image/jpeg", "data": "/9hqcGVn"},
            },
        )
        self.assertNotIn("screen", companion.request("what is this?"))
        self.assertNotIn("screen", companion.request("what is this?", None))
        selection = AskConversation.start(SimpleNamespace(text="hello"))
        self.assertNotIn("screen", selection.request("next", screen))
        image = AskConversation.from_image(AskImage("image/png", b"x"))
        self.assertNotIn("screen", image.request("describe", screen))

    def test_task_result_mode_and_background_validation(self):
        task = AskResult("task", "open notepad", background=True)
        self.assertEqual(task.mode, "task")
        self.assertEqual(task.text, "open notepad")
        self.assertIs(task.background, True)
        self.assertIs(task.sources, ())
        self.assertIs(AskResult("task", "x").background, False)
        for text in ("", "   ", None, 5):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    AskResult("task", text)
        source = AskSource("One", "https://one.example")
        with self.assertRaises(ValueError):
            AskResult("task", "x", (source,))
        for background in ("yes", 1, None):
            with self.subTest(background=background):
                with self.assertRaises(ValueError):
                    AskResult("task", "x", background=background)
        with self.assertRaises(ValueError):
            AskResult("answer", "x", background="yes")

    def test_request_adds_task_only_for_companion(self):
        companion = AskConversation.companion(7)
        self.assertIs(companion.request("open notepad", task=True)["task"], True)
        self.assertNotIn("task", companion.request("what is this?"))
        self.assertNotIn("task", companion.request("what is this?", task=False))
        screen = AskImage("image/jpeg", b"\xff\xd8jpeg")
        payload = companion.request("open notepad", screen, task=True)
        self.assertEqual(
            payload["screen"], {"mime": "image/jpeg", "data": "/9hqcGVn"}
        )
        self.assertIs(payload["task"], True)
        selection = AskConversation.start(SimpleNamespace(text="hello"))
        self.assertNotIn("task", selection.request("next", task=True))
        image = AskConversation.from_image(AskImage("image/png", b"x"))
        self.assertNotIn("task", image.request("describe", task=True))

    def test_after_keeps_window_and_used_screen(self):
        companion = AskConversation.companion(7)
        updated = companion.after(
            "q", AskResult("answer", "a", used_screen=True)
        )
        self.assertEqual(updated.window, 7)
        self.assertTrue(updated.is_companion)
        self.assertTrue(updated.turns[0].used_screen)
        self.assertFalse(updated.turns[0].typed)
        plain = companion.after("q", AskResult("answer", "a"))
        self.assertFalse(plain.turns[0].used_screen)
        self.assertEqual(plain.window, 7)

    def test_is_follow_up_for_companion(self):
        companion = AskConversation.companion(7)
        for snapshot in (
            None,
            SimpleNamespace(),
            SimpleNamespace(text=None),
            SimpleNamespace(text=""),
        ):
            with self.subTest(snapshot=snapshot):
                self.assertTrue(companion.is_follow_up(snapshot))
        self.assertFalse(companion.is_follow_up(SimpleNamespace(text="other")))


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

    def test_used_screen_only_real_true_counts(self):
        cases = [
            ({"mode": "answer", "text": "ok", "used_screen": True}, True),
            ({"mode": "answer", "text": "ok", "used_screen": False}, False),
            ({"mode": "answer", "text": "ok"}, False),
            ({"mode": "answer", "text": "ok", "used_screen": "true"}, False),
            ({"mode": "answer", "text": "ok", "used_screen": 1}, False),
        ]
        for reply, expected in cases:
            with self.subTest(reply=reply):
                process = FakeProcess(
                    stdout=json.dumps(reply).encode("utf-8")
                )
                _, asker = self.make(process)
                result = asker.ask(make_payload())
                self.assertIs(result.used_screen, expected)

    def test_companion_payload_forwards_screen(self):
        screen = AskImage("image/jpeg", b"\xff\xd8jpeg")
        conversation = AskConversation.companion(7)
        process = FakeProcess(
            stdout=json.dumps(
                {"mode": "answer", "text": "It is an error", "used_screen": True}
            ).encode("utf-8")
        )
        fake, asker = self.make(process)
        result = asker.ask(conversation.request("what's this error", screen))
        self.assertEqual(result, AskResult("answer", "It is an error", (), True))
        sent = json.loads(process.stdin.data.decode("utf-8"))
        self.assertEqual(sent["text"], "")
        self.assertEqual(sent["editable"], False)
        self.assertEqual(
            sent["screen"], {"mime": "image/jpeg", "data": "/9hqcGVn"}
        )
        self.assertNotIn("image", sent)
        self.assertEqual(len(fake.calls), 1)
        self.assertGreaterEqual(process.waits[0], ASK_ONLINE_TIMEOUT)

    def test_companion_payload_without_screen_is_valid(self):
        conversation = AskConversation.companion(7)
        process = FakeProcess(
            stdout=json.dumps(
                {"mode": "answer", "text": "ok", "used_screen": False}
            ).encode("utf-8")
        )
        fake, asker = self.make(process)
        result = asker.ask(conversation.request("hello there"))
        self.assertEqual(result, AskResult("answer", "ok", (), False))
        sent = json.loads(process.stdin.data.decode("utf-8"))
        self.assertEqual(sent["text"], "")
        self.assertNotIn("screen", sent)
        self.assertEqual(len(fake.calls), 1)

    def test_task_request_is_forwarded_and_parsed(self):
        def task_payload(**extra):
            payload = {
                "text": "",
                "instruction": "open notepad",
                "editable": False,
                "history": [],
                "web": False,
                "task": True,
            }
            payload.update(extra)
            return payload

        process = FakeProcess(
            stdout=json.dumps(
                {"mode": "task", "text": "open notepad", "background": True}
            ).encode("utf-8")
        )
        fake, asker = self.make(process)
        result = asker.ask(task_payload())
        self.assertEqual(
            result, AskResult("task", "open notepad", background=True)
        )
        sent = json.loads(process.stdin.data.decode("utf-8"))
        self.assertIs(sent["task"], True)
        self.assertEqual(len(fake.calls), 1)

        process = FakeProcess(
            stdout=json.dumps({"mode": "task", "text": "open notepad"}).encode("utf-8")
        )
        _, asker = self.make(process)
        result = asker.ask(task_payload())
        self.assertIs(result.background, False)

        for background in ("yes", 1, None):
            with self.subTest(background=background):
                process = FakeProcess(
                    stdout=json.dumps(
                        {
                            "mode": "task",
                            "text": "open notepad",
                            "background": background,
                        }
                    ).encode("utf-8")
                )
                _, asker = self.make(process)
                with self.assertRaises(EditError):
                    asker.ask(task_payload())

        for reply in (
            {"mode": "task", "text": ""},
            {"mode": "task", "text": "   "},
            {
                "mode": "task",
                "text": "open notepad",
                "sources": [{"title": "One", "url": "https://one.example"}],
            },
        ):
            with self.subTest(reply=reply):
                process = FakeProcess(stdout=json.dumps(reply).encode("utf-8"))
                _, asker = self.make(process)
                with self.assertRaises(EditError):
                    asker.ask(task_payload())

    def test_task_reply_rejected_when_not_requested_or_invalid_input(self):
        reply = b'{"mode": "task", "text": "open notepad"}'
        process = FakeProcess(stdout=reply)
        fake, asker = self.make(process)
        payload = {
            "text": "",
            "instruction": "open notepad",
            "editable": False,
            "history": [],
            "web": False,
        }
        with self.assertRaises(EditError):
            asker.ask(payload)
        self.assertEqual(len(fake.calls), 1)

        invalid = []
        for extra in (
            {"text": "hello"},
            {"editable": True},
            {"image": {"mime": "image/jpeg", "data": "/9j/"}},
            {"task": "yes"},
            {"task": None},
        ):
            item = {
                "text": "",
                "instruction": "open notepad",
                "editable": False,
                "history": [],
                "web": False,
                "task": True,
            }
            item.update(extra)
            invalid.append(item)
        for item in invalid:
            with self.subTest(payload=item):
                process = FakeProcess(stdout=reply)
                fake, asker = self.make(process)
                with self.assertRaises(EditError):
                    asker.ask(item)
                self.assertEqual(fake.calls, [])

    def test_screen_rejected_with_selection_or_editable(self):
        screen = AskImage("image/jpeg", b"\xff\xd8jpeg")
        for payload in (
            {
                "text": "hello",
                "instruction": "q",
                "editable": False,
                "history": [],
                "web": True,
                "screen": {"mime": "image/jpeg", "data": "/9hqcGVn"},
            },
            {
                "text": "",
                "instruction": "q",
                "editable": True,
                "history": [],
                "web": True,
                "screen": {"mime": "image/jpeg", "data": "/9hqcGVn"},
            },
        ):
            with self.subTest(payload=payload):
                process = FakeProcess(stdout=b'{"mode": "answer", "text": "x"}')
                fake, asker = self.make(process)
                with self.assertRaises(EditError):
                    asker.ask(payload)
                self.assertEqual(fake.calls, [])
        self.assertIsInstance(screen, AskImage)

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

    def ask(self, payload, on_progress=None):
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
            self.assertTrue(first["instruction"].startswith("make it formal\n"))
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

            def ask(self, payload, on_progress=None):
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


class TaskControllerFake:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.tasks = []
        self.events = []
        self.states = []
        self.conversations = []
        self.pipeline = None
        self.active = False
        self.stops = 0

    def attach_pipeline(self, pipeline):
        self.pipeline = pipeline

    def web_enabled(self):
        return False

    def task_enabled(self):
        return self.enabled

    def task_active(self):
        return self.active

    def task_takes_notes(self):
        return self.active

    def stop_task(self):
        self.stops += 1
        self.active = False

    def on_task(self, text, background):
        self.tasks.append((text, background))

    def on_task_note(self, text):
        self.tasks.append(("note", text))

    def on_companion_event(self, name, data):
        self.events.append((name, dict(data)))

    def on_ask_state(self, state, question):
        self.states.append((state, question))

    def __call__(self, conversation, result):
        self.conversations.append((conversation, result))


class PipelineTaskTests(unittest.TestCase):
    def make(
        self,
        asker,
        *,
        companion=True,
        selection=None,
        task_enabled=None,
        on_conversation=None,
    ):
        self.transcriber = FakeTranscriber()
        self.selection = selection if selection is not None else FakeSelection()
        self.events = []
        self.statuses = []
        self.conversations = []
        self.recovery = []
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
            on_conversation=on_conversation,
            companion=companion,
            task_enabled=task_enabled,
        )

    def run_edit(self, pipeline, snapshot, window=0):
        self.assertTrue(
            pipeline.submit_edit([b"\x01"], 1, snapshot, lambda token: True, window=window)
        )
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_companion_task_result_runs_task_and_ends_conversation(self):
        controller = TaskControllerFake(True)
        asker = FakeAsker([AskResult("task", "open notepad", background=True)])
        pipeline = self.make(
            asker,
            companion=True,
            task_enabled=controller.task_enabled,
            on_conversation=controller,
        )
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertIs(asker.payloads[0]["task"], True)
        self.assertIs(asker.payloads[0]["web"], False)
        self.assertEqual(controller.tasks, [("open notepad", True)])
        self.assertEqual(controller.events[-1], ("ended", {"reason": "task"}))
        self.assertNotIn("answered", [name for name, _ in controller.events])
        self.assertIn(("task", None), controller.states)
        self.assertNotIn(("done", None), controller.states)
        self.assertEqual(controller.conversations, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertIsNone(pipeline.conversation)
        self.assertIn(("task", 0), self.events)

    def test_a_note_for_the_running_task_skips_ask_and_the_selection(self):
        controller = TaskControllerFake(True)
        asker = FakeAsker([])
        pipeline = self.make(asker, companion=False, on_conversation=controller)
        try:
            self.assertTrue(
                pipeline.submit_edit(
                    [b"\x01"], 1, SimpleNamespace(text=""), lambda token: True, task_note=True
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(asker.payloads, [])
        self.assertEqual(controller.tasks, [("note", self.transcriber.text)])
        self.assertEqual(controller.events[-1], ("ended", {"reason": "task"}))
        self.assertNotIn(("select_text", 0), self.events)

    def test_a_note_that_cannot_be_heard_clears_the_orb(self):
        controller = TaskControllerFake(True)
        pipeline = self.make(FakeAsker([]), companion=True, on_conversation=controller)
        self.transcriber.text = ""
        try:
            pipeline.submit_edit(
                [b"\x01"], 1, SimpleNamespace(text=""), lambda token: True, task_note=True
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(controller.tasks, [])
        self.assertEqual(controller.events[-1], ("ended", {"reason": "failed"}))

    def test_task_enabled_falls_back_to_conversation_callback(self):
        controller = TaskControllerFake(True)
        asker = FakeAsker([AskResult("task", "open notepad")])
        pipeline = self.make(
            asker, companion=True, on_conversation=controller
        )
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertIs(asker.payloads[0]["task"], True)
        self.assertEqual(controller.tasks, [("open notepad", False)])

    def test_task_disabled_omits_flag_and_rejects_task_reply(self):
        cases = [
            (None, None),
            (lambda: False, None),
            (None, TaskControllerFake(False)),
        ]
        for task_enabled, controller in cases:
            with self.subTest(task_enabled=task_enabled, controller=controller):
                self.events = []
                self.statuses = []
                asker = FakeAsker([AskResult("task", "open notepad")])
                pipeline = self.make(
                    asker,
                    companion=True,
                    task_enabled=task_enabled,
                    on_conversation=controller,
                )
                try:
                    self.run_edit(pipeline, SimpleNamespace(text=""))
                finally:
                    pipeline.close()
                payload = asker.payloads[0]
                self.assertNotIn("task", payload)
                self.assertIn(("edit_failed", 0), self.events)
                self.assertIsNone(pipeline.conversation)
                self.assertEqual(self.selection.replaces, [])
                if controller is not None:
                    self.assertEqual(
                        controller.events[-1], ("ended", {"reason": "failed"})
                    )
                    self.assertEqual(controller.tasks, [])
                    self.assertEqual(controller.conversations, [])

    def test_task_enabled_exception_means_disabled(self):
        def boom():
            raise RuntimeError("no")

        asker = FakeAsker([AskResult("answer", "ok")])
        pipeline = self.make(asker, companion=True, task_enabled=boom)
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertNotIn("task", asker.payloads[0])
        self.assertIn(("answered", 2), self.events)

    def test_task_disabled_by_conversation_overrides_enabled_marker(self):
        cases = [
            (lambda: True, TaskControllerFake(False)),
            (lambda: False, TaskControllerFake(True)),
        ]
        for task_enabled, controller in cases:
            with self.subTest(
                marker=task_enabled(), controller_enabled=controller.enabled
            ):
                asker = FakeAsker([AskResult("answer", "ok")])
                pipeline = self.make(
                    asker,
                    companion=True,
                    task_enabled=task_enabled,
                    on_conversation=controller,
                )
                try:
                    self.run_edit(pipeline, SimpleNamespace(text=""))
                finally:
                    pipeline.close()
                self.assertNotIn("task", asker.payloads[0])
                self.assertIn(("answered", 2), self.events)
                self.assertEqual(controller.tasks, [])
                self.assertEqual(len(controller.conversations), 1)
                self.assertEqual(controller.conversations[0][1].mode, "answer")
                self.assertEqual(controller.conversations[0][1].text, "ok")

    def test_selection_ask_never_sends_task_and_rejects_task_reply(self):
        controller = TaskControllerFake(True)
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeAsker([AskResult("task", "open notepad")])
        pipeline = self.make(
            asker,
            companion=True,
            selection=selection,
            task_enabled=controller.task_enabled,
            on_conversation=controller,
        )
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertNotIn("task", asker.payloads[0])
        self.assertEqual(controller.tasks, [])
        self.assertIn(("ended", {"reason": "failed"}), controller.events)
        self.assertIsNone(pipeline.conversation)
        self.assertEqual(selection.replaces, [])
        self.assertEqual(controller.conversations, [])

    def test_task_reply_with_invalid_background_or_sources_fails_closed(self):
        source = AskSource("One", "https://one.example")
        cases = [
            SimpleNamespace(mode="task", text="open notepad", background="yes"),
            SimpleNamespace(mode="task", text="open notepad", sources=(source,)),
        ]
        for result in cases:
            with self.subTest(result=result):
                controller = TaskControllerFake(True)
                asker = FakeAsker([result])
                pipeline = self.make(
                    asker,
                    companion=True,
                    task_enabled=controller.task_enabled,
                    on_conversation=controller,
                )
                try:
                    self.run_edit(pipeline, SimpleNamespace(text=""))
                finally:
                    pipeline.close()
                self.assertEqual(controller.tasks, [])
                self.assertIn(("ended", {"reason": "failed"}), controller.events)
                self.assertIn(("edit_failed", 0), self.events)
                self.assertIsNone(pipeline.conversation)

    def test_task_callback_error_is_swallowed(self):
        controller = TaskControllerFake(True)

        def broken(text, background):
            raise RuntimeError("no")

        controller.on_task = broken
        asker = FakeAsker([AskResult("task", "open notepad")])
        pipeline = self.make(
            asker,
            companion=True,
            task_enabled=controller.task_enabled,
            on_conversation=controller,
        )
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertIn(("ended", {"reason": "task"}), controller.events)
        self.assertIn(("task", 0), self.events)
        self.assertNotIn(("edit_failed", 0), self.events)
        self.assertIsNone(pipeline.conversation)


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


class FakeClipboard:
    def __init__(self):
        self.values = []

    def set_text(self, text):
        self.values.append(text)


class FakeClipboardBroken:
    def set_text(self, text):
        raise RuntimeError("clipboard unavailable")


def _conversation_with(answer, question="What is 15 percent of 800,000?"):
    conversation = AskConversation.companion(0, web=False)
    return conversation.after(question, AskResult("answer", answer))


class ResolveDirectCopyTests(unittest.TestCase):
    def test_no_turns_returns_none(self):
        conversation = AskConversation.companion(0, web=False)
        self.assertIsNone(resolve_direct_copy("copy that", conversation))

    def test_pure_copy_returns_plain_answer(self):
        conversation = _conversation_with("Fifteen percent of 800,000 is 120,000.")
        self.assertEqual(
            resolve_direct_copy("copy that", conversation),
            "Fifteen percent of 800,000 is 120,000.",
        )

    def test_number_request_extracts_primary_number(self):
        conversation = _conversation_with(
            "120,000. Fifteen percent of 800,000 is 0.15 x 800,000 = 120,000."
        )
        self.assertEqual(
            resolve_direct_copy(
                "Copy only the numerical answer to my clipboard. Don't open or edit any applications.",
                conversation,
            ),
            "120,000",
        )

    def test_number_request_on_sentence_answer(self):
        conversation = _conversation_with(
            "Fifteen percent of 800,000 is 120,000."
        )
        self.assertEqual(
            resolve_direct_copy("copy just the number", conversation),
            "120,000",
        )

    def test_number_request_does_not_keep_trailing_comma(self):
        conversation = _conversation_with("It is 120,000, which is correct.")
        self.assertEqual(
            resolve_direct_copy("copy just the number", conversation),
            "120,000",
        )

    def test_negated_copy_with_transform_does_not_copy(self):
        conversation = _conversation_with("Fifteen percent of 800,000 is 120,000.")
        self.assertIsNone(
            resolve_direct_copy("translate it, don't copy it", conversation)
        )

    def test_negated_transform_with_copy_still_copies(self):
        conversation = _conversation_with("Fifteen percent of 800,000 is 120,000.")
        self.assertEqual(
            resolve_direct_copy("copy it, don't translate it", conversation),
            "Fifteen percent of 800,000 is 120,000.",
        )

    def test_transform_request_returns_none(self):
        conversation = _conversation_with("Fifteen percent of 800,000 is 120,000.")
        self.assertIsNone(
            resolve_direct_copy(
                "Translate the previous answer into Indonesian words and copy.",
                conversation,
            )
        )
        self.assertIsNone(resolve_direct_copy("summarize it", conversation))

    def test_non_copy_request_returns_none(self):
        conversation = _conversation_with("Fifteen percent of 800,000 is 120,000.")
        self.assertIsNone(resolve_direct_copy("what about 20 percent?", conversation))


class DirectCopyPipelineTests(unittest.TestCase):
    def make(self, asker, clipboard):
        self.transcriber = FakeTranscriber()
        self.events = []
        self.statuses = []
        self.tasks = []
        tasks = self.tasks

        class _Hook:
            def __call__(self, _convo, _result=None):
                pass

            def on_task(self, goal, background):
                tasks.append((goal, background))

            def on_ask_state(self, _state, _question=None):
                pass

            def on_companion_event(self, _name, _data=None):
                pass

        return DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            editor=None,
            asker=asker,
            on_conversation=_Hook(),
            task_enabled=lambda: True,
            companion=True,
            screen_enabled=lambda: False,
            clipboard=clipboard,
        )

    def run_edit(self, pipeline, snapshot, typed_text):
        self.assertTrue(
            pipeline.submit_edit(
                [b"\x01"], 1, snapshot, lambda token: True, typed_text=typed_text
            )
        )
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_direct_copy_writes_clipboard_without_asker_or_task(self):
        clipboard = FakeClipboard()
        asker = FakeAsker([AskResult("answer", "Fifteen percent of 800,000 is 120,000.")])
        pipeline = self.make(asker, clipboard)
        empty = SimpleNamespace(text="", editable=False)
        try:
            self.run_edit(pipeline, empty, "What is 15 percent of 800,000?")
            self.run_edit(pipeline, empty, "Copy only the numerical answer to my clipboard.")
            self.assertEqual(self.tasks, [])
            self.assertEqual(clipboard.values, ["120,000"])
            self.assertEqual(len(asker.payloads), 1)
            self.assertIsNotNone(pipeline.conversation)
            self.assertEqual(len(pipeline.conversation.turns), 2)
        finally:
            pipeline.close()

    def test_direct_copy_failure_does_not_start_task(self):
        clipboard = FakeClipboardBroken()
        asker = FakeAsker([AskResult("answer", "Fifteen percent of 800,000 is 120,000.")])
        pipeline = self.make(asker, clipboard)
        empty = SimpleNamespace(text="", editable=False)
        try:
            self.run_edit(pipeline, empty, "What is 15 percent of 800,000?")
            self.run_edit(pipeline, empty, "copy that")
            self.assertEqual(self.tasks, [])
            self.assertIn(("edit_failed", 0), self.events)
        finally:
            pipeline.close()

    def test_transform_and_copy_copies_answer_after_ask(self):
        clipboard = FakeClipboard()
        asker = FakeAsker(
            [
                AskResult("answer", "Fifteen percent of 800,000 is 120,000."),
                AskResult("answer", "seratus dua puluh ribu"),
            ]
        )
        pipeline = self.make(asker, clipboard)
        empty = SimpleNamespace(text="", editable=False)
        try:
            self.run_edit(pipeline, empty, "What is 15 percent of 800,000?")
            self.run_edit(
                pipeline, empty, "Translate the previous answer into Indonesian words and copy."
            )
            self.assertEqual(self.tasks, [])
            self.assertEqual(clipboard.values, ["seratus dua puluh ribu"])
        finally:
            pipeline.close()

    def test_transform_with_negated_copy_does_not_copy_to_clipboard(self):
        clipboard = FakeClipboard()
        asker = FakeAsker(
            [
                AskResult("answer", "Fifteen percent of 800,000 is 120,000."),
                AskResult("answer", "seratus dua puluh ribu"),
            ]
        )
        pipeline = self.make(asker, clipboard)
        empty = SimpleNamespace(text="", editable=False)
        try:
            self.run_edit(pipeline, empty, "What is 15 percent of 800,000?")
            self.run_edit(pipeline, empty, "Translate it, don't copy it.")
            self.assertEqual(self.tasks, [])
            self.assertEqual(clipboard.values, [])
        finally:
            pipeline.close()

    def test_task_handoff_appends_previous_answer_context(self):
        clipboard = FakeClipboard()
        asker = FakeAsker(
            [
                AskResult("answer", "420,000 rupees divided by 3 is 140,000 rupees each."),
                AskResult("task", "Put that breakdown in a new Notepad tab.", background=False),
            ]
        )
        pipeline = self.make(asker, clipboard)
        empty = SimpleNamespace(text="", editable=False)
        try:
            self.run_edit(pipeline, empty, "Split 420,000 among 3 players.")
            self.run_edit(pipeline, empty, "Put that in Notepad.")
            self.assertEqual(len(self.tasks), 1)
            goal, _background = self.tasks[0]
            self.assertIn("140,000", goal)
        finally:
            pipeline.close()


if __name__ == "__main__":
    unittest.main()