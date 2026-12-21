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


def _install_fake_gateway_module():
    import types

    module = types.ModuleType("bridge.hermes_gateway")
    module.GatewayError = GatewayError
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
    def __init__(self, reply="desktop answer", error=None, block=None):
        self.reply = reply
        self.error = error
        self.block = block
        self.asks = []
        self.warms = 0
        self.cancels = 0
        self.closes = 0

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


_ORIGINAL_GATEWAY_MODULE = sys.modules.get("bridge.hermes_gateway")
_FAKE_GATEWAY_MODULE = None


def setUpModule():
    global _FAKE_GATEWAY_MODULE
    _FAKE_GATEWAY_MODULE = _install_fake_gateway_module()


def tearDownModule():
    if _ORIGINAL_GATEWAY_MODULE is not None:
        sys.modules["bridge.hermes_gateway"] = _ORIGINAL_GATEWAY_MODULE
    else:
        sys.modules.pop("bridge.hermes_gateway", None)


class FakeController:
    def __init__(self, target="kestrel-123", gateway=None, events=None):
        self.target = target
        self.gateway = gateway
        self.pipeline = None
        self.companion_events = events if events is not None else []
        self.ask_states = []
        self.target_calls = 0

    def attach_pipeline(self, pipeline):
        self.pipeline = pipeline

    def on_companion_event(self, name, data):
        self.companion_events.append((name, dict(data)))

    def on_ask_state(self, state, question):
        self.ask_states.append((state, question))

    def web_enabled(self):
        return False

    def resolve_desktop_target(self, snapshot):
        self.target_calls += 1
        return self.target

    def desktop_gateway(self):
        return self.gateway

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
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(gateway.asks, [("kestrel-123", "what is on my screen")])
        self.assertIn(("answered", len("hello from desktop")), self.events)
        self.assertNotIn(("select_text", 0), self.events)
        transcripts = [d for n, d in controller.companion_events if n == "transcript"]
        self.assertTrue(any(d.get("text") == "hello from desktop" for d in transcripts))

    def test_disabled_target_none_uses_legacy_ask(self):
        controller = FakeController(target=None, gateway=FakeGateway())
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "legacy")]))
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""), window=55, desktop_target=None)
        finally:
            pipeline.close()
        self.assertEqual(controller.gateway.asks, [])
        self.assertEqual(len(pipeline._asker.payloads), 1)

    def test_selection_skips_desktop(self):
        gateway = FakeGateway()
        controller = FakeController(gateway=gateway)
        pipeline = self.make(controller)
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text="selected words"),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(gateway.asks, [])

    def test_unavailable_gateway_shows_actionable_error(self):
        controller = FakeController(gateway=None)
        pipeline = self.make(controller)
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertIn(("answered", len(
            "I couldn't reach Hermes Desktop. Open the app and try again."
        )), self.events)

    def test_gateway_error_shows_actionable_error(self):
        gateway = FakeGateway(error=GatewayError("offline"))
        controller = FakeController(gateway=gateway)
        pipeline = self.make(controller)
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(gateway.asks), 1)
        self.assertIn(("answered", len(
            "I couldn't reach Hermes Desktop. Open the app and try again."
        )), self.events)

    def test_no_duplicate_desktop_and_legacy(self):
        gateway = FakeGateway("only once")
        controller = FakeController(gateway=gateway)
        pipeline = self.make(controller)
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text=""),
                window=55,
                desktop_target="kestrel-123",
            )
        finally:
            pipeline.close()
        self.assertEqual(len(gateway.asks), 1)
        answered = [e for e in self.events if e[0] == "answered"]
        self.assertEqual(len(answered), 1)

    def test_off_record_scope_has_no_target(self):
        controller = FakeController(target=None)
        pipeline = self.make(controller)
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""), window=55, desktop_target=None)
        finally:
            pipeline.close()
        self.assertEqual(controller.gateway.asks if controller.gateway else [], [])

    def test_cancelled_validator_skips_desktop(self):
        gateway = FakeGateway()
        controller = FakeController(gateway=gateway)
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
        self.assertEqual(gateway.asks, [])
        self.assertIn(("cancelled", 0), self.events)

    def test_missing_target_sentinel_shows_error_not_legacy(self):
        gateway = FakeGateway()
        controller = FakeController(target="", gateway=gateway)
        pipeline = self.make(controller, asker=FakeAsker([AskResult("answer", "legacy")]))
        try:
            self.run_edit(pipeline, SimpleNamespace(text=""), window=55, desktop_target="")
        finally:
            pipeline.close()
        self.assertEqual(gateway.asks, [])
        self.assertEqual(len(pipeline._asker.payloads), 0)
        self.assertIn(("answered", len(
            "I couldn't reach Hermes Desktop. Open the app and try again."
        )), self.events)

    def test_guide_request_skips_desktop(self):
        gateway = FakeGateway()
        controller = FakeController(gateway=gateway)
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
        self.assertEqual(gateway.asks, [])

    def test_voice_handoff_skips_desktop(self):
        gateway = FakeGateway()
        controller = FakeController(gateway=gateway)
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
        self.assertEqual(gateway.asks, [])

    def test_press_edit_flush_routes_to_desktop(self):
        from bridge.direct import DirectControl, DirectSink

        gateway = FakeGateway("pressed answer")
        controller = FakeController(gateway=gateway)
        pipeline = self.make(controller)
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
        self.assertEqual(gateway.asks, [("kestrel-123", "what is on my screen")])
        self.assertIn(("answered", len("pressed answer")), self.events)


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
