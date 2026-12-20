"""Hands-free PC mic guide tests with injected fakes and no real hardware."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from bridge.ask import AskConversation, AskResult
from bridge.ask_panel import (
    HANDS_FREE_STOP_TEXT,
    HANDS_FREE_TEXT,
    AskPanel,
    PanelView,
    reduce,
)
from bridge.guide import GuideStep
from bridge.guide_live import (
    FOCUS_HINT,
    HANDOFF_HINT,
    HEAR_ERROR_HINT,
    LISTENING_TEXT,
    MIC_ERROR_HINT,
    REJECTED_HINT,
    SPEAKING_TEXT,
    STATUS_TEXT,
    THINKING_TEXT,
    TIMEOUT_HINT,
    UNAVAILABLE_HINT,
)

HWND = 100
PANEL_HWND = 777


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeUi:
    def __init__(self):
        self.jobs = []
        self.timers = {}
        self._next = 1

    def post(self, work):
        self.jobs.append(work)

    def drain(self, limit=300):
        count = 0
        while self.jobs and count < limit:
            work = self.jobs.pop(0)
            work()
            count += 1

    def after(self, delay, work):
        ident = self._next
        self._next += 1
        self.timers[ident] = (delay, work)
        return ident

    def after_cancel(self, ident):
        self.timers.pop(ident, None)

    def fire_once(self):
        items = list(self.timers.items())
        self.timers.clear()
        for _ident, (_delay, work) in items:
            work()
        return len(items)


class FakePresenter:
    def __init__(self, state, events):
        self.state = state
        self.events = events
        self.voice_on = False
        self.spoken = []
        self.speaking = False
        self.stops = 0
        self.cancelled = 0
        self.cleared = 0
        self.closed = False
        self.restore_calls = []
        self.restore_result = True

    def foreground(self):
        return self.state["fg"]

    def active_hwnd(self):
        return self.state.get("active_hwnd", HWND)

    def present(self, result, conversation=None, caption=None):
        self.events.append(("present", caption))
        return True

    def speak(self, text):
        self.events.append(("speak", text))
        if not self.voice_on:
            return
        self.spoken.append(text)
        self.speaking = True

    def is_speaking(self):
        return self.speaking

    def stop_voice(self):
        self.events.append(("stop_voice",))
        self.stops += 1
        self.speaking = False

    def cancel_cue(self):
        self.cancelled += 1

    def clear_cue(self):
        self.cleared += 1

    def restore_focus(self, hwnd, own=()):
        self.restore_calls.append((hwnd, tuple(own)))
        self.events.append(("restore", hwnd))
        if not self.restore_result:
            return False
        self.state["fg"] = hwnd
        return True

    def close(self):
        self.closed = True


class FakePanel:
    def __init__(self, on_action, state=None):
        self.on_action = on_action
        self.state = state
        self.shows = []
        self.view = None
        self.closed = False
        self._handles = (PANEL_HWND,)
        self.released = 0
        self.avoided = []

    def show(self, view, activate=False):
        self.view = view
        self.shows.append((view, activate))

    def close(self):
        self.closed = True

    def handles(self):
        return self._handles

    def owns_foreground(self):
        return bool(self.state and self.state.get("fg") in self._handles)

    def release_focus(self):
        self.released += 1

    def avoid_target(self, rect):
        self.avoided.append(rect)


class FakePipeline:
    def __init__(self):
        self.conversation = None
        self.typed = []
        self.voice_submits = []
        self.transcribed_paths = []
        self.transcription = "Next step"
        self.accept_voice = True
        self.accept_typed = True
        self.voice_error = None
        self.on_voice_submit = None
        self.ended = 0

    def transcribe_guide(self, path):
        self.transcribed_paths.append(path)
        return self.transcription

    def submit_guide_voice(self, text, conversation):
        self.voice_submits.append((text, conversation))
        if self.voice_error is not None:
            raise self.voice_error
        if self.on_voice_submit is not None:
            self.on_voice_submit(text, conversation)
        return self.accept_voice

    def submit_typed(self, question):
        self.typed.append(question)
        return self.accept_typed

    def apply_answer(self):
        return False

    def end_conversation(self):
        self.ended += 1
        self.conversation = None

    def start_conversation(self, snapshot):
        return False

    def start_image_conversation(self, image):
        return False


class FakeListener:
    def __init__(self, transcribe, log, listen_error=None):
        self.transcribe = transcribe
        self.log = log
        self.listen_error = listen_error
        self.listens = []
        self.captures = 0
        self.stops = 0
        self.closes = 0
        self.closed = False

    def listen(self, on_text, on_error, on_level=None):
        if self.listen_error is not None:
            raise self.listen_error
        self.listens.append((on_text, on_error))
        self.captures += 1
        self.log.append(("listen", self.captures))

    def stop(self):
        self.stops += 1
        self.log.append(("stop",))

    def close(self):
        self.closes += 1
        self.closed = True
        self.log.append(("close",))

    def deliver(self, wav="C:/tmp/guide-listen.wav"):
        on_text, on_error = self.listens[-1]
        try:
            text = self.transcribe(wav)
        except Exception:
            on_error("transcription")
            return
        if isinstance(text, str) and text.strip():
            on_text(text.strip())
        else:
            on_error("transcription")

    def fail(self, reason):
        _on_text, on_error = self.listens[-1]
        on_error(reason)

    def say_raw(self, text):
        on_text, _on_error = self.listens[-1]
        on_text(text)


class FakeVisuals:
    def prepare(self):
        pass

    def handle(self, name, data):
        pass

    def panel_closed(self):
        pass

    def close(self):
        pass

    def wave_origin(self):
        return None


class FakeTaskController:
    def enabled(self):
        return False

    def available(self):
        return False

    def active(self):
        return False

    def takes_notes(self):
        return False

    def prepare(self):
        pass

    def close(self):
        pass

    def stop(self):
        pass

    def put_away_result(self):
        pass

    def add_note(self, text):
        pass

    def start(self, goal, background=False):
        pass


def guide_result(
    text="Click the View tab.",
    label="View",
    more=True,
    number=1,
    mode="answer",
):
    return AskResult(
        mode,
        text,
        used_screen=True,
        guide=GuideStep(label, "ring", more, number) if mode == "answer" else None,
    )


def guide_conversation(companion=True):
    base = (
        AskConversation.companion(HWND)
        if companion
        else AskConversation.start(SimpleNamespace(text="hello", editable=False))
    )
    result = guide_result()
    return base.after("Where is the View tab?", result), result


class Harness:
    def __init__(self, voice=False, confirm=True):
        self.ui = FakeUi()
        self.events = []
        self.panels = []
        self.listeners = []
        self.listener_options = {}
        self.state = {"fg": HWND, "active_hwnd": HWND}
        self.presenter = FakePresenter(self.state, self.events)
        self.presenter.voice_on = bool(voice)
        self.clock = FakeClock()
        self.confirm_answer = confirm
        self.confirm_calls = 0
        self.pipeline = FakePipeline()

        def confirm_callback():
            self.confirm_calls += 1
            self.events.append(("confirm",))
            return self.confirm_answer

        def listener_factory(transcribe):
            listener = FakeListener(transcribe, self.events, **self.listener_options)
            self.listeners.append(listener)
            return listener

        def panel_factory(on_action):
            panel = FakePanel(on_action, self.state)
            self.panels.append(panel)
            return panel

        kwargs = {}
        if confirm is not None:
            kwargs["confirm_hands_free"] = confirm_callback
        self.controller = passport.AskPanelController(
            self.ui,
            1.0,
            panel_factory=panel_factory,
            post=self.ui.post,
            voice_enabled=lambda: self.presenter.voice_on,
            guide_presenter_factory=lambda _controller: self.presenter,
            guide_listener_factory=listener_factory,
            hands_free_clock=self.clock,
            visuals_factory=lambda _root, _scale: FakeVisuals(),
            task_controller_factory=lambda: FakeTaskController(),
            **kwargs,
        )
        self.controller.attach_pipeline(self.pipeline)

    @property
    def panel(self):
        return self.panels[-1]

    @property
    def listener(self):
        return self.listeners[-1]

    @property
    def live(self):
        return self.controller._live

    def open_guide(self, companion=True):
        conversation, result = guide_conversation(companion)
        self.conversation = conversation
        self.guide_result = result
        self.pipeline.conversation = conversation
        self.controller.on_conversation(conversation, result)
        self.ui.drain()
        return conversation, result

    def start(self, from_panel_focus=True):
        if from_panel_focus:
            self.state["fg"] = PANEL_HWND
        self.controller._on_action("hands_free", None)
        self.ui.drain()

    def deliver(self, text, wav="C:/tmp/guide-turn.wav"):
        self.pipeline.transcription = text
        self.listener.deliver(wav)
        self.ui.drain()

    def answer(self, conversation, question="Next step", text="Click the View tab.", label="View", more=True, number=2):
        result = guide_result(text, label=label, more=more, number=number)
        next_conversation = conversation.after(question, result)
        self.pipeline.conversation = next_conversation
        self.controller.on_conversation(next_conversation, result)
        self.ui.drain()
        return next_conversation, result

    def close(self):
        try:
            self.controller.close()
        except Exception:
            pass


class HandsFreeControllerTests(unittest.TestCase):
    def make(self, **kwargs):
        harness = Harness(**kwargs)
        self.addCleanup(harness.close)
        harness.open_guide()
        return harness

    def expect_listening(self, harness):
        self.assertEqual(harness.live.state, "listening")
        self.assertEqual(harness.panel.view.hands_free, LISTENING_TEXT)
        self.assertIsNone(harness.panel.view.hands_free_hint)
        self.assertEqual(len(harness.listeners), 1)
        self.assertEqual(harness.listener.captures, 1)

    def test_zero_captures_before_consent_and_cancel_starts_nothing(self):
        harness = self.make(confirm=False)
        self.assertEqual(harness.listeners, [])
        self.assertEqual(harness.pipeline.transcribed_paths, [])
        self.assertEqual(harness.pipeline.voice_submits, [])
        harness.start()
        self.assertEqual(harness.confirm_calls, 1)
        self.assertEqual(harness.listeners, [])
        self.assertEqual(harness.pipeline.transcribed_paths, [])
        self.assertEqual(harness.pipeline.voice_submits, [])
        self.assertFalse(harness.live is not None and harness.live.active)
        self.assertIsNone(harness.panel.view.hands_free)
        self.assertIsNone(harness.panel.view.hands_free_hint)

    def test_consent_restores_target_focus_then_rechecks_before_mic(self):
        harness = self.make()
        harness.events.clear()
        harness.start()
        self.expect_listening(harness)
        self.assertEqual(harness.confirm_calls, 1)
        names = [event[0] for event in harness.events]
        self.assertLess(names.index("confirm"), names.index("restore"))
        self.assertLess(names.index("restore"), names.index("listen"))
        self.assertEqual(harness.presenter.restore_calls, [(HWND, (PANEL_HWND,))])
        self.assertEqual(harness.panel.released, 1)
        self.assertEqual(harness.state["fg"], HWND)

        failed = self.make()
        failed.presenter.restore_result = False
        failed.events.clear()
        failed.start()
        self.assertEqual(failed.presenter.restore_calls, [(HWND, (PANEL_HWND,))])
        self.assertEqual(failed.listeners, [])
        self.assertEqual(failed.pipeline.transcribed_paths, [])
        self.assertFalse(failed.live.active)
        self.assertIsNone(failed.panel.view.hands_free)
        self.assertEqual(failed.panel.view.hands_free_hint, FOCUS_HINT)

    def press_target(self, harness):
        harness.controller._on_target_press()
        for work in list(harness.ui.timers.values())[-1:]:
            work[-1]() if isinstance(work, tuple) else work()
        harness.ui.drain()

    def test_pressing_the_control_asks_for_the_next_step(self):
        harness = self.make()
        self.press_target(harness)
        self.assertEqual(harness.pipeline.typed, ["I clicked it"])

        switched = self.make()
        switched.state["fg"] = 999
        self.press_target(switched)
        self.assertEqual(switched.pipeline.typed, [])

    def test_pressing_the_control_continues_hands_free(self):
        harness = self.make()
        harness.start()
        self.press_target(harness)
        self.assertEqual([text for text, _ in harness.pipeline.voice_submits], ["I clicked it"])
        self.assertEqual(harness.pipeline.typed, [])
        self.assertTrue(harness.live.active)

    def test_consent_silences_previous_speech_before_listener_starts(self):
        harness = self.make(voice=True)
        self.assertTrue(harness.presenter.speaking)
        harness.events.clear()
        harness.start()
        self.expect_listening(harness)
        names = [event[0] for event in harness.events]
        self.assertLess(names.index("confirm"), names.index("stop_voice"))
        self.assertLess(names.index("stop_voice"), names.index("restore"))
        self.assertLess(names.index("restore"), names.index("listen"))
        self.assertFalse(harness.presenter.speaking)

        cancelled = self.make(voice=True, confirm=False)
        self.assertTrue(cancelled.presenter.speaking)
        cancelled.events.clear()
        cancelled.start()
        self.assertTrue(cancelled.presenter.speaking)
        self.assertNotIn("stop_voice", [event[0] for event in cancelled.events])

    def test_consent_dialog_is_clear_cancel_default_and_not_persisted(self):
        harness = Harness(confirm=None)
        self.addCleanup(harness.close)
        harness.open_guide()
        harness.state["fg"] = PANEL_HWND
        observed = {}

        def fake_ask(title, message, **options):
            observed["title"] = title
            observed["message"] = message
            observed["options"] = options
            return False

        with mock.patch("tkinter.messagebox.askokcancel", side_effect=fake_ask):
            harness.controller._on_action("hands_free", None)
            harness.ui.drain()
        self.assertEqual(harness.listeners, [])
        message = observed["message"].lower()
        self.assertIn("microphone", message)
        self.assertIn("between answers", message)
        self.assertIn("stays on this computer", message)
        self.assertIn("deepseek", message)
        self.assertIn("screenshots", message)
        self.assertIn("takes no computer actions", message)
        self.assertIn("esc", message)
        self.assertEqual(observed["options"].get("default"), "cancel")
        self.assertIn("parent", observed["options"])
        self.assertFalse(harness.controller._view_state().mode == "closed")

    def test_voice_reply_uses_only_guide_methods_and_expected_thinking(self):
        harness = self.make()
        conversation = harness.conversation
        harness.start()
        self.expect_listening(harness)
        harness.deliver("Next step", wav="turn-1.wav")
        self.assertEqual(harness.pipeline.transcribed_paths, ["turn-1.wav"])
        self.assertEqual(
            harness.pipeline.voice_submits, [("Next step", conversation)]
        )
        self.assertEqual(harness.pipeline.typed, [])
        self.assertEqual(harness.live.state, "thinking")
        self.assertEqual(harness.panel.view.hands_free, THINKING_TEXT)
        self.assertEqual(harness.listener.captures, 1)

        harness.controller.on_ask_state("thinking", "Next step")
        harness.ui.drain()
        self.assertEqual(harness.live.state, "thinking")
        self.assertFalse(harness.listener.closed)
        self.assertEqual(harness.panel.view.hands_free, THINKING_TEXT)
        self.assertEqual(harness.panel.view.pending, "Next step")

        harness.controller.on_companion_event(
            "transcript", {"text": "Next step", "live": False}
        )
        harness.ui.drain()
        self.assertEqual(harness.live.state, "thinking")

        # A physical press is still an interruption during a hands-free wait.
        harness.controller.on_companion_event("press", {"window": HWND})
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertIsNone(harness.panel.view.hands_free)

    def test_answer_speaks_then_rearms_and_waits_for_speech_to_finish(self):
        harness = self.make(voice=True)
        conversation = harness.conversation
        harness.start()
        harness.deliver("Next step")
        harness.controller.on_ask_state("thinking", "Next step")
        harness.ui.drain()
        conversation, _result = harness.answer(conversation)
        self.assertEqual(harness.live.state, "speaking")
        self.assertEqual(harness.panel.view.hands_free, SPEAKING_TEXT)
        self.assertEqual(harness.listener.captures, 1)
        self.assertEqual(len(harness.presenter.spoken), 2)

        harness.ui.fire_once()
        self.assertEqual(harness.listener.captures, 1)

        harness.presenter.speaking = False
        harness.ui.fire_once()
        harness.ui.drain()
        self.assertEqual(harness.live.state, "listening")
        self.assertEqual(harness.panel.view.hands_free, LISTENING_TEXT)
        self.assertEqual(harness.listener.captures, 2)

        harness.deliver("I don't see it")
        self.assertEqual(harness.pipeline.voice_submits[-1][0], "I don't see it")
        self.assertEqual(harness.pipeline.voice_submits[-1][1], conversation)
        self.assertEqual(harness.pipeline.typed, [])

    def test_answer_without_speak_rearms_immediately(self):
        harness = self.make(voice=False)
        conversation = harness.conversation
        harness.start()
        harness.deliver("Next step")
        harness.answer(conversation)
        self.assertEqual(harness.live.state, "listening")
        self.assertEqual(harness.panel.view.hands_free, LISTENING_TEXT)
        self.assertEqual(harness.listener.captures, 2)

    def test_stop_button_releases_mic_in_listening_thinking_and_speaking(self):
        for stage in ("listening", "thinking", "speaking"):
            with self.subTest(stage=stage):
                harness = self.make(voice=stage == "speaking")
                conversation = harness.conversation
                harness.start()
                if stage in ("thinking", "speaking"):
                    harness.deliver("Next step")
                if stage == "speaking":
                    harness.answer(conversation)
                    self.assertEqual(harness.panel.view.hands_free, SPEAKING_TEXT)
                harness.controller._on_action("hands_free_stop", None)
                harness.ui.drain()
                self.assertFalse(harness.live.active)
                self.assertTrue(harness.listener.closed)
                self.assertIsNone(harness.panel.view.hands_free)
                self.assertIsNone(harness.panel.view.hands_free_hint)
                self.assertEqual(harness.panel.view.mode, "compact")

    def test_stop_button_focus_loss_and_timeout_silence_playing_guidance(self):
        harness = self.make(voice=True)
        conversation = harness.conversation
        harness.start()
        harness.deliver("Next step")
        harness.answer(conversation)
        self.assertEqual(harness.live.state, "speaking")
        self.assertTrue(harness.presenter.speaking)
        stops = harness.presenter.stops
        harness.controller._on_action("hands_free_stop", None)
        harness.ui.drain()
        self.assertEqual(harness.presenter.stops, stops + 1)
        self.assertFalse(harness.presenter.speaking)
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)

        focus = self.make(voice=True)
        conversation = focus.conversation
        focus.start()
        focus.deliver("Next step")
        focus.answer(conversation)
        self.assertEqual(focus.live.state, "speaking")
        self.assertTrue(focus.presenter.speaking)
        stops = focus.presenter.stops
        focus.state["fg"] = 999
        focus.ui.fire_once()
        focus.ui.drain()
        self.assertEqual(focus.presenter.stops, stops + 1)
        self.assertFalse(focus.presenter.speaking)
        self.assertFalse(focus.live.active)
        self.assertTrue(focus.listener.closed)
        self.assertEqual(focus.panel.view.hands_free_hint, FOCUS_HINT)

        timeout = self.make(voice=True)
        conversation = timeout.conversation
        timeout.start()
        timeout.deliver("Next step")
        timeout.answer(conversation)
        self.assertEqual(timeout.live.state, "speaking")
        self.assertTrue(timeout.presenter.speaking)
        stops = timeout.presenter.stops
        timeout.clock.now = 121.0
        timeout.ui.fire_once()
        timeout.ui.drain()
        self.assertEqual(timeout.presenter.stops, stops + 1)
        self.assertFalse(timeout.presenter.speaking)
        self.assertFalse(timeout.live.active)
        self.assertTrue(timeout.listener.closed)
        self.assertEqual(timeout.panel.view.hands_free_hint, TIMEOUT_HINT)

    def test_stopped_pending_answer_is_shown_but_not_spoken(self):
        harness = self.make(voice=True)
        conversation = harness.conversation
        harness.start()
        harness.deliver("Next step")
        self.assertEqual(harness.live.state, "thinking")
        stops = harness.presenter.stops
        harness.controller._on_action("hands_free_stop", None)
        harness.ui.drain()
        self.assertEqual(harness.presenter.stops, stops + 1)
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        spoken = list(harness.presenter.spoken)

        next_conversation, _result = harness.answer(
            conversation,
            question="Next step",
            text="Click the View tab.",
        )
        self.assertEqual(harness.presenter.spoken, spoken)
        self.assertFalse(harness.presenter.speaking)
        self.assertEqual(
            harness.panel.view.latest_turn.answer, "Click the View tab."
        )
        self.assertIn(("present", "Click the View tab."), harness.events)
        self.assertFalse(harness.live.active)

        harness.answer(
            next_conversation,
            question="Next step",
            text="Click the File tab.",
        )
        self.assertEqual(harness.presenter.spoken, spoken + ["Click the File tab."])

    def test_focus_stopped_pending_answer_is_muted_and_plain_answer_is_spoken(self):
        harness = self.make(voice=True)
        conversation = harness.conversation
        harness.start()
        harness.deliver("Next step")
        self.assertEqual(harness.live.state, "thinking")
        harness.state["fg"] = 999
        harness.ui.fire_once()
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        spoken = list(harness.presenter.spoken)
        harness.answer(conversation, question="Next step", text="Click the View tab.")
        self.assertEqual(harness.presenter.spoken, spoken)
        self.assertEqual(
            harness.panel.view.latest_turn.answer, "Click the View tab."
        )

        plain = self.make(voice=True)
        conversation = plain.conversation
        plain.start()
        plain.deliver("What is this?")
        spoken = list(plain.presenter.spoken)
        result = AskResult("answer", "Paris is the capital.")
        changed = conversation.after("What is this?", result)
        plain.pipeline.conversation = changed
        plain.controller.on_conversation(changed, result)
        plain.ui.drain()
        self.assertEqual(
            plain.presenter.spoken, spoken + ["Paris is the capital."]
        )
        self.assertTrue(plain.presenter.speaking)
        self.assertFalse(plain.live.active)

    def test_mute_does_not_outlive_the_question_it_was_for(self):
        for drop in ("close", "failed"):
            with self.subTest(drop=drop):
                harness = self.make(voice=True)
                harness.start()
                harness.deliver("Next step")
                harness.controller._on_action("hands_free_stop", None)
                harness.ui.drain()
                if drop == "close":
                    harness.controller._on_action("close", None)
                else:
                    harness.controller.on_ask_state("failed", None)
                harness.ui.drain()
                conversation, _ = harness.open_guide()
                spoken = list(harness.presenter.spoken)
                harness.answer(conversation, question="Next step", text="Click File.")
                self.assertEqual(harness.presenter.spoken, spoken + ["Click File."])

    def test_retry_returns_to_the_guided_window_before_asking(self):
        harness = self.make()
        harness.controller._on_action("typed_submit", "Next step")
        harness.controller.on_ask_state("failed", None)
        harness.ui.drain()
        harness.state["fg"] = PANEL_HWND
        harness.controller._on_action("retry", None)
        self.assertEqual(harness.state["fg"], HWND)

    def test_stop_invalidates_late_callbacks_and_cancels_timer(self):
        harness = self.make()
        harness.start()
        listener = harness.listener
        late_text = listener.listens[-1][0]
        late_error = listener.listens[-1][1]
        harness.controller._on_action("hands_free_stop", None)
        harness.ui.drain()
        self.assertEqual(harness.ui.timers, {})
        late_text("Next step")
        late_error("device")
        harness.ui.drain()
        self.assertEqual(harness.pipeline.voice_submits, [])
        self.assertIsNone(harness.panel.view.hands_free)
        self.assertIsNone(harness.panel.view.hands_free_hint)
        self.assertEqual(harness.live.state, "off")

    def test_handoff_and_voice_stop_do_not_submit(self):
        for phrase, expected_hint in (("Do it for me", HANDOFF_HINT), ("stop", None)):
            with self.subTest(phrase=phrase):
                harness = self.make()
                harness.start()
                harness.deliver(phrase)
                self.assertEqual(harness.pipeline.voice_submits, [])
                self.assertFalse(harness.live.active)
                self.assertTrue(harness.listener.closed)
                self.assertIsNone(harness.panel.view.hands_free)
                self.assertEqual(harness.panel.view.hands_free_hint, expected_hint)

    def test_typing_recording_esc_and_close_stop_hands_free(self):
        harness = self.make()
        harness.start()
        harness.controller._on_action("typed_submit", "Next step")
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertEqual(harness.pipeline.typed, ["Next step"])
        self.assertEqual(harness.pipeline.voice_submits, [])

        harness = self.make()
        harness.start()
        harness.controller.on_ask_state("listening", None)
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)

        harness = self.make()
        harness.start()
        harness.controller._on_action("close", None)
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertEqual(harness.panel.view.mode, "closed")

        harness = self.make()
        harness.start()
        listener = harness.listener
        harness.controller._on_action("hands_free_stop", None)
        harness.ui.drain()
        harness.start()
        self.assertTrue(harness.live.active)
        harness.controller.close()
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(listener.closed)

    def test_failure_rejection_task_and_guide_end_stop_session(self):
        harness = self.make()
        harness.start()
        harness.deliver("Next step")
        harness.controller.on_ask_state("failed", None)
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertIsNone(harness.panel.view.hands_free)
        self.assertIsNotNone(harness.panel.view.error)

        rejected = self.make()
        rejected.pipeline.accept_voice = False
        rejected.start()
        rejected.deliver("Next step")
        self.assertEqual(rejected.pipeline.voice_submits[-1][0], "Next step")
        self.assertEqual(rejected.pipeline.typed, [])
        self.assertFalse(rejected.live.active)
        self.assertTrue(rejected.listener.closed)
        self.assertEqual(rejected.panel.view.hands_free_hint, REJECTED_HINT)

        broken = self.make()
        broken.pipeline.voice_error = RuntimeError("busy")
        broken.start()
        broken.deliver("Next step")
        self.assertFalse(broken.live.active)
        self.assertEqual(broken.panel.view.hands_free_hint, REJECTED_HINT)

        task = self.make()
        task.start()
        task.deliver("Next step")
        task.controller.on_ask_state("task", None)
        task.ui.drain()
        self.assertFalse(task.live.active)
        self.assertTrue(task.listener.closed)
        self.assertEqual(task.panel.view.mode, "closed")

        ended = self.make()
        ended.start()
        ended.deliver("Next step")
        ended.controller.on_ask_state("guide_end", None)
        ended.ui.drain()
        self.assertFalse(ended.live.active)
        self.assertTrue(ended.listener.closed)
        self.assertEqual(ended.panel.view.mode, "closed")

    def test_hardware_errors_silence_and_transcription_show_visible_state(self):
        harness = self.make()
        harness.start()
        harness.listener.fail("device")
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertIsNone(harness.panel.view.hands_free)
        self.assertEqual(harness.panel.view.hands_free_hint, MIC_ERROR_HINT)
        self.assertIn("microphone", harness.panel.view.hands_free_hint.lower())

        raising = self.make()
        raising.listener_options["listen_error"] = RuntimeError("no device")
        raising.start()
        self.assertEqual(raising.pipeline.transcribed_paths, [])
        self.assertFalse(raising.live.active)
        self.assertEqual(raising.panel.view.hands_free_hint, MIC_ERROR_HINT)

        factory_fail = Harness()
        self.addCleanup(factory_fail.close)
        factory_fail.controller._guide_listener_factory = mock.Mock(
            side_effect=RuntimeError("no mic")
        )
        factory_fail.open_guide()
        factory_fail.start()
        self.assertFalse(factory_fail.live.active)
        self.assertEqual(factory_fail.panel.view.hands_free_hint, MIC_ERROR_HINT)

        silent = self.make()
        silent.start()
        silent.listener.fail("silence")
        silent.ui.drain()
        self.assertFalse(silent.live.active)
        self.assertTrue(silent.listener.closed)
        self.assertIsNone(silent.panel.view.hands_free_hint)

        heard = self.make()
        heard.start()
        heard.pipeline.transcription = None
        heard.listener.deliver()
        heard.ui.drain()
        self.assertFalse(heard.live.active)
        self.assertEqual(heard.panel.view.hands_free_hint, HEAR_ERROR_HINT)

        unavailable = Harness()
        self.addCleanup(unavailable.close)
        unavailable.open_guide()
        unavailable.pipeline.submit_guide_voice = None
        unavailable.start()
        self.assertFalse(unavailable.live.active)
        self.assertEqual(unavailable.panel.view.hands_free_hint, UNAVAILABLE_HINT)

    def test_focus_change_timeout_and_silence_end_session(self):
        harness = self.make()
        harness.start()
        harness.state["fg"] = 999
        harness.ui.fire_once()
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertIsNone(harness.panel.view.hands_free)
        self.assertEqual(harness.panel.view.hands_free_hint, FOCUS_HINT)

        waiting = self.make(voice=True)
        conversation = waiting.conversation
        waiting.start()
        waiting.deliver("Next step")
        waiting.answer(conversation)
        self.assertEqual(waiting.live.state, "speaking")
        waiting.state["fg"] = 999
        waiting.presenter.speaking = False
        waiting.ui.fire_once()
        waiting.ui.drain()
        self.assertFalse(waiting.live.active)
        self.assertEqual(waiting.listener.captures, 1)
        self.assertTrue(waiting.listener.closed)

        late = self.make()
        late.start()
        late.clock.now = 121.0
        late.ui.fire_once()
        late.ui.drain()
        self.assertFalse(late.live.active)
        self.assertTrue(late.listener.closed)
        self.assertIsNone(late.panel.view.hands_free)
        self.assertEqual(late.panel.view.hands_free_hint, TIMEOUT_HINT)

    def test_non_guide_and_unexpected_answers_never_rearm(self):
        harness = self.make()
        conversation = harness.conversation
        harness.start()
        harness.deliver("Next step")
        plain = AskResult("answer", "Paris is the capital.")
        changed = conversation.after("Next step", plain)
        harness.pipeline.conversation = changed
        harness.controller.on_conversation(changed, plain)
        harness.ui.drain()
        self.assertFalse(harness.live.active)
        self.assertTrue(harness.listener.closed)
        self.assertIsNone(harness.panel.view.hands_free)
        self.assertEqual(harness.listener.captures, 1)

        unexpected = self.make()
        conversation = unexpected.conversation
        result = unexpected.guide_result
        unexpected.start()
        unexpected.controller.on_conversation(conversation, result)
        unexpected.ui.drain()
        self.assertFalse(unexpected.live.active)
        self.assertTrue(unexpected.listener.closed)

        wrong = self.make()
        wrong.start()
        wrong.deliver("Next step")
        wrong.controller.on_ask_state("thinking", "a different question")
        wrong.ui.drain()
        self.assertFalse(wrong.live.active)
        self.assertTrue(wrong.listener.closed)

    def test_hands_free_button_only_for_companion_guide_answer(self):
        plain_harness = Harness()
        self.addCleanup(plain_harness.close)
        plain_harness.open_guide(companion=False)
        plain_harness.start()
        self.assertEqual(plain_harness.listeners, [])
        self.assertEqual(plain_harness.confirm_calls, 0)

        non_guide = Harness()
        self.addCleanup(non_guide.close)
        conversation = AskConversation.companion(HWND)
        result = AskResult("answer", "Just text.")
        conversation = conversation.after("question?", result)
        non_guide.pipeline.conversation = conversation
        non_guide.controller.on_conversation(conversation, result)
        non_guide.ui.drain()
        non_guide.start()
        self.assertEqual(non_guide.listeners, [])
        self.assertEqual(non_guide.confirm_calls, 0)

    def test_on_target_callback_reaches_panel_without_masking_constructor_errors(self):
        import bridge.guide_presenter as guide_presenter

        harness = Harness()
        self.addCleanup(harness.close)
        harness.open_guide()
        controller = passport.AskPanelController(
            harness.ui,
            1.0,
            panel_factory=lambda on_action: FakePanel(on_action, harness.state),
            post=harness.ui.post,
        )
        controller._panel = harness.panel
        captured = {}

        class RecordingPresenter:
            def __init__(self, root, scale, **kwargs):
                captured.update(kwargs)

            def foreground(self):
                return HWND

        with mock.patch.object(guide_presenter, "GuidePresenter", RecordingPresenter):
            presenter = controller._ensure_guide()
        self.assertIsInstance(presenter, RecordingPresenter)
        self.assertIn("on_target", captured)
        captured["on_target"]((1, 2, 3, 4))
        self.assertEqual(harness.panel.avoided, [(1, 2, 3, 4)])

        old = passport.AskPanelController(None, 1.0)
        with mock.patch.object(
            guide_presenter, "GuidePresenter", lambda root, scale: None
        ):
            with self.assertRaises(TypeError):
                old._ensure_guide()


class HandsFreeFooterModelTests(unittest.TestCase):
    def test_reduce_updates_and_clears_footer_fields(self):
        conversation, _result = guide_conversation()
        view = PanelView(mode="compact", conversation=conversation)
        active = reduce(view, ("hands_free", (LISTENING_TEXT, None)))
        self.assertEqual(active.hands_free, LISTENING_TEXT)
        self.assertIsNone(active.hands_free_hint)
        hint = reduce(active, ("hands_free", (None, MIC_ERROR_HINT)))
        self.assertIsNone(hint.hands_free)
        self.assertEqual(hint.hands_free_hint, MIC_ERROR_HINT)
        self.assertIsNone(reduce(hint, ("thinking", "Next step")).hands_free_hint)
        self.assertEqual(
            reduce(active, ("thinking", "Next step")).hands_free, LISTENING_TEXT
        )
        self.assertIsNone(reduce(hint, ("typed_submit", "Next step")).hands_free_hint)
        self.assertIsNone(reduce(hint, ("failed", None)).hands_free_hint)
        self.assertIsNone(reduce(hint, "close").hands_free_hint)
        self.assertIsNone(reduce(view, ("hands_free", ("", ""))).hands_free)
        self.assertIsNone(reduce(PanelView(), ("hands_free", (LISTENING_TEXT, None))).hands_free)


class HandsFreeFooterTkTests(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
        except Exception:
            self.skipTest("tkinter unavailable")
        try:
            self.root = tk.Tk()
        except Exception:
            self.skipTest("no display for tkinter")
        self.root.withdraw()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _panel(self, view):
        actions = []
        panel = AskPanel(
            self.root,
            lambda name, payload: actions.append((name, payload)),
            scale=1.0,
        )
        self.addCleanup(panel.close)
        panel.show(view, activate=False)
        self.root.update()
        return panel, actions

    def _texts(self, panel):
        texts = []

        def walk(widget):
            for child in widget.winfo_children():
                try:
                    kind = child.winfo_class()
                except Exception:
                    continue
                if kind == "Label":
                    texts.append(child.cget("text"))
                elif kind == "Canvas":
                    for item in child.find_all():
                        try:
                            if child.type(item) == "text":
                                texts.append(child.itemcget(item, "text"))
                        except Exception:
                            pass
                walk(child)

        walk(panel._footer)
        return texts

    def _button(self, panel, label):
        for child in panel._footer.winfo_children():
            try:
                if child.winfo_class() != "Canvas":
                    continue
                for item in child.find_all():
                    if child.type(item) == "text" and child.itemcget(item, "text") == label:
                        return child
            except Exception:
                continue
        return None

    def test_footer_button_only_for_companion_guide_and_dispatches_actions(self):
        conversation, _result = guide_conversation(companion=True)
        panel, actions = self._panel(PanelView(mode="compact", conversation=conversation))
        texts = self._texts(panel)
        self.assertIn(HANDS_FREE_TEXT, texts)
        button = self._button(panel, HANDS_FREE_TEXT)
        self.assertIsNotNone(button)
        button.event_generate("<Button-1>", x=5, y=5, when="now")
        self.root.update()
        self.assertEqual(actions, [("hands_free", None)])

        plain_conversation = AskConversation.companion(HWND).after(
            "question?", AskResult("answer", "plain")
        )
        plain_panel, _ = self._panel(
            PanelView(mode="compact", conversation=plain_conversation)
        )
        self.assertNotIn(HANDS_FREE_TEXT, self._texts(plain_panel))

        non_companion, result = guide_conversation(companion=False)
        other_panel, _ = self._panel(
            PanelView(mode="compact", conversation=non_companion)
        )
        self.assertNotIn(HANDS_FREE_TEXT, self._texts(other_panel))

        busy_panel, _ = self._panel(
            PanelView(mode="compact", conversation=conversation, busy=True, pending="q")
        )
        self.assertNotIn(HANDS_FREE_TEXT, self._texts(busy_panel))

    def test_footer_live_states_show_reachable_stop_and_hint_is_visible(self):
        conversation, _result = guide_conversation()
        for status in (LISTENING_TEXT, THINKING_TEXT, SPEAKING_TEXT):
            with self.subTest(status=status):
                panel, actions = self._panel(
                    PanelView(
                        mode="compact",
                        conversation=conversation,
                        hands_free=status,
                    )
                )
                texts = self._texts(panel)
                self.assertIn(status, texts)
                self.assertIn(HANDS_FREE_STOP_TEXT, texts)
                stop = self._button(panel, HANDS_FREE_STOP_TEXT)
                self.assertIsNotNone(stop)
                stop.event_generate("<Button-1>", x=5, y=5, when="now")
                self.root.update()
                self.assertEqual(actions[-1], ("hands_free_stop", None))

        hint_panel, _ = self._panel(
            PanelView(
                mode="compact",
                conversation=conversation,
                hands_free_hint=MIC_ERROR_HINT,
            )
        )
        hint_texts = self._texts(hint_panel)
        self.assertIn(MIC_ERROR_HINT, hint_texts)
        self.assertNotIn(HANDS_FREE_STOP_TEXT, hint_texts)
        self.assertIn(HANDS_FREE_TEXT, hint_texts)


if __name__ == "__main__":
    unittest.main()
