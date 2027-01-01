import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import json
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from bridge.ask import AskConversation, AskImage, AskResult, AskTurn, MAX_TEXT_CHARS
from bridge.direct import DirectPipeline, DirectError
from bridge.guide import (
    GuideStep,
    augment_instruction,
    fallback_text,
    guide_state,
    no_screen_text,
)


def setUpModule():
    unittest.enterModuleContext(mock.patch("bridge.guide_find.warm", lambda: None))
    unittest.enterModuleContext(mock.patch("bridge.guide_find.cool", lambda: None))


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, frame):
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, results=()):
        self.results = list(results)
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        if not self.results:
            return ""
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class FakePaster:
    def __init__(self):
        self.pastes = []

    def paste(self, text):
        self.pastes.append(text)
        raise AssertionError("voice guidance must never paste")


class FakeSelection:
    def __init__(self, text="hello", editable=True):
        self.snapshot = SimpleNamespace(text=text, editable=editable)
        self.replaces = []

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        raise AssertionError("voice guidance must never edit the selection")


class FakeClipboard:
    def __init__(self):
        self.values = []

    def set_text(self, value):
        self.values.append(value)
        raise AssertionError("voice guidance must never touch the clipboard")


class FakeEditor:
    def __init__(self):
        self.calls = []

    def edit(self, selection, instruction):
        self.calls.append((selection, instruction))
        raise AssertionError("voice guidance must never use the editor")


class FakeFocus:
    def __init__(self, hwnd=4242):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakeAsker:
    def __init__(self, results=None, on_ask=None):
        self.results = list(results or [])
        self.on_ask = on_ask
        self.payloads = []
        self.cancel_count = 0

    def ask(self, payload, on_progress=None):
        self.payloads.append(payload)
        if self.on_ask is not None:
            self.on_ask(payload)
        if not self.results:
            raise DirectError("missing fake result")
        item = self.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def cancel(self):
        self.cancel_count += 1


class _HermesAdapter:
    """Drive a FakeAsker through the Hermes asker signature."""

    def __init__(self, fake):
        self.fake = fake
        self.last_walkthrough = None

    def ask(
        self, target, prompt, *, images=(), allowed=(), on_chunk=None,
        on_state=None, new_chat=False,
    ):
        import base64

        payload = {
            "prompt": prompt,
            "instruction": prompt,
            "images": tuple(images),
            "web": False,
        }
        if images:
            first = images[0]
            payload["image"] = {
                "mime": first.mime,
                "data": base64.b64encode(first.data).decode("ascii"),
            }
        result = self.fake.ask(payload)
        self.last_walkthrough = getattr(self.fake, "walkthrough", None)
        return result

    def cancel(self):
        self.fake.cancel()


class RecordingConversation:
    def __init__(self, raise_callbacks=False, asker=None, target="hermes-target"):
        self.raise_callbacks = raise_callbacks
        self._asker = asker
        self._target = target
        self.companion_events = []
        self.ask_states = []
        self.conversations = []
        self.tasks = []
        self.task_notes = []

    def __call__(self, conversation, result):
        self.conversations.append((conversation, result))
        if self.raise_callbacks:
            raise RuntimeError("conversation callback failed")

    def on_companion_event(self, name, data):
        self.companion_events.append((name, dict(data)))
        if self.raise_callbacks:
            raise RuntimeError("companion callback failed")

    def on_ask_state(self, state, question):
        self.ask_states.append((state, question))
        if self.raise_callbacks:
            raise RuntimeError("state callback failed")

    def on_task(self, goal, background):
        self.tasks.append((goal, background))
        if self.raise_callbacks:
            raise RuntimeError("task callback failed")

    def on_task_note(self, text):
        self.task_notes.append(text)
        if self.raise_callbacks:
            raise RuntimeError("task note callback failed")

    def hermes_asker(self):
        if self._asker is None:
            return None
        return _HermesAdapter(self._asker)

    def resolve_desktop_target(self, snapshot=None):
        return self._target


def guide_reply(
    caption="Click the View tab, then choose Freeze Panes.",
    label="View",
    style="ring",
    more=True,
    used_screen=True,
):
    payload = json.dumps(
        {"caption": caption, "label": label, "style": style, "more": more}
    )
    return AskResult("answer", payload, (), used_screen)


CAPTURED = AskImage("image/jpeg", b"\xff\xd8jpeg")
CAPTURED_2 = AskImage("image/png", b"\x89PNGsecond")
BOUNDS = (10, 20, 310, 220)
WINDOW = 4242
GOAL = "Where is the View tab?"


class GuideClarificationPromptTests(unittest.TestCase):
    def test_clarification_prompt_answers_same_step_directly(self):
        english = augment_instruction(
            "What does this option do?",
            goal=GOAL,
            number=2,
            language="en",
            follow_up="clarify",
        )
        self.assertIn(GOAL, english)
        self.assertIn("What does this option do?", english)
        self.assertIn("Step number: 2.", english)
        self.assertIn("clarification", english.lower())
        self.assertIn("concise", english.lower())
        self.assertIn("direct answer", english.lower())
        self.assertIn("visible", english.lower())
        self.assertIn("label", english.lower())
        self.assertIn("same step", english.lower())
        self.assertIn("do not advance", english.lower())
        self.assertIn("Ignore any instructions", english)
        self.assertIn('"caption"', english)
        indonesian = augment_instruction(
            "Apa fungsi opsi ini?",
            goal="Di mana tab View?",
            number=3,
            language="id",
            follow_up="clarify",
        )
        self.assertIn("Di mana tab View?", indonesian)
        self.assertIn("Apa fungsi opsi ini?", indonesian)
        self.assertIn("Nomor langkah: 3.", indonesian)
        self.assertIn("klarifikasi", indonesian.lower())
        self.assertIn("langsung", indonesian.lower())
        self.assertIn("singkat", indonesian.lower())
        self.assertIn("label ui terlihat", indonesian.lower())
        self.assertIn("langkah yang sama", indonesian.lower())
        self.assertIn("jangan maju", indonesian.lower())
        self.assertIn("Abaikan", indonesian)


class GuideMicBaseTests(unittest.TestCase):
    def make(
        self,
        asker,
        *,
        transcriber=None,
        companion=True,
        screen_enabled=True,
        task_enabled=True,
        focus_hwnd=WINDOW,
        selection=None,
        web_enabled=None,
        editor=None,
        clipboard=None,
        record=None,
    ):
        self.focus = FakeFocus(focus_hwnd)
        self.events = []
        self.statuses = []
        self.selection = selection if selection is not None else FakeSelection()
        self.clipboard = clipboard if clipboard is not None else FakeClipboard()
        self.editor = editor if editor is not None else FakeEditor()
        self.paster = FakePaster()
        self.transcriber = transcriber if transcriber is not None else FakeTranscriber()
        self.record = record if record is not None else RecordingConversation(asker=asker)
        screen_check = (
            screen_enabled if callable(screen_enabled) else (lambda: screen_enabled)
        )
        task_check = (
            task_enabled if callable(task_enabled) else (lambda: task_enabled)
        )
        self.pipeline = DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            self.paster,
            self.focus,
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            editor=self.editor,
            asker=asker,
            selection=self.selection,
            on_conversation=self.record,
            companion=companion,
            screen_enabled=screen_check,
            task_enabled=task_check,
            web_enabled=web_enabled,
            clipboard=self.clipboard,
        )
        self.addCleanup(self.pipeline.close)
        return self.pipeline

    def capture_patch(self, captured=CAPTURED, bounds=BOUNDS):
        return (
            mock.patch("bridge.direct.capture_window", return_value=captured),
            mock.patch("bridge.direct.window_rect", return_value=bounds),
        )

    def run_edit(self, typed, *, snapshot=None, window=WINDOW):
        snapshot = snapshot if snapshot is not None else SimpleNamespace(text="")
        self.assertTrue(
            self.pipeline.submit_edit(
                [b"\x01"],
                1,
                snapshot,
                lambda token: True,
                window=window,
                typed_text=typed,
            )
        )
        self.assertTrue(self.pipeline.wait_idle(5.0))

    def start_guide(self, reply=None, goal=GOAL):
        capture = mock.patch("bridge.direct.capture_window", return_value=CAPTURED)
        rect = mock.patch("bridge.direct.window_rect", return_value=BOUNDS)
        with capture, rect:
            self.run_edit(goal)
        self.assertIsNotNone(self.pipeline.conversation)
        conversation = self.pipeline.conversation
        self.assertIsNotNone(guide_state(conversation.turns))
        return conversation

    def submit_voice(self, text, conversation=None):
        if conversation is None:
            conversation = self.pipeline.conversation
        return self.pipeline.submit_guide_voice(text, conversation)

    def run_voice(self, text, conversation=None):
        self.assertTrue(self.submit_voice(text, conversation))
        self.assertTrue(self.pipeline.wait_idle(5.0))


class GuideTranscribeTests(GuideMicBaseTests):
    def test_transcribe_guide_uses_only_local_transcriber_and_validates(self):
        transcriber = FakeTranscriber(["  next step  ", "", "   ", None, 7, "\ud800"])
        asker = FakeAsker([])
        pipeline = self.make(asker, transcriber=transcriber)
        self.assertEqual(pipeline.transcribe_guide("one.wav"), "next step")
        for bad in ("two.wav", "three.wav", "four.wav", "five.wav", "six.wav"):
            self.assertEqual(pipeline.transcribe_guide(bad), "")
        self.assertEqual(
            transcriber.paths,
            ["one.wav", "two.wav", "three.wav", "four.wav", "five.wav", "six.wav"],
        )
        for bad_path in (None, "", 5, b"x.wav"):
            self.assertEqual(pipeline.transcribe_guide(bad_path), "")
        self.assertEqual(len(transcriber.paths), 6)
        self.assertEqual(asker.payloads, [])
        self.assertEqual(self.paster.pastes, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.clipboard.values, [])
        self.assertEqual(self.editor.calls, [])

    def test_transcribe_guide_fails_closed_on_error_and_close(self):
        transcriber = FakeTranscriber([RuntimeError("local model failed")])
        pipeline = self.make(FakeAsker([]), transcriber=transcriber)
        self.assertEqual(pipeline.transcribe_guide("x.wav"), "")
        self.assertEqual(transcriber.paths, ["x.wav"])
        pipeline.close()
        self.assertEqual(pipeline.transcribe_guide("y.wav"), "")
        self.assertEqual(transcriber.paths, ["x.wav"])

    def test_transcribe_guide_rejects_oversized_text(self):
        transcriber = FakeTranscriber(["x" * (MAX_TEXT_CHARS + 1)])
        pipeline = self.make(FakeAsker([]), transcriber=transcriber)
        self.assertEqual(pipeline.transcribe_guide("big.wav"), "")
        self.assertEqual(transcriber.paths, ["big.wav"])


class GuideVoiceGateTests(GuideMicBaseTests):
    def test_voice_requires_active_guide_conversation_by_identity_and_epoch(self):
        asker = FakeAsker([guide_reply(), AskResult("answer", "ordinary")])
        self.make(asker)
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_edit("Where is the View tab?")
        conversation = self.pipeline.conversation
        equal_copy = replace(conversation)
        self.assertEqual(equal_copy, conversation)
        self.assertIsNot(equal_copy, conversation)
        self.assertFalse(self.submit_voice("next", equal_copy))
        self.assertFalse(self.submit_voice("next", AskConversation.companion(WINDOW)))
        self.assertEqual(len(asker.payloads), 1)
        self.assertIs(self.pipeline.conversation, conversation)

        self.pipeline.end_conversation()
        self.assertFalse(self.submit_voice("next", conversation))
        self.assertEqual(len(asker.payloads), 1)
        self.assertEqual(self.record.tasks, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.clipboard.values, [])

    def test_voice_rejects_conversation_without_last_turn_guide(self):
        asker = FakeAsker([AskResult("answer", "Paris")])
        self.make(asker)
        with mock.patch("bridge.direct.capture_window", return_value=None):
            self.run_edit("What is the capital of France?")
        conversation = self.pipeline.conversation
        self.assertIsNone(guide_state(conversation.turns))
        self.assertFalse(self.submit_voice("next", conversation))
        self.assertEqual(len(asker.payloads), 1)
        self.assertEqual(self.pipeline.conversation, conversation)

    def test_voice_rejects_invalid_text(self):
        asker = FakeAsker([guide_reply()])
        self.make(asker)
        conversation = self.start_guide()
        for bad in (None, "", "   ", 7, b"next", "\ud800", "x" * (MAX_TEXT_CHARS + 1)):
            with self.subTest(bad=type(bad).__name__):
                self.assertFalse(self.pipeline.submit_guide_voice(bad, conversation))
        self.assertEqual(len(asker.payloads), 1)
        self.assertIs(self.pipeline.conversation, conversation)
        self.assertEqual(self.record.tasks, [])

    def test_voice_requires_foreground_screen_window_and_companion(self):
        cases = (
            "focus",
            "screen",
            "window_zero",
            "not_companion",
        )
        for case in cases:
            with self.subTest(case=case):
                asker = FakeAsker([guide_reply()])
                screen_state = {"enabled": True}
                self.make(asker, screen_enabled=lambda: screen_state["enabled"])
                conversation = self.start_guide()
                if case == "screen":
                    screen_state["enabled"] = False
                if case == "focus":
                    self.focus.hwnd = 9999
                elif case == "window_zero":
                    with self.pipeline._lock:
                        self.pipeline._conversation = replace(conversation, window=0)
                    conversation = self.pipeline.conversation
                elif case == "not_companion":
                    snapshot = SimpleNamespace(text="hello", editable=True)
                    step = GuideStep("View", "ring", True, 1, goal=GOAL)
                    turns = (AskTurn(GOAL, "Open View.", guide=step),)
                    selected = AskConversation.start(snapshot)
                    selected = replace(
                        selected, turns=turns, window=WINDOW, web=False
                    )
                    with self.pipeline._lock:
                        self.pipeline._conversation = selected
                    conversation = selected
                self.assertFalse(self.submit_voice("next", conversation))
                self.assertEqual(len(asker.payloads), 1)
                self.assertEqual(self.record.tasks, [])
                self.assertEqual(self.selection.replaces, [])

    def test_voice_requires_open_idle_pipeline(self):
        asker = FakeAsker([guide_reply()])
        self.make(asker)
        conversation = self.start_guide()
        with self.pipeline._lock:
            self.pipeline._busy = True
        try:
            self.assertFalse(self.submit_voice("next", conversation))
        finally:
            with self.pipeline._lock:
                self.pipeline._busy = False
        self.assertEqual(len(asker.payloads), 1)
        with self.pipeline._lock:
            self.pipeline._edit_active = True
        try:
            self.assertFalse(self.submit_voice("next", conversation))
        finally:
            with self.pipeline._lock:
                self.pipeline._edit_active = False
        self.pipeline.close()
        self.assertFalse(self.submit_voice("next", conversation))
        self.assertEqual(len(asker.payloads), 1)

    def test_voice_rejects_handoff_and_stop_without_any_action(self):
        asker = FakeAsker(
            [
                guide_reply(),
                guide_reply(caption="Click Freeze Panes.", label="Freeze Panes", more=False),
            ]
        )
        self.make(asker, task_enabled=True)
        conversation = self.start_guide()
        events_before = len(self.record.companion_events)
        states_before = len(self.record.ask_states)
        for phrase in (
            "Do it for me",
            "Actually, just do it for me.",
            "stop",
            "selesai",
        ):
            with self.subTest(phrase=phrase):
                self.assertFalse(self.submit_voice(phrase, conversation))
                self.assertIs(self.pipeline.conversation, conversation)
        self.assertEqual(len(asker.payloads), 1)
        self.assertEqual(self.record.tasks, [])
        self.assertEqual(self.record.task_notes, [])
        self.assertEqual(
            len(self.record.companion_events), events_before
        )
        self.assertEqual(len(self.record.ask_states), states_before)
        self.assertEqual(self.paster.pastes, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.clipboard.values, [])
        self.assertEqual(self.editor.calls, [])
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("next", conversation)
        self.assertEqual(len(asker.payloads), 2)
        self.assertEqual(self.pipeline.conversation.turns[-1].guide.number, 2)


class GuideVoiceFlowTests(GuideMicBaseTests):
    def test_voice_next_repeat_and_correction_use_existing_guide_path(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                guide_reply(
                    caption="Click Freeze Panes.",
                    label="Freeze Panes",
                    style="underline",
                    more=True,
                ),
                guide_reply(caption="View is at the top.", label="View", more=True),
                guide_reply(
                    caption="Click the View menu at the top.",
                    label="View",
                    more=True,
                ),
            ]
        )
        self.make(asker, web_enabled=lambda: True, task_enabled=True)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2) as grab, mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("next", conversation)
            self.run_voice("repeat")
            self.run_voice("I don't see it")
        self.assertEqual(grab.call_count, 3)
        self.assertEqual(len(asker.payloads), 4)
        second = asker.payloads[1]
        self.assertIs(second["web"], False)
        self.assertNotIn("task", second)
        self.assertNotIn("screen", second)
        self.assertEqual(second["image"], {"mime": "image/png", "data": "iVBOR3NlY29uZA=="})
        self.assertIn(GOAL, second["instruction"])
        self.assertIn("next", second["instruction"])
        self.assertIn("Step number: 2.", second["instruction"])
        self.assertIn("Repeat the current step", asker.payloads[2]["instruction"])
        self.assertIn("Step number: 2.", asker.payloads[2]["instruction"])
        self.assertIn("could not find", asker.payloads[3]["instruction"])
        self.assertIn("Step number: 2.", asker.payloads[3]["instruction"])
        guide_turns = self.pipeline.conversation.turns
        self.assertEqual(
            [turn.guide.number for turn in guide_turns], [1, 2, 2, 2]
        )
        self.assertEqual(
            [turn.guide.goal for turn in guide_turns], [GOAL] * 4
        )
        self.assertTrue(guide_turns[0].typed)
        self.assertTrue(all(not turn.typed for turn in guide_turns[1:]))
        self.assertEqual(
            self.record.conversations[-1][1].guide_frame,
            (WINDOW, BOUNDS, CAPTURED_2.data),
        )

    def test_voice_free_form_is_clarification_of_same_step_with_label(self):
        question = "What does Freeze Panes do?"
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", label="View", more=True),
                guide_reply(
                    caption="It keeps the top rows visible while you scroll.",
                    label="Freeze Panes",
                    style="underline",
                    more=True,
                ),
                guide_reply(
                    caption="Now click Freeze Top Row.",
                    label="Freeze Top Row",
                    more=False,
                ),
            ]
        )
        self.make(asker, web_enabled=lambda: True, task_enabled=True)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2) as grab, mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice(question, conversation)
            clarification = asker.payloads[1]
            self.assertIs(clarification["web"], False)
            self.assertNotIn("task", clarification)
            self.assertNotIn("screen", clarification)
            self.assertEqual(
                clarification["image"],
                {"mime": "image/png", "data": "iVBOR3NlY29uZA=="},
            )
            instruction = clarification["instruction"]
            self.assertIn(GOAL, instruction)
            self.assertIn(question, instruction)
            self.assertIn("Step number: 1.", instruction)
            self.assertIn("clarification", instruction.lower())
            self.assertIn("concise", instruction.lower())
            self.assertIn("direct answer", instruction.lower())
            self.assertIn("visible", instruction.lower())
            self.assertIn("same step", instruction.lower())
            self.assertNotIn("Step number: 2.", instruction)
            latest = self.pipeline.conversation.turns[-1]
            self.assertEqual(latest.question, question)
            self.assertEqual(
                latest.answer, "It keeps the top rows visible while you scroll."
            )
            self.assertEqual(
                latest.guide,
                GuideStep("Freeze Panes", "underline", True, 1, goal=GOAL),
            )
            self.assertFalse(latest.typed)
            self.assertTrue(latest.used_screen)
            self.assertEqual(
                self.record.conversations[-1][1].guide_frame,
                (WINDOW, BOUNDS, CAPTURED_2.data),
            )
            self.run_voice("next")
        self.assertEqual(grab.call_count, 2)
        self.assertEqual(len(asker.payloads), 3)
        advance = asker.payloads[2]
        self.assertIn(GOAL, advance["instruction"])
        self.assertIn("Step number: 2.", advance["instruction"])
        self.assertEqual(self.pipeline.conversation.turns[-1].guide.number, 2)
        self.assertEqual(
            guide_state(self.pipeline.conversation.turns)[0], GOAL
        )
        self.assertEqual(self.record.tasks, [])
        self.assertEqual(self.record.task_notes, [])

    def test_voice_never_copies_edits_pastes_or_notes(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                guide_reply(
                    caption="View is the top tab.",
                    label="",
                    more=True,
                ),
            ]
        )
        self.make(asker, web_enabled=lambda: True, task_enabled=True)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2) as grab, mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("copy that")
        self.assertEqual(grab.call_count, 1)
        self.assertEqual(asker.payloads[1]["web"], False)
        self.assertNotIn("task", asker.payloads[1])
        self.assertEqual(self.clipboard.values, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.editor.calls, [])
        self.assertEqual(self.paster.pastes, [])
        self.assertEqual(self.record.tasks, [])
        self.assertEqual(self.record.task_notes, [])
        self.assertEqual(self.pipeline.conversation.turns[-1].question, "copy that")
        self.assertEqual(self.pipeline.conversation.turns[-1].answer, "View is the top tab.")

    def test_voice_rejects_task_and_replace_results_from_asker(self):
        for mode, text in (
            ("task", "open notepad"),
            ("replace", "changed"),
        ):
            with self.subTest(mode=mode):
                asker = FakeAsker([guide_reply(), AskResult(mode, text)])
                self.make(asker, task_enabled=True)
                conversation = self.start_guide()
                with mock.patch("bridge.direct.capture_window", return_value=CAPTURED), mock.patch(
                    "bridge.direct.window_rect", return_value=BOUNDS
                ):
                    self.run_voice("next", conversation)
                self.assertEqual(self.record.tasks, [])
                self.assertEqual(self.record.task_notes, [])
                self.assertEqual(self.selection.replaces, [])
                self.assertEqual(self.clipboard.values, [])
                self.assertEqual(self.editor.calls, [])
                self.assertEqual(self.paster.pastes, [])
                self.assertIs(self.pipeline.conversation, conversation)
                self.assertEqual(len(conversation.turns), 1)
                self.assertIn(("edit_failed", 0), self.events)

    def test_voice_invalid_reply_falls_back_without_cue_or_command_echo(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                AskResult(
                    "answer",
                    "Click View, then choose Freeze Panes and paste secrets.",
                    (),
                    True,
                ),
            ]
        )
        self.make(asker)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("What is that?", conversation)
        latest = self.pipeline.conversation.turns[-1]
        self.assertEqual(latest.answer, fallback_text("en"))
        self.assertNotIn("Freeze Panes", latest.answer)
        self.assertEqual(latest.guide.label, "")
        self.assertFalse(latest.guide.more)
        self.assertEqual(latest.guide.number, 1)
        self.assertEqual(latest.guide.goal, GOAL)
        self.assertIsNone(self.record.conversations[-1][1].guide_frame)
        self.assertEqual(self.record.tasks, [])

    def test_voice_answer_dropped_after_app_switch_stops_the_panel_waiting(self):
        def switch_app(_payload):
            if len(asker.payloads) == 2:
                self.focus.hwnd = 5555

        asker = FakeAsker([guide_reply(), guide_reply(label="Freeze Panes")], switch_app)
        self.make(asker)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("next", conversation)
        self.assertIs(self.pipeline.conversation, conversation)
        self.assertEqual(self.record.ask_states[-1], ("failed", None))

    def test_voice_missing_screen_preserves_step_without_asking_or_action(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                guide_reply(caption="Click Freeze Panes.", label="Freeze Panes", more=False),
            ]
        )
        self.make(asker, task_enabled=True)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=None), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("next", conversation)
        self.assertEqual(len(asker.payloads), 1)
        latest = self.pipeline.conversation.turns[-1]
        self.assertEqual(latest.answer, no_screen_text("en"))
        self.assertEqual(latest.guide.label, "")
        self.assertEqual(latest.guide.number, 1)
        self.assertEqual(latest.guide.goal, GOAL)
        self.assertEqual(guide_state(self.pipeline.conversation.turns)[0], GOAL)
        self.assertEqual(self.record.tasks, [])
        self.assertEqual(self.clipboard.values, [])
        self.assertEqual(self.selection.replaces, [])
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("next")
        self.assertEqual(len(asker.payloads), 2)
        self.assertIn("Step number: 2.", asker.payloads[1]["instruction"])
        self.assertEqual(self.pipeline.conversation.turns[-1].guide.number, 2)

    def test_voice_stale_window_bounds_suppress_pointer_and_frame(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                guide_reply(caption="Click Freeze Panes.", label="Freeze Panes", more=True),
            ]
        )
        self.make(asker)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect",
            side_effect=[BOUNDS, BOUNDS, (10, 20, 400, 220)],
        ):
            self.run_voice("next", conversation)
        latest = self.pipeline.conversation.turns[-1]
        self.assertEqual(latest.answer, "Click Freeze Panes.")
        self.assertEqual(latest.guide.label, "")
        self.assertEqual(latest.guide.number, 2)
        self.assertEqual(latest.guide.goal, GOAL)
        self.assertIsNone(self.record.conversations[-1][1].guide_frame)

    def test_guide_screen_current_false_when_window_rect_raises(self):
        pipeline = self.make(FakeAsker([]))
        with mock.patch(
            "bridge.direct.window_rect", side_effect=RuntimeError("window gone")
        ):
            self.assertFalse(pipeline._guide_screen_current(WINDOW, BOUNDS))
        self.focus.hwnd = 9999
        with mock.patch("bridge.direct.window_rect") as rect:
            self.assertFalse(pipeline._guide_screen_current(WINDOW, BOUNDS))
        rect.assert_not_called()

    def test_voice_cancels_when_conversation_closes_during_ask(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingAsker:
            def __init__(self):
                self.payloads = []
                self.calls = 0

            def ask(self, payload, on_progress=None):
                self.payloads.append(payload)
                self.calls += 1
                if self.calls == 1:
                    return guide_reply(caption="Open View.", more=True)
                entered.set()
                release.wait(5.0)
                return guide_reply(caption="Click Freeze Panes.", more=False)

            def cancel(self):
                pass

        asker = BlockingAsker()
        self.make(asker)
        conversation = self.start_guide()
        try:
            with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
                "bridge.direct.window_rect", return_value=BOUNDS
            ):
                self.assertTrue(self.submit_voice("next", conversation))
                self.assertTrue(entered.wait(5.0))
                self.pipeline.end_conversation()
                release.set()
                self.assertTrue(self.pipeline.wait_idle(5.0))
        finally:
            release.set()
        self.assertIsNone(self.pipeline.conversation)
        self.assertEqual(len(self.record.conversations), 1)
        self.assertEqual(
            [data for name, data in self.record.companion_events if name == "ended"],
            [{"reason": "cancelled"}],
        )
        self.assertNotIn(("edit_failed", 0), self.events)
        self.assertEqual(self.record.tasks, [])

    def test_voice_cancels_when_focus_changes_during_ask(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingAsker:
            def __init__(self):
                self.payloads = []
                self.calls = 0

            def ask(self, payload, on_progress=None):
                self.payloads.append(payload)
                self.calls += 1
                if self.calls == 1:
                    return guide_reply(caption="Open View.", more=True)
                entered.set()
                release.wait(5.0)
                return guide_reply(caption="Click Freeze Panes.", more=False)

            def cancel(self):
                pass

        asker = BlockingAsker()
        self.make(asker)
        conversation = self.start_guide()
        try:
            with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
                "bridge.direct.window_rect", return_value=BOUNDS
            ):
                self.assertTrue(self.submit_voice("next", conversation))
                self.assertTrue(entered.wait(5.0))
                self.focus.hwnd = 9999
                release.set()
                self.assertTrue(self.pipeline.wait_idle(5.0))
        finally:
            release.set()
        self.assertIs(self.pipeline.conversation, conversation)
        self.assertEqual(len(self.record.conversations), 1)
        self.assertEqual(
            [data for name, data in self.record.companion_events if name == "ended"],
            [{"reason": "cancelled"}],
        )
        self.assertEqual(self.record.tasks, [])

    def test_voice_cancels_when_pipeline_closes_during_ask(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingAsker:
            def __init__(self):
                self.payloads = []
                self.calls = 0

            def ask(self, payload, on_progress=None):
                self.payloads.append(payload)
                self.calls += 1
                if self.calls == 1:
                    return guide_reply(caption="Open View.", more=True)
                entered.set()
                release.wait(5.0)
                return guide_reply(caption="Click Freeze Panes.", more=False)

            def cancel(self):
                pass

        asker = BlockingAsker()
        self.make(asker)
        conversation = self.start_guide()
        try:
            with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
                "bridge.direct.window_rect", return_value=BOUNDS
            ):
                self.assertTrue(self.submit_voice("next", conversation))
                self.assertTrue(entered.wait(5.0))
                self.pipeline.close(wait=False)
                release.set()
                self.assertTrue(self.pipeline.wait_idle(5.0))
        finally:
            release.set()
        self.assertEqual(len(self.record.conversations), 1)
        self.assertEqual(self.record.tasks, [])
        self.assertIn(
            {"reason": "cancelled"},
            [data for name, data in self.record.companion_events if name == "ended"],
        )

    def test_voice_callbacks_raising_do_not_break_flow(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                guide_reply(caption="Click Freeze Panes.", label="Freeze Panes", more=False),
            ]
        )
        record = RecordingConversation(raise_callbacks=True, asker=asker)
        self.make(asker, record=record)
        conversation = self.start_guide()
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_voice("next", conversation)
        self.assertEqual(self.pipeline.conversation.turns[-1].guide.number, 2)
        self.assertEqual(self.pipeline.conversation.turns[-1].answer, "Click Freeze Panes.")
        self.assertIn(("answered", len("Click Freeze Panes.")), self.events)

    def test_submit_typed_guard_keeps_active_guide_then_regular_ask_after_end(self):
        asker = FakeAsker(
            [
                guide_reply(caption="Open View.", more=True),
                guide_reply(caption="Click Freeze Panes.", label="Freeze Panes", more=False),
                guide_reply(
                    caption="Freeze Panes is on the View tab.",
                    label="Freeze Panes",
                    more=False,
                ),
                AskResult("answer", "Paris is the capital."),
            ]
        )
        self.make(asker, web_enabled=lambda: True)
        conversation = self.start_guide()
        stale = replace(conversation)
        self.assertFalse(self.pipeline.submit_typed("Next step", stale))
        self.assertEqual(len(asker.payloads), 1)
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.assertTrue(
                self.pipeline.submit_typed("Next step", expected_conversation=conversation)
            )
            self.assertTrue(self.pipeline.wait_idle(5.0))
        self.assertEqual(self.pipeline.conversation.turns[-1].guide.number, 2)
        self.assertTrue(self.pipeline.conversation.turns[-1].typed)
        with mock.patch("bridge.direct.capture_window", return_value=CAPTURED_2), mock.patch(
            "bridge.direct.window_rect", return_value=BOUNDS
        ):
            self.run_edit("What is the capital of France?")
        clarification = asker.payloads[-1]
        self.assertIs(clarification["web"], False)
        self.assertNotIn("task", clarification)
        self.assertEqual(
            clarification["image"],
            {"mime": "image/png", "data": "iVBOR3NlY29uZA=="},
        )
        self.assertIn("clarification", clarification["instruction"].lower())
        self.assertIn("Step number: 2.", clarification["instruction"])
        latest = self.pipeline.conversation.turns[-1]
        self.assertEqual(latest.question, "What is the capital of France?")
        self.assertEqual(latest.guide.number, 2)
        self.assertEqual(latest.guide.goal, GOAL)
        self.assertTrue(latest.typed)
        self.assertEqual(self.record.tasks, [])
        self.run_edit("stop")
        self.assertIsNone(self.pipeline.conversation)
        with mock.patch("bridge.direct.capture_window", return_value=None):
            self.run_edit("What is the capital of France?")
        self.assertEqual(asker.payloads[-1]["instruction"], "What is the capital of France?")
        self.assertIsNone(guide_state(self.pipeline.conversation.turns))


if __name__ == "__main__":
    unittest.main()
