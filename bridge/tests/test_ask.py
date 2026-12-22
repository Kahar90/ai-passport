import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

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
    MAX_TEXT_CHARS,
)
from bridge.direct import (
    EDIT_MIN_TIMEOUT,
    MAX_EDIT_STDOUT_BYTES,
    MAX_TEXT_CHARS as DIRECT_MAX_TEXT_CHARS,
    DirectPipeline,
    DirectSink,
    resolve_direct_copy,
)
from bridge.protocol import (
    STATUS_ANSWERED,
    DictationStatus,
    STATUS_UPDATED,
)
from bridge.status import status_from_direct_event
from bridge.tests.hermes_fakes import FakeHermesAsker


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


class HermesController:
    """The on_conversation object the pipeline calls back into.

    Serves the shared fake Hermes asker and records the events the pipeline
    emits so tests can assert on them.
    """

    def __init__(self, asker=None, *, target="hermes-target", task_enabled=None):
        self._asker = asker
        self._target = target
        self._task_enabled = task_enabled
        self.events = []
        self.states = []
        self.conversations = []
        self.tasks = []
        self.pipeline = None

    def attach_pipeline(self, pipeline):
        self.pipeline = pipeline

    def detach_pipeline(self, pipeline):
        if self.pipeline is pipeline:
            self.pipeline = None

    def hermes_asker(self):
        return self._asker

    def resolve_desktop_target(self, snapshot=None):
        return self._target

    def web_enabled(self):
        return False

    def task_enabled(self):
        if self._task_enabled is None:
            return False
        return self._task_enabled()

    def on_companion_event(self, name, data):
        self.events.append((name, dict(data)))

    def on_ask_state(self, state, question=None):
        self.states.append((state, question))

    def on_task(self, text, background):
        self.tasks.append((text, background))

    def on_task_note(self, text):
        self.tasks.append(("note", text))

    def __call__(self, conversation, result=None):
        self.conversations.append((conversation, result))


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

    def test_image_conversation_follow_up_and_sources(self):
        image = AskImage("image/jpeg", b"\xff\xd8\xff")
        conversation = AskConversation.from_image(image, web=False)
        self.assertIsNone(conversation.snapshot)
        self.assertEqual(conversation.original_text, "")
        self.assertEqual(conversation.text, "")
        self.assertFalse(conversation.editable)
        self.assertEqual(conversation.turns, ())
        self.assertIs(conversation.image, image)
        self.assertFalse(conversation.web)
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


class PipelineAskTests(unittest.TestCase):
    def make(self, asker, selection=None, transcriber=None):
        self.transcriber = transcriber or FakeTranscriber()
        self.selection = selection if selection is not None else FakeSelection()
        self.events = []
        self.statuses = []
        self.recovery = []
        self.controller = HermesController(asker)
        return DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            selection=self.selection,
            on_edit_recovery=lambda original, result: self.recovery.append(
                (original, result)
            ),
            on_conversation=self.controller,
        )

    def run_edit(self, pipeline, snapshot, validator=None):
        if validator is None:
            validator = lambda token: True
        self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_answer_mode_emits_answered_and_never_replaces(self):
        selection = FakeSelection(text="six times seven", editable=True)
        asker = FakeHermesAsker(result=AskResult("answer", "42"))
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        call = asker.calls[0]
        self.assertEqual(call["target"], "hermes-target")
        self.assertIn("Selected text:\nsix times seven", call["prompt"])
        self.assertIn("replace", call["allowed"])
        self.assertEqual(selection.replaces, [])
        self.assertEqual(
            self.statuses, [DictationStatus.EDITING, DictationStatus.ANSWERED(2)]
        )
        self.assertEqual(
            self.statuses[-1].sequence, (STATUS_ANSWERED << 24) | 2
        )
        self.assertIn(("answered", 2), self.events)
        self.assertEqual(pipeline.conversation.turns, (AskTurn("make it formal", "42"),))
        self.assertEqual(len(self.controller.conversations), 1)
        self.assertIs(self.controller.conversations[0][0], pipeline.conversation)
        self.assertEqual(self.controller.conversations[0][1], AskResult("answer", "42"))
        self.assertEqual(self.recovery, [("six times seven", None)])
        self.assertIsNone(pipeline.last_edit_result)

    def test_replace_mode_replaces_selection_and_updates_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("replace", "Bonjour."))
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
        asker = FakeHermesAsker(
            results=[AskResult("answer", "bonjour"), AskResult("answer", "salut")]
        )
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 2)
        self.assertIn("Selected text:\nhello", asker.calls[1]["prompt"])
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
        asker = FakeHermesAsker(
            results=[AskResult("answer", "bonjour"), AskResult("replace", "Hi")]
        )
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
        asker = FakeHermesAsker(
            results=[AskResult("answer", "one"), AskResult("answer", "two")]
        )
        pipeline = self.make(asker, selection=selection)
        second = SimpleNamespace(text="goodbye", editable=False)
        try:
            self.run_edit(pipeline, selection.snapshot)
            self.run_edit(pipeline, second)
        finally:
            pipeline.close()
        self.assertIn("Selected text:\ngoodbye", asker.calls[1]["prompt"])
        self.assertNotIn("replace", asker.calls[1]["allowed"])
        self.assertIs(pipeline.conversation.snapshot, second)
        self.assertEqual(pipeline.conversation.original_text, "goodbye")

    def test_typed_follow_up_skips_transcription_and_requires_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(
            results=[AskResult("answer", "bonjour"), AskResult("answer", "be brief")]
        )
        pipeline = self.make(asker, selection=selection)
        try:
            self.assertFalse(pipeline.submit_typed("be brief"))
            self.assertEqual(asker.calls, [])
            self.assertEqual(self.statuses, [])

            self.run_edit(pipeline, selection.snapshot)
            self.assertTrue(pipeline.submit_typed("be brief"))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(self.transcriber.paths), 1)
        self.assertIn("be brief", asker.calls[1]["prompt"])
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
        asker = FakeHermesAsker(
            results=[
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
            first = asker.calls[0]
            self.assertTrue(first["prompt"].startswith("make it formal"))
            self.assertEqual(len(first["images"]), 1)
            self.assertEqual(first["images"][0].data, b"\xff\xd8\xff")
            self.assertNotIn("replace", first["allowed"])
            self.assertEqual(pipeline.conversation.turns[0].sources, (source,))
            self.assertIs(pipeline.conversation.image, image)
            self.assertEqual(pipeline.conversation.text, "")

            sink.begin_edit(2, SimpleNamespace(text=""))
            sink.write(b"\x01")
            sink.flush()
            self.assertTrue(pipeline.wait_idle(5.0))
            second = asker.calls[1]
            self.assertEqual(len(second["images"]), 1)
            self.assertEqual(second["images"][0].data, b"\xff\xd8\xff")
            self.assertEqual(len(pipeline.conversation.turns), 2)
            self.assertEqual(selection.replaces, [])
        finally:
            pipeline.close()

    def test_read_only_replace_is_rejected_and_conversation_unchanged(self):
        selection = FakeSelection(text="read only", editable=False)
        asker = FakeHermesAsker(result=AskResult("replace", "changed"))
        pipeline = self.make(asker, selection=selection)
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertNotIn("replace", asker.calls[0]["allowed"])
        self.assertEqual(selection.replaces, [])
        self.assertEqual(
            self.statuses, [DictationStatus.EDITING, DictationStatus.EDIT_FAILED(0)]
        )
        self.assertIsNone(pipeline.conversation)
        self.assertIsNone(pipeline.last_edit_result)

    def test_asker_error_and_invalid_result_fail_closed(self):
        cases = (
            FakeHermesAsker(error=RuntimeError("no")),
            FakeHermesAsker(result=SimpleNamespace(mode="answer", text="   ")),
            FakeHermesAsker(result=SimpleNamespace(mode="other", text="x")),
            FakeHermesAsker(result=SimpleNamespace(mode="answer", text="bad\x00text")),
        )
        for asker in cases:
            with self.subTest(asker=asker):
                selection = FakeSelection(text="hello", editable=True)
                self.events = []
                self.statuses = []
                self.recovery = []
                self.controller = HermesController(asker)
                self.transcriber = FakeTranscriber()
                self.selection = selection
                pipeline = DirectPipeline(
                    FakeDecoder(),
                    self.transcriber,
                    FakePaster(),
                    FakeFocus(),
                    on_status=lambda name, number: self.events.append((name, number)),
                    on_dictation_status=self.statuses.append,
                    selection=selection,
                    on_conversation=self.controller,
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
    def make(self, asker, selection=None):
        self.selection = selection if selection is not None else FakeSelection()
        self.events = []
        self.statuses = []
        self.recovery = []
        self.states = []
        self.controller = HermesController(asker)
        return DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            selection=self.selection,
            on_edit_recovery=lambda original, result: self.recovery.append(
                (original, result)
            ),
            on_conversation=self.controller,
            on_ask_state=lambda state, question=None: self.states.append(
                (state, question)
            ),
        )

    def test_start_conversation_builds_empty_conversation_and_validates(self):
        pipeline = self.make(FakeHermesAsker())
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
            self.assertTrue(
                no_asker.start_conversation(SimpleNamespace(text="hello"))
            )
            self.assertIsNotNone(no_asker.conversation)
        finally:
            no_asker.close()

    def test_start_image_conversation_builds_image_conversation_and_validates(self):
        image = AskImage("image/png", b"\x89PNG")
        pipeline = self.make(FakeHermesAsker())
        try:
            self.assertTrue(pipeline.start_image_conversation(image))
            conversation = pipeline.conversation
            self.assertIsNone(conversation.snapshot)
            self.assertEqual(conversation.original_text, "")
            self.assertEqual(conversation.text, "")
            self.assertFalse(conversation.editable)
            self.assertIs(conversation.image, image)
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
            self.assertTrue(no_asker.start_image_conversation(image))
            self.assertIsNotNone(no_asker.conversation)
        finally:
            no_asker.close()

    def test_apply_answer_replaces_selection_for_editable_conversation(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("answer", "short"))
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
            before = len(self.controller.conversations)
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
            self.assertEqual(len(self.controller.conversations), before + 1)
            self.assertEqual(self.controller.conversations[-1][0], updated)
            self.assertEqual(
                self.controller.conversations[-1][1], AskResult("replace", "short")
            )
            self.assertFalse(pipeline.apply_answer())
            self.assertEqual(selection.replaces, [(selection.snapshot, "short")])
            self.assertIs(pipeline.conversation, updated)
        finally:
            pipeline.close()

    def test_apply_answer_writes_plain_text_without_markdown(self):
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("answer", "Use **per-call** timeouts"))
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
        asker = FakeHermesAsker(result=AskResult("answer", "summary"))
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
        asker = FakeHermesAsker(result=AskResult("answer", "changed"))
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
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("say ok"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(self.states, [("thinking", "say ok"), ("done", None)])
        finally:
            pipeline.close()

        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(error=RuntimeError("no"))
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

    def test_an_answer_stopped_in_hermes_frees_the_panel(self):
        from bridge.ask_panel import STOPPED_TEXT
        from bridge.hermes_gateway import GatewayCancelled

        selection = FakeSelection(text="hello", editable=True)
        pipeline = self.make(FakeHermesAsker(error=GatewayCancelled("stopped")), selection)
        try:
            self.assertTrue(pipeline.start_conversation(selection.snapshot))
            self.assertTrue(pipeline.submit_typed("say ok"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(self.states, [("thinking", "say ok"), ("failed", STOPPED_TEXT)])
        finally:
            pipeline.close()

    def test_end_conversation_cancels_in_flight_ask_and_drops_callbacks(self):
        selection = FakeSelection(text="hello", editable=True)
        entered = threading.Event()
        release = threading.Event()

        class BlockingAsker:
            def __init__(self):
                self.cancelled = 0

            def ask(self, target, prompt, **kwargs):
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
            self.assertEqual(self.controller.conversations, [])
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
        pipeline = self.make(FakeHermesAsker(), selection)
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
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        controller = HermesController(asker)
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: None,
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


class PipelineTaskTests(unittest.TestCase):
    def make(
        self,
        asker,
        *,
        companion=True,
        selection=None,
        task_enabled=None,
        controller=None,
    ):
        self.transcriber = FakeTranscriber()
        self.selection = selection if selection is not None else FakeSelection()
        self.events = []
        self.statuses = []
        self.recovery = []
        if controller is None:
            controller = HermesController(asker, task_enabled=task_enabled)
        else:
            controller._asker = asker
        self.controller = controller
        return DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            selection=self.selection,
            on_edit_recovery=lambda original, result: self.recovery.append(
                (original, result)
            ),
            on_conversation=controller,
            companion=companion,
            task_enabled=task_enabled,
        )

    def run_edit(self, pipeline, snapshot, window=0):
        self.assertTrue(
            pipeline.submit_edit([b"\x01"], 1, snapshot, lambda token: True, window=window)
        )
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_companion_task_result_runs_task_and_ends_conversation(self):
        controller = HermesController(task_enabled=lambda: True)
        asker = FakeHermesAsker(
            result=AskResult("task", "open notepad", background=True)
        )
        pipeline = self.make(
            asker,
            companion=True,
            task_enabled=controller.task_enabled,
            controller=controller,
        )
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertIn("task", asker.calls[0]["allowed"])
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
        controller = HermesController(task_enabled=lambda: True)
        asker = FakeHermesAsker(results=[])
        pipeline = self.make(asker, companion=False, controller=controller)
        try:
            self.assertTrue(
                pipeline.submit_edit(
                    [b"\x01"], 1, SimpleNamespace(text=""), lambda token: True, task_note=True
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(asker.calls, [])
        self.assertEqual(controller.tasks, [("note", self.transcriber.text)])
        self.assertEqual(controller.events[-1], ("ended", {"reason": "task"}))
        self.assertNotIn(("select_text", 0), self.events)

    def test_a_note_that_cannot_be_heard_clears_the_orb(self):
        controller = HermesController(task_enabled=lambda: True)
        pipeline = self.make(FakeHermesAsker(results=[]), companion=True, controller=controller)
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
        controller = HermesController(task_enabled=lambda: True)
        asker = FakeHermesAsker(result=AskResult("task", "open notepad"))
        pipeline = self.make(asker, companion=True, controller=controller)
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertIn("task", asker.calls[0]["allowed"])
        self.assertEqual(controller.tasks, [("open notepad", False)])

    def test_task_disabled_omits_flag_and_rejects_task_reply(self):
        cases = [
            (None, None),
            (lambda: False, None),
            (None, HermesController(task_enabled=lambda: False)),
        ]
        for task_enabled, controller in cases:
            with self.subTest(task_enabled=task_enabled, controller=controller):
                self.events = []
                self.statuses = []
                asker = FakeHermesAsker(result=AskResult("task", "open notepad"))
                pipeline = self.make(
                    asker,
                    companion=True,
                    task_enabled=task_enabled,
                    controller=controller,
                )
                try:
                    self.run_edit(pipeline, SimpleNamespace(text=""))
                finally:
                    pipeline.close()
                self.assertNotIn("task", asker.calls[0]["allowed"])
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

        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, companion=True, task_enabled=boom)
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""))
        finally:
            pipeline.close()
        self.assertNotIn("task", asker.calls[0]["allowed"])
        self.assertIn(("answered", 2), self.events)

    def test_task_disabled_by_conversation_overrides_enabled_marker(self):
        cases = [
            (lambda: True, HermesController(task_enabled=lambda: False)),
            (lambda: False, HermesController(task_enabled=lambda: True)),
        ]
        for task_enabled, controller in cases:
            with self.subTest(
                marker=task_enabled(), controller_enabled=controller.task_enabled()
            ):
                asker = FakeHermesAsker(result=AskResult("answer", "ok"))
                pipeline = self.make(
                    asker,
                    companion=True,
                    task_enabled=task_enabled,
                    controller=controller,
                )
                try:
                    self.run_edit(pipeline, SimpleNamespace(text=""))
                finally:
                    pipeline.close()
                self.assertNotIn("task", asker.calls[0]["allowed"])
                self.assertIn(("answered", 2), self.events)
                self.assertEqual(controller.tasks, [])
                self.assertEqual(len(controller.conversations), 1)
                self.assertEqual(controller.conversations[0][1].mode, "answer")
                self.assertEqual(controller.conversations[0][1].text, "ok")

    def test_selection_ask_never_sends_task_and_rejects_task_reply(self):
        controller = HermesController(task_enabled=lambda: True)
        selection = FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("task", "open notepad"))
        pipeline = self.make(
            asker,
            companion=True,
            selection=selection,
            task_enabled=controller.task_enabled,
            controller=controller,
        )
        try:
            self.run_edit(pipeline, selection.snapshot)
        finally:
            pipeline.close()
        self.assertNotIn("task", asker.calls[0]["allowed"])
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
                controller = HermesController(task_enabled=lambda: True)
                asker = FakeHermesAsker(result=result)
                pipeline = self.make(
                    asker,
                    companion=True,
                    task_enabled=controller.task_enabled,
                    controller=controller,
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
        controller = HermesController(task_enabled=lambda: True)

        def broken(text, background):
            raise RuntimeError("no")

        controller.on_task = broken
        asker = FakeHermesAsker(result=AskResult("task", "open notepad"))
        pipeline = self.make(
            asker,
            companion=True,
            task_enabled=controller.task_enabled,
            controller=controller,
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
        self.controller = HermesController(asker, task_enabled=lambda: True)
        self.controller.on_task = lambda goal, background: tasks.append(
            (goal, background)
        )

        return DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            on_conversation=self.controller,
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
        asker = FakeHermesAsker(
            result=AskResult("answer", "Fifteen percent of 800,000 is 120,000.")
        )
        pipeline = self.make(asker, clipboard)
        empty = SimpleNamespace(text="", editable=False)
        try:
            self.run_edit(pipeline, empty, "What is 15 percent of 800,000?")
            self.run_edit(pipeline, empty, "Copy only the numerical answer to my clipboard.")
            self.assertEqual(self.tasks, [])
            self.assertEqual(clipboard.values, ["120,000"])
            self.assertEqual(len(asker.calls), 1)
            self.assertIsNotNone(pipeline.conversation)
            self.assertEqual(len(pipeline.conversation.turns), 2)
        finally:
            pipeline.close()

    def test_direct_copy_failure_does_not_start_task(self):
        clipboard = FakeClipboardBroken()
        asker = FakeHermesAsker(
            result=AskResult("answer", "Fifteen percent of 800,000 is 120,000.")
        )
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
        asker = FakeHermesAsker(
            results=[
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
        asker = FakeHermesAsker(
            results=[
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
        asker = FakeHermesAsker(
            results=[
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
