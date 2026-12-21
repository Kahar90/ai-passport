import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from bridge.ask import AskConversation, AskResult
from bridge.direct import DirectPipeline


class GatewayError(Exception):
    pass


class GatewayCancelled(GatewayError):
    cancelled = True


def _install_fake_gateway_module():
    import types

    module = types.ModuleType("bridge.hermes_gateway")
    module.GatewayError = GatewayError
    module.GatewayCancelled = GatewayCancelled
    module.DesktopGateway = FakeGateway
    sys.modules["bridge.hermes_gateway"] = module
    return module


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, frame):
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, text="what is on my screen"):
        self.text = text
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        return self.text


class FakePaster:
    def paste(self, text):
        raise AssertionError("paste must not run for Desktop asks")


class FakeAsker:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.payloads = []

    def ask(self, payload, on_progress=None):
        self.payloads.append(payload)
        if not self.results:
            raise AssertionError("missing fake result")
        return self.results.pop(0)

    def cancel(self):
        pass


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakeSelection:
    def __init__(self, text="", editable=True):
        self.snapshot = SimpleNamespace(text=text, editable=editable)

    def capture(self):
        return self.snapshot

    def replace(self, snapshot, text):
        return True


class FakeGateway:
    def __init__(self, reply="desktop answer", error=None, block=None, ready=True):
        self.reply = reply
        self.error = error
        self.block = block
        self._ready = ready
        self.asks = []
        self.warms = 0
        self.cancels = 0
        self.closes = 0

    def ready(self):
        return self._ready

    def warm(self):
        self.warms += 1

    def ask(self, session_id, text, on_chunk=None, on_state=None):
        self.asks.append((session_id, text))
        if on_state is not None:
            on_state("working")
        if self.block is not None:
            self.block()
        if self.error is not None:
            raise self.error
        if on_chunk is not None:
            on_chunk(self.reply)
        return self.reply

    def cancel(self):
        self.cancels += 1

    def close(self):
        self.closes += 1


class FakeHermesAsker:
    def __init__(self, gateway=None, result=None, error=None, walkthrough=None):
        self.gateway = gateway
        self.result = result
        self.error = error
        self.walkthrough = walkthrough
        self.calls = []
        self.new_chats = []
        self.last_walkthrough = None

    def ask(
        self, target, prompt, *, images=(), allowed=(), on_chunk=None, on_state=None,
        new_chat=False,
    ):
        self.calls.append((target, prompt, tuple(images), tuple(allowed)))
        self.new_chats.append(new_chat)
        self.last_walkthrough = None
        if on_state is not None:
            on_state("working")
        if self.error is not None:
            raise self.error
        if self.result is not None:
            reply = getattr(self.result, "text", "")
        elif self.gateway is not None:
            reply = self.gateway.ask(target, prompt, on_chunk=on_chunk, on_state=on_state)
        else:
            reply = ""
        if self.walkthrough is not None:
            self.last_walkthrough = self.walkthrough
            return AskResult("answer", reply or "walkthrough answer")
        if self.result is not None:
            return self.result
        return AskResult("answer", reply)


_ORIGINAL_GATEWAY_MODULE = sys.modules.get("bridge.hermes_gateway")
_FAKE_GATEWAY_MODULE = None


def setUpModule():
    global _FAKE_GATEWAY_MODULE
    _FAKE_GATEWAY_MODULE = _install_fake_gateway_module()
    unittest.enterModuleContext(mock.patch("bridge.guide_find.warm", lambda: None))
    unittest.enterModuleContext(mock.patch("bridge.guide_find.cool", lambda: None))


def tearDownModule():
    if _ORIGINAL_GATEWAY_MODULE is not None:
        sys.modules["bridge.hermes_gateway"] = _ORIGINAL_GATEWAY_MODULE
    else:
        sys.modules.pop("bridge.hermes_gateway", None)


class FakeController:
    def __init__(self, target="kestrel-123", gateway=None, events=None, asker=None, task=False):
        self.target = target
        self.gateway = gateway
        self.asker = asker
        self.task = task
        self.pipeline = None
        self.companion_events = events if events is not None else []
        self.ask_states = []
        self.target_calls = 0
        self.tasks = []

    def attach_pipeline(self, pipeline):
        self.pipeline = pipeline

    def on_companion_event(self, name, data):
        self.companion_events.append((name, dict(data)))

    def on_ask_state(self, state, question):
        self.ask_states.append((state, question))

    def on_task(self, goal, background):
        self.tasks.append((goal, background))

    def web_enabled(self):
        return False

    def task_enabled(self):
        return self.task

    def resolve_desktop_target(self, snapshot):
        self.target_calls += 1
        return self.target

    def desktop_gateway(self):
        return self.gateway

    def hermes_asker(self):
        if self.asker is not None:
            return self.asker
        if self.gateway is not None:
            return FakeHermesAsker(gateway=self.gateway)
        return None

    def names(self):
        return [name for name, _ in self.companion_events]


class DesktopTalkTests(unittest.TestCase):
    def make(self, controller, *, companion=True, text="", asker=None):
        self.transcriber = FakeTranscriber()
        self.events = []
        self.statuses = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            editor=None,
            asker=asker if asker is not None else object(),
            selection=FakeSelection(),
            companion=companion,
            task_enabled=lambda: getattr(controller, "task", False),
            on_conversation=controller,
        )
        return pipeline

    def run_edit(self, pipeline, snapshot, window=0, desktop_target=None):
        self.assertTrue(
            pipeline.submit_edit(
                [b"\x01"],
                1,
                snapshot,
                lambda token: True,
                window=window,
                desktop_target=desktop_target,
            )
        )
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_enabled_personal_voice_goes_to_desktop(self):
        gateway = FakeGateway("hello from desktop")
        controller = FakeController(gateway=gateway)
        pipeline = self.make(controller)
        self.transcriber.text = "what is the capital of France"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(gateway.asks, [("kestrel-123", "what is the capital of France")])
        self.assertIn(("answered", len("hello from desktop")), self.events)
        self.assertNotIn(("select_text", 0), self.events)
        streams = [d for n, d in controller.companion_events if n == "stream"]
        self.assertTrue(any(d.get("text") == "hello from desktop" for d in streams))

    def test_plain_spoken_question_goes_to_gateway(self):
        gateway = FakeGateway("gateway answer")
        controller = FakeController(gateway=gateway)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        self.transcriber.text = "what is the capital of France"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(gateway.asks, [("kestrel-123", "what is the capital of France")])
        self.assertEqual(len(pipeline._asker.payloads), 0)

    def test_spoken_screen_question_sends_one_image(self):
        from bridge.ask import AskImage

        asker = FakeHermesAsker(result=AskResult("answer", "on screen"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        pipeline._screen_capture_enabled = lambda: True
        pipeline._capture_guide_screen = lambda hwnd: None
        image = AskImage("image/png", b"\x89PNG")
        original = __import__("bridge.direct", fromlist=["capture_window"]).capture_window
        import bridge.direct as direct_module

        direct_module.capture_window = lambda hwnd: image
        self.transcriber.text = "what is on my screen"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            direct_module.capture_window = original
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(len(asker.calls[0][2]), 1)
        self.assertEqual(len(pipeline._asker.payloads), 0)

    def test_plain_spoken_question_sends_no_image(self):
        asker = FakeHermesAsker(result=AskResult("answer", "plain"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        pipeline._screen_capture_enabled = lambda: True
        self.transcriber.text = "what is the capital of France"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(len(asker.calls[0][2]), 0)

    def test_not_ready_gateway_still_targets_hermes_and_warms(self):
        import passport

        gateway = FakeGateway(ready=False)
        controller = passport.AskPanelController()
        controller._desktop_gateway = gateway
        try:
            with mock.patch.object(passport, "hermes_desktop_installed", return_value=True):
                target = controller.resolve_desktop_target(SimpleNamespace(text=""))
        finally:
            controller._desktop_gateway = None
        self.assertEqual(target, "passport-chat")
        self.assertEqual(gateway.warms, 1)

    def test_customer_scope_never_reaches_gateway(self):
        import passport

        gateway = FakeGateway()
        controller = passport.AskPanelController()
        controller._desktop_gateway = gateway
        try:
            with mock.patch.object(passport, "hermes_desktop_installed", return_value=True):
                with mock.patch.object(controller, "active_scope", return_value="customer"):
                    target = controller.resolve_desktop_target(SimpleNamespace(text=""))
        finally:
            controller._desktop_gateway = None
        self.assertIsNone(target)
        self.assertEqual(gateway.asks, [])

    def test_hermes_asker_none_without_hands(self):
        import passport

        gateway = FakeGateway()
        controller = passport.AskPanelController()
        controller._desktop_gateway = gateway
        try:
            with mock.patch.object(passport, "hermes_desktop_installed", return_value=True):
                self.assertIsNone(controller.hermes_asker())
        finally:
            controller._desktop_gateway = None

    def test_hermes_asker_none_without_gateway(self):
        import passport

        controller = passport.AskPanelController(hands=SimpleNamespace())
        with mock.patch.object(passport, "hermes_desktop_installed", return_value=False):
            self.assertIsNone(controller.hermes_asker())

    def test_hermes_asker_with_gateway_and_hands(self):
        import passport
        from bridge.hermes_asker import HermesAsker

        gateway = FakeGateway()
        controller = passport.AskPanelController(hands=SimpleNamespace())
        controller._desktop_gateway = gateway
        try:
            with mock.patch.object(passport, "hermes_desktop_installed", return_value=True):
                asker = controller.hermes_asker()
        finally:
            controller._desktop_gateway = None
        self.assertIsInstance(asker, HermesAsker)

    def test_resolve_target_for_selection_when_ready(self):
        import passport

        gateway = FakeGateway(ready=True)
        controller = passport.AskPanelController()
        controller._desktop_gateway = gateway
        try:
            with mock.patch.object(passport, "hermes_desktop_installed", return_value=True):
                with mock.patch(
                    "bridge.hermes_target.resolve_target", return_value="kestrel-123"
                ):
                    target = controller.resolve_desktop_target(
                        SimpleNamespace(text="selected words")
                    )
        finally:
            controller._desktop_gateway = None
        self.assertEqual(target, "kestrel-123")

    def test_disabled_target_none_uses_quick_asker(self):
        controller = FakeController(target=None, gateway=FakeGateway())
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "legacy")]))
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""), window=55, desktop_target=None)
        finally:
            pipeline.close()
        self.assertEqual(controller.gateway.asks, [])
        self.assertEqual(len(pipeline._asker.payloads), 1)

    def test_spoken_selection_reaches_asker_with_replace(self):
        asker = FakeHermesAsker(result=AskResult("answer", "made shorter"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller)
        self.transcriber.text = "make this shorter"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text="selected words", editable=True),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        target, prompt, images, allowed = asker.calls[0]
        self.assertEqual(target, "kestrel-123")
        self.assertIn("selected words", prompt)
        self.assertIn("replace", allowed)
        self.assertEqual(images, ())

    def test_replace_result_replaces_selection(self):
        asker = FakeHermesAsker(result=AskResult("replace", "new text"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller)
        replaced = []

        class RecordingSelection(FakeSelection):
            def replace(self, snapshot, text):
                replaced.append(text)
                return True

        pipeline._selection = RecordingSelection()
        self.transcriber.text = "make this shorter"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text="selected words", editable=True),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(replaced, ["new text"])
        self.assertIn(("updated", len("new text")), self.events)

    def test_task_result_starts_task(self):
        asker = FakeHermesAsker(result=AskResult("task", "open the file"))
        controller = FakeController(asker=asker, task=True)
        pipeline = self.make(controller)
        self.transcriber.text = "do that on my computer"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(controller.tasks), 1)
        self.assertIn("open the file", controller.tasks[0][0])
        self.assertIn("task", asker.calls[0][3])

    def test_unavailable_asker_falls_back_to_quick_asker(self):
        controller = FakeController(gateway=None)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(pipeline._asker.payloads), 1)
        self.assertIn(("answered", len("quick")), self.events)

    def test_gateway_error_falls_back_to_quick_asker(self):
        asker = FakeHermesAsker(error=GatewayError("offline"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        self.transcriber.text = "what is the capital of France"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(len(pipeline._asker.payloads), 1)
        self.assertIn(("hermes_fallback", 0), self.events)
        self.assertIn(("answered", len("quick")), self.events)

    def test_gateway_cancelled_emits_cancelled_without_quick_asker(self):
        asker = FakeHermesAsker(error=GatewayCancelled("cancelled"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        self.transcriber.text = "what is the capital of France"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertIn(("cancelled", 0), self.events)
        self.assertEqual(len(pipeline._asker.payloads), 0)
        answered = [e for e in self.events if e[0] == "answered"]
        self.assertEqual(answered, [])

    def test_typed_question_with_selection_uses_quick_asker(self):
        asker = FakeHermesAsker(result=AskResult("answer", "from hermes"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        try:
            self.assertTrue(
                pipeline.submit_edit(
                    [b"\x01"],
                    1,
                    SimpleNamespace(text="selected words", editable=True),
                    lambda token: True,
                    window=55,
                    typed_text="make this shorter",
                    desktop_target="kestrel-123",
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 0)
        self.assertEqual(len(pipeline._asker.payloads), 1)

    def test_off_record_scope_has_no_target(self):
        controller = FakeController(target=None)
        pipeline = self.make(controller)
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""), window=55, desktop_target=None)
        finally:
            pipeline.close()
        self.assertEqual(controller.gateway.asks if controller.gateway else [], [])

    def test_cancelled_validator_skips_asker(self):
        asker = FakeHermesAsker(result=AskResult("answer", "x"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller)
        try:
            self.assertTrue(
                pipeline.submit_edit(
                    [b"\x01"],
                    1,
                    SimpleNamespace(text=""),
                    lambda token: False,
                    window=55,
                    desktop_target="kestrel-123",
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 0)
        self.assertIn(("cancelled", 0), self.events)

    def test_missing_target_sentinel_falls_back_to_quick_asker(self):
        gateway = FakeGateway()
        controller = FakeController(target="", gateway=gateway)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "legacy")]))
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""), window=55, desktop_target="")
        finally:
            pipeline.close()
        self.assertEqual(gateway.asks, [])
        self.assertEqual(len(pipeline._asker.payloads), 1)
        self.assertIn(("answered", len("legacy")), self.events)

    def test_guide_request_skips_asker(self):
        asker = FakeHermesAsker(result=AskResult("answer", "from hermes"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "step")]))
        self.transcriber.text = "show me how to add a caption"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 0)

    def test_voice_handoff_skips_asker(self):
        asker = FakeHermesAsker(result=AskResult("answer", "x"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller)
        try:
            pipeline._run_edit_job(
                (b"\x01",),
                1,
                SimpleNamespace(text=""),
                lambda token: True,
                window=55,
                desktop_target="kestrel-123",
                voice=True,
            )
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 0)

    def test_press_edit_flush_routes_to_asker(self):
        from bridge.direct import DirectControl, DirectSink

        asker = FakeHermesAsker(result=AskResult("answer", "pressed answer"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller)
        self.transcriber.text = "what is the capital of France"
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(),
            outbound=SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
            selection=FakeSelection(),
            edit_enabled=lambda: True,
        )
        try:
            self.assertTrue(control.press_edit())
            sink.write(b"\x01")
            sink.flush()
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(asker.calls[0][0], "kestrel-123")
        self.assertIn(("answered", len("pressed answer")), self.events)

    def test_no_duplicate_asker_and_quick(self):
        asker = FakeHermesAsker(result=AskResult("answer", "only once"))
        controller = FakeController(asker=asker)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "quick")]))
        self.transcriber.text = "what is the capital of France"
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(len(pipeline._asker.payloads), 0)
        answered = [e for e in self.events if e[0] == "answered"]
        self.assertEqual(len(answered), 1)

    def test_walkthrough_result_starts_run_guide(self):
        from bridge.ask import AskImage

        asker = FakeHermesAsker(walkthrough="open the menu")
        controller = FakeController(asker=asker)
        pipeline = self.make(
            controller, asker=FakeAsker([AskResult("answer", "click the menu", used_screen=True)])
        )
        captured = {}
        image = AskImage("image/png", b"\x89PNG")

        def fake_augment(instruction, **kwargs):
            captured["goal"] = kwargs.get("goal")
            return instruction

        self.transcriber.text = "help me do this"
        try:
            with mock.patch.object(
                pipeline,
                "_capture_guide_screen",
                return_value=(image, (0, 0, 10, 10), 55),
            ):
                with mock.patch("bridge.direct.list_controls", return_value=()):
                    with mock.patch("bridge.direct.window_title", return_value=""):
                        with mock.patch(
                            "bridge.direct.augment_instruction", side_effect=fake_augment
                        ):
                            self.run_edit(
                                pipeline,
                                SimpleNamespace(text=""),
                                window=55,
                                desktop_target="kestrel-123",
                            )
        finally:
            pipeline.close()
        self.assertEqual(captured.get("goal"), "open the menu")
        self.assertEqual(len(asker.calls), 1)

    def test_controller_working_states_do_not_cancel_gateway(self):
        import passport

        gateway = FakeGateway()
        controller = passport.AskPanelController()
        controller._desktop_gateway = gateway
        try:
            controller.on_ask_state("working", "hello")
            controller.on_ask_state("waiting", "hello")
        finally:
            controller._desktop_gateway = None
        self.assertEqual(gateway.cancels, 0)

    def test_typed_followup_routes_to_asker(self):
        asker = FakeHermesAsker(result=AskResult("answer", "typed answer"))
        controller = FakeController(asker=asker)
        pipeline = self.make(
            controller, asker=FakeAsker([AskResult("answer", "legacy")])
        )
        try:
            self.assertTrue(pipeline.start_companion_conversation(55))
            self.assertTrue(
                pipeline.submit_typed("typed followup", desktop_target="kestrel-123")
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(asker.calls[0][0], "kestrel-123")
        self.assertIn(("answered", len("typed answer")), self.events)
        self.assertEqual(len(pipeline._asker.payloads), 0)
        self.assertTrue(pipeline.conversation.turns[-1].typed)

    def test_conversation_starts_one_chat_and_follow_ups_continue_it(self):
        asker = FakeHermesAsker(result=AskResult("answer", "typed answer"))
        controller = FakeController(asker=asker)
        pipeline = self.make(
            controller, asker=FakeAsker([AskResult("answer", "legacy")])
        )
        try:
            self.assertTrue(pipeline.start_companion_conversation(55))
            for text in ("first question", "follow up"):
                self.assertTrue(
                    pipeline.submit_typed(text, desktop_target="passport-chat")
                )
                self.assertTrue(pipeline.wait_idle(5.0))
            self.assertTrue(pipeline.start_companion_conversation(55))
            self.assertTrue(
                pipeline.submit_typed("new topic", desktop_target="passport-chat")
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(asker.new_chats, [True, False, True])

    def test_controller_submit_passes_desktop_target(self):
        import passport

        controller = passport.AskPanelController()
        calls = []

        class Pipe:
            conversation = AskConversation.companion(55)

            def resolve_desktop_target(self, snapshot):
                return "kestrel-123"

            def submit_typed(self, text, desktop_target=None):
                calls.append((text, desktop_target))
                return True

        controller.attach_pipeline(Pipe())
        with mock.patch.object(passport, "hermes_desktop_installed", return_value=True):
            controller._submit("typed question")
        self.assertEqual(calls, [("typed question", "kestrel-123")])


class DesktopTargetTests(unittest.TestCase):
    def test_resolve_returns_none_without_controller_hook(self):
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            asker=object(),
            on_conversation=SimpleNamespace(),
        )
        try:
            self.assertIsNone(pipeline.resolve_desktop_target(SimpleNamespace(text="")))
        finally:
            pipeline.close()

    def test_resolve_returns_target_from_controller(self):
        controller = FakeController(target="kestrel-123")
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            asker=object(),
            on_conversation=controller,
        )
        try:
            self.assertEqual(
                pipeline.resolve_desktop_target(SimpleNamespace(text="")),
                "kestrel-123",
            )
        finally:
            pipeline.close()

    def test_resolve_swallows_controller_error(self):
        class Boom:
            def resolve_desktop_target(self, snapshot):
                raise RuntimeError("boom")

        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            asker=object(),
            on_conversation=Boom(),
        )
        try:
            self.assertIsNone(pipeline.resolve_desktop_target(SimpleNamespace(text="")))
        finally:
            pipeline.close()


if __name__ == "__main__":
    unittest.main()
