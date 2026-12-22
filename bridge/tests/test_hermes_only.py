"""Hermes is the only brain: offline state, no fallback, snips and Ask.

Fakes only. No real gateway, Minutes, Hermes settings or network.
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.ask import AskImage, AskResult
from bridge.direct import DirectPipeline
from bridge.hermes_gateway import GatewayError, GatewayRejected
from bridge.status import status_from_direct_event
from bridge.tests.hermes_fakes import FakeController, FakeHermesAsker, SpyBrain

GUIDE_REPLY = '{"caption": "Click the File menu", "label": "File", "style": "ring", "more": true}'


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, payload):
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, text="make it formal"):
        self.text = text

    def transcribe(self, path):
        return self.text


class FakePaster:
    def __init__(self):
        self.texts = []

    def paste(self, text):
        self.texts.append(text)


class FakeFocus:
    def current(self):
        return 7


class FakeSelection:
    def __init__(self, text="hello"):
        self.snapshot = SimpleNamespace(text=text, editable=True)
        self.replaces = []

    def capture(self):
        return self.snapshot

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        return True


def make_pipeline(
    controller, *, transcriber=None, selection=None, statuses=None, polisher=None
):
    sink = statuses if statuses is not None else []
    extra = {}
    if polisher is not None:
        extra = {"polisher": polisher, "polish_enabled": lambda: True}
    return DirectPipeline(
        FakeDecoder(),
        transcriber or FakeTranscriber(),
        FakePaster(),
        FakeFocus(),
        on_status=lambda name, number: sink.append((name, number)),
        on_dictation_status=lambda status: None,
        on_conversation=controller,
        on_ask_state=controller.on_ask_state,
        selection=selection,
        companion=True,
        **extra,
    )


def events_of(controller):
    return [state for state, _q in controller.ask_states]


class HermesOnlyTests(unittest.TestCase):
    def test_gateway_down_on_spoken_selection_is_offline(self):
        asker = FakeHermesAsker(error=GatewayError("gateway unavailable"))
        controller = FakeController(asker=asker)
        statuses = []
        spy = SpyBrain()
        pipeline = make_pipeline(
            controller, selection=FakeSelection(), statuses=statuses, polisher=spy
        )
        try:
            snapshot = SimpleNamespace(text="hello", editable=True)
            # No other model and no Minutes subprocess may answer instead.
            with mock.patch(
                "subprocess.Popen", side_effect=AssertionError("no subprocess brain")
            ):
                self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot))
                self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(spy.calls, [])
        self.assertIn(("hermes_unavailable", 2), statuses)
        self.assertIn(("edit_failed", 0), [(n, 0) for n, _ in statuses])
        self.assertIn("failed", events_of(controller))
        failed = [q for s, q in controller.ask_states if s == "failed"]
        self.assertTrue(any("Hermes is offline" in (q or "") for q in failed))

    def test_a_spoken_question_that_failed_can_be_sent_again(self):
        asker = FakeHermesAsker(
            results=[GatewayError("gateway unavailable"), AskResult("answer", "done")]
        )
        controller = FakeController(asker=asker)
        kept = []
        controller.on_ask_failed = lambda *args: kept.append(args)
        pipeline = make_pipeline(controller, selection=FakeSelection())
        try:
            snapshot = SimpleNamespace(text="hello", editable=True)
            self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot))
            self.assertTrue(pipeline.wait_idle(5.0))
            (conversation, question, reason), = kept
            self.assertEqual((conversation.text, question), ("hello", "make it formal"))
            self.assertIn("Hermes is offline", reason)
            self.assertTrue(pipeline.submit_typed(question))  # Retry
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(kept), 1)
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 2)
        self.assertEqual(pipeline.conversation.turns[-1].answer, "done")

    def test_a_typed_question_that_failed_opens_nothing(self):
        controller = FakeController(asker=FakeHermesAsker(error=GatewayError("closed")))
        kept = []
        controller.on_ask_failed = lambda *args: kept.append(args)
        pipeline = make_pipeline(controller, selection=FakeSelection())
        try:
            self.assertTrue(
                pipeline.start_conversation(SimpleNamespace(text="hello", editable=True))
            )
            self.assertTrue(pipeline.submit_typed("why?"))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(kept, [])

    def test_rejected_turn_reports_model_setup(self):
        asker = FakeHermesAsker(error=GatewayRejected("bad model"))
        controller = FakeController(asker=asker)
        pipeline = make_pipeline(controller, selection=FakeSelection())
        try:
            snapshot = SimpleNamespace(text="hello", editable=True)
            self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        failed = [q for s, q in controller.ask_states if s == "failed"]
        self.assertTrue(any("model setup" in (q or "") for q in failed))

    def test_spoken_typed_and_snip_reach_hermes(self):
        asker = FakeHermesAsker(result=AskResult("answer", "done"))
        controller = FakeController(asker=asker)
        pipeline = make_pipeline(controller, selection=FakeSelection())
        try:
            snapshot = SimpleNamespace(text="hello", editable=True)
            self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(asker.calls), 1)

            self.assertTrue(pipeline.start_conversation(snapshot))
            self.assertTrue(pipeline.submit_typed("summarize this"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(asker.calls), 2)

            image = AskImage("image/png", b"\x89PNG\r\n")
            self.assertTrue(pipeline.start_image_conversation(image))
            self.assertTrue(pipeline.submit_typed("what is this"))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(asker.calls), 3)
            self.assertEqual(len(asker.calls[2]["images"]), 1)
        finally:
            pipeline.close()

    def test_dictation_pastes_while_gateway_down(self):
        asker = FakeHermesAsker(error=GatewayError("gateway unavailable"))
        controller = FakeController(asker=asker)
        transcriber = FakeTranscriber("hello there")
        pipeline = make_pipeline(controller, transcriber=transcriber)
        paster = pipeline._paster
        try:
            self.assertTrue(pipeline.submit([b"\x01"], 1, 7))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(paster.texts, ["hello there"])
        self.assertEqual(asker.calls, [])

    def test_ask_without_passport_uses_local_pipeline(self):
        asker = FakeHermesAsker(result=AskResult("answer", "hi"))
        controller = FakeController(asker=asker)
        pipeline = make_pipeline(controller)
        try:
            self.assertTrue(pipeline.start_companion_conversation(window=0))
            self.assertTrue(pipeline.submit_typed("hello"))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)

    def test_hermes_unavailable_sends_no_device_status(self):
        self.assertIsNone(status_from_direct_event("hermes_unavailable", 2))

    def test_offline_pill_state(self):
        from bridge.overlay import pill_view

        view = pill_view(
            SimpleNamespace(
                phase="edit_failed",
                outcome="hermes_offline",
                job_id=1,
                total_s=1.0,
                polishing_s=0.0,
            )
        )
        self.assertEqual(view.label, "Hermes is offline")
        self.assertTrue(view.warning)

    def test_ask_starts_without_hermes_and_reports_offline(self):
        controller = FakeController(asker=None)
        pipeline = make_pipeline(controller, selection=FakeSelection())
        try:
            self.assertTrue(pipeline.start_companion_conversation(window=0))
            snapshot = SimpleNamespace(text="hello", editable=True)
            self.assertTrue(pipeline.start_conversation(snapshot))
            self.assertTrue(pipeline.submit_typed("hello"))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        failed = [q for s, q in controller.ask_states if s == "failed"]
        self.assertTrue(any("Hermes is offline" in (q or "") for q in failed))
        self.assertTrue(any("Start Hermes Desktop" in (q or "") for q in failed))

    def test_ask_offline_code_1_when_not_installed(self):
        controller = FakeController(asker=None)
        controller.hermes_installed = lambda: False
        pipeline = make_pipeline(controller, selection=FakeSelection())
        try:
            snapshot = SimpleNamespace(text="hello", editable=True)
            self.assertTrue(pipeline.start_conversation(snapshot))
            self.assertTrue(pipeline.submit_typed("hello"))
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        failed = [q for s, q in controller.ask_states if s == "failed"]
        self.assertTrue(any("Install Hermes Desktop" in (q or "") for q in failed))

    def _walkthrough_pipeline(self, controller, statuses):
        pipeline = make_pipeline(
            controller, selection=FakeSelection(), statuses=statuses
        )
        pipeline._screen_capture_enabled = lambda: True
        return pipeline

    def test_walkthrough_reaches_hermes_with_image_and_no_tools(self):
        asker = FakeHermesAsker(
            result=AskResult("answer", GUIDE_REPLY, used_screen=True),
            walkthrough="open the File menu",
        )
        controller = FakeController(asker=asker)
        statuses = []
        pipeline = self._walkthrough_pipeline(controller, statuses)
        image = AskImage("image/png", b"\x89PNG")
        try:
            with mock.patch.object(
                pipeline,
                "_capture_guide_screen",
                return_value=(image, (0, 0, 10, 10), 55),
            ):
                with mock.patch("bridge.direct.list_controls", return_value=()):
                    with mock.patch("bridge.direct.window_title", return_value=""):
                        self.assertTrue(
                            pipeline.start_companion_conversation(window=55)
                        )
                        self.assertTrue(pipeline.submit_typed("show me how to open a file"))
                        self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        call = asker.calls[0]
        self.assertEqual(call["allowed"], ())
        self.assertEqual(len(call["images"]), 1)
        self.assertFalse(call["new_chat"])
        self.assertIn(("guide_started", 1), statuses)

    def test_walkthrough_end_follow_up_logs_guide_done(self):
        asker = FakeHermesAsker(
            result=AskResult("answer", GUIDE_REPLY, used_screen=True),
            walkthrough="open the File menu",
        )
        controller = FakeController(asker=asker)
        statuses = []
        pipeline = self._walkthrough_pipeline(controller, statuses)
        image = AskImage("image/png", b"\x89PNG")
        try:
            with mock.patch.object(
                pipeline,
                "_capture_guide_screen",
                return_value=(image, (0, 0, 10, 10), 55),
            ):
                with mock.patch("bridge.direct.list_controls", return_value=()):
                    with mock.patch("bridge.direct.window_title", return_value=""):
                        self.assertTrue(
                            pipeline.start_companion_conversation(window=55)
                        )
                        self.assertTrue(pipeline.submit_typed("show me how to open a file"))
                        self.assertTrue(pipeline.wait_idle(5.0))
                        self.assertTrue(pipeline.submit_typed("end"))
                        self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertIn(("guide_started", 1), statuses)
        self.assertTrue(any(name == "guide_done" for name, _n in statuses))

    def test_walkthrough_three_steps_logs_started_once_done_once(self):
        asker = FakeHermesAsker(
            result=AskResult("answer", GUIDE_REPLY, used_screen=True),
            walkthrough="open the File menu",
        )
        controller = FakeController(asker=asker)
        statuses = []
        pipeline = self._walkthrough_pipeline(controller, statuses)
        image = AskImage("image/png", b"\x89PNG")
        try:
            with mock.patch.object(
                pipeline,
                "_capture_guide_screen",
                return_value=(image, (0, 0, 10, 10), 55),
            ):
                with mock.patch("bridge.direct.list_controls", return_value=()):
                    with mock.patch("bridge.direct.window_title", return_value=""):
                        self.assertTrue(
                            pipeline.start_companion_conversation(window=55)
                        )
                        self.assertTrue(pipeline.submit_typed("show me how to open a file"))
                        self.assertTrue(pipeline.wait_idle(5.0))
                        self.assertTrue(pipeline.submit_typed("next"))
                        self.assertTrue(pipeline.wait_idle(5.0))
                        self.assertTrue(pipeline.submit_typed("next"))
                        self.assertTrue(pipeline.wait_idle(5.0))
                        self.assertTrue(pipeline.submit_typed("end"))
                        self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        started = [n for name, n in statuses if name == "guide_started"]
        done = [n for name, n in statuses if name == "guide_done"]
        self.assertEqual(started, [1])
        self.assertEqual(done, [3])

    def test_walkthrough_voice_follow_up_reaches_hermes(self):
        asker = FakeHermesAsker(
            result=AskResult("answer", GUIDE_REPLY, used_screen=True),
            walkthrough="open the File menu",
        )
        controller = FakeController(asker=asker)
        statuses = []
        pipeline = self._walkthrough_pipeline(controller, statuses)
        pipeline._guide_foreground = lambda window: True
        image = AskImage("image/png", b"\x89PNG")
        try:
            with mock.patch.object(
                pipeline,
                "_capture_guide_screen",
                return_value=(image, (0, 0, 10, 10), 55),
            ):
                with mock.patch("bridge.direct.list_controls", return_value=()):
                    with mock.patch("bridge.direct.window_title", return_value=""):
                        self.assertTrue(
                            pipeline.start_companion_conversation(window=55)
                        )
                        self.assertTrue(pipeline.submit_typed("show me how to open a file"))
                        self.assertTrue(pipeline.wait_idle(5.0))
                        self.assertEqual(len(asker.calls), 1)
                        conversation = pipeline._conversation
                        self.assertIsNotNone(conversation)
                        self.assertTrue(
                            pipeline.submit_guide_voice("next", conversation)
                        )
                        self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 2)
        self.assertFalse(any(name == "hermes_unavailable" for name, _n in statuses))

    def test_walkthrough_step_with_gateway_down_is_offline(self):
        asker = FakeHermesAsker(
            error=GatewayError("gateway unavailable"),
            walkthrough="open the File menu",
        )
        controller = FakeController(asker=asker)
        statuses = []
        pipeline = self._walkthrough_pipeline(controller, statuses)
        image = AskImage("image/png", b"\x89PNG")
        try:
            with mock.patch.object(
                pipeline,
                "_capture_guide_screen",
                return_value=(image, (0, 0, 10, 10), 55),
            ):
                with mock.patch("bridge.direct.list_controls", return_value=()):
                    with mock.patch("bridge.direct.window_title", return_value=""):
                        self.assertTrue(
                            pipeline.start_companion_conversation(window=55)
                        )
                        self.assertTrue(pipeline.submit_typed("show me how to open a file"))
                        self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertIn(("hermes_unavailable", 2), statuses)


if __name__ == "__main__":
    unittest.main()
