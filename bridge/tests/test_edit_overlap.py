import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import asyncio
import struct
import threading
import unittest
from types import SimpleNamespace

from bridge.ask import AskResult
from bridge.direct import (
    DirectControl,
    DirectPipeline,
    DirectSink,
    EditError,
)
from bridge.protocol import (
    DictationStatus,
    Packet,
    TYPE_AUDIO,
    TYPE_CANCEL,
    TYPE_DONE,
    TYPE_EDIT_ENABLE,
    TYPE_EDIT_START,
    TYPE_END,
    TYPE_START,
    TYPE_STATUS,
    encode_packet,
    hello_packet,
    status_packet,
    TASK_STOPPED,
)
from bridge.runner import BridgeRunner
from bridge.session import Receiver


class FakeDecoder:
    def __init__(self, fail=False, chunk=None):
        self.fail = fail
        self.chunk = struct.pack("<h", 1000) if chunk is None else chunk

    def reset(self):
        pass

    def decode(self, payload):
        if self.fail:
            from bridge.audio import AudioError

            raise AudioError("bad frame")
        return self.chunk


class FakeTranscriber:
    def __init__(self, text="make it formal", error=None, block=None):
        self.text = text
        self.error = error
        self.block = block
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        if self.block is not None:
            self.block()
        if self.error is not None:
            raise self.error
        return self.text


class FakeEditAsker:
    """A Hermes-style asker that blocks, fails or answers a replace turn."""

    def __init__(self, result="Hello.", fail_first=False, block_first=None):
        self.result = result
        self.fail_first = fail_first
        self.block_first = block_first
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.last_walkthrough = None

    def ask(self, target, prompt, *, images=(), allowed=(), on_chunk=None,
            on_state=None, new_chat=False, selected="", rewrite=False):
        self.calls.append((target, prompt))
        if len(self.calls) == 1:
            if self.block_first is not None:
                self.block_first.set()
                if not self.release.wait(5.0):
                    raise RuntimeError("edit was not released")
            if self.fail_first:
                raise EditError("Minutes edit failed")
        return AskResult("replace", self.result)

    def cancel(self):
        pass


class EditController:
    """The on_conversation object that serves the fake Hermes asker."""

    def __init__(self, asker=None, target="hermes-target"):
        self._asker = asker
        self._target = target

    def hermes_asker(self):
        return self._asker

    def resolve_desktop_target(self, snapshot=None):
        return self._target

    def web_enabled(self):
        return False

    def task_enabled(self):
        return False

    def on_ask_state(self, state, question=None):
        pass

    def on_companion_event(self, name, data=None):
        pass

    def __call__(self, conversation, result=None):
        pass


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
        self.snapshot = SimpleNamespace(text=text)
        self.captures = 0
        self.replaces = []

    def capture(self):
        self.captures += 1
        return self.snapshot

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        return True


class FakeTransport:
    def __init__(self):
        self.connects = 0
        self.disconnects = 0
        self.on_packet = None
        self.on_disconnect = None

    async def connect(self, address, on_packet, on_disconnect):
        self.connects += 1
        self.on_packet = on_packet
        self.on_disconnect = on_disconnect
        return 247

    async def disconnect(self):
        self.disconnects += 1
        self.on_packet = None
        self.on_disconnect = None


class FakeSender:
    def __init__(self):
        self.packets = []
        self.failed = False
        self.errors = 0
        self.unbinds = 0

    def bind(self, loop, transport):
        pass

    def unbind(self):
        self.unbinds += 1

    def send(self, packet):
        self.packets.append(packet)

    async def writer(self):
        await asyncio.Event().wait()


class OverlapEditTests(unittest.IsolatedAsyncioTestCase):
    async def wait_for(self, predicate, timeout=2.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail("timed out")
            await asyncio.sleep(0.005)

    def build(self, transcriber=None, editor=None):
        self.events = []
        self.statuses = []
        self.selection = FakeSelection()
        self.paster = FakePaster()
        self.transcriber = transcriber or FakeTranscriber()
        self.editor = editor or FakeEditAsker()
        holder = {}

        def record_status(status):
            self.statuses.append(status)
            control = holder.get("control")
            if control is not None:
                control.send_status(status)

        self.pipeline = DirectPipeline(
            FakeDecoder(),
            self.transcriber,
            self.paster,
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=record_status,
            selection=self.selection,
            on_conversation=EditController(self.editor),
        )
        self.sink = DirectSink(self.pipeline)
        self.transport = FakeTransport()
        self.sender = FakeSender()
        self.control = DirectControl(
            self.sink,
            FakeFocus(),
            self.sender,
            pipeline=self.pipeline,
            selection=self.selection,
            edit_enabled=lambda: True,
        )
        holder["control"] = self.control
        self.receiver = Receiver(self.sink, self.control)
        return BridgeRunner(
            self.transport,
            "AA:BB:CC:DD:EE:01",
            self.receiver,
            self.control,
            self.sender,
            tick_interval=0.01,
            on_event=lambda name, number: self.events.append((name, number)),
            edit_enabled=lambda: True,
        )

    def send(self, packet):
        self.transport.on_packet(encode_packet(packet))

    def speak(self, session, frames=5):
        for sequence in range(frames):
            self.send(Packet(TYPE_AUDIO, session, sequence, b"\x01"))
        self.send(Packet(TYPE_END, session, frames))

    async def start_runner(self, runner):
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(runner.run(self.stop))
        await self.wait_for(lambda: self.transport.connects == 1)
        await self.wait_for(lambda: len(self.sender.packets) >= 2)

    async def finish_runner(self):
        self.stop.set()
        await asyncio.wait_for(self.task, 2.0)
        self.pipeline.close()

    async def test_overlap_during_failed_edit_keeps_active_edit_and_retry_works(self):
        editor = FakeEditAsker(fail_first=True)
        editor.block_first = editor.started
        runner = self.build(editor=editor)
        await self.start_runner(runner)
        try:
            self.send(Packet(TYPE_EDIT_START, 20, 0))
            self.send(Packet(TYPE_EDIT_START, 20, 0))
            self.speak(20)
            await self.wait_for(editor.started.is_set)

            # One request may wait. The firmware sends EDIT_START twice for each.
            self.send(Packet(TYPE_EDIT_START, 19, 0))
            self.speak(19)
            await self.wait_for(lambda: self.pipeline.ask_full)
            self.pipeline.drop_next_request()  # as Esc does
            self.send(Packet(TYPE_EDIT_START, 21, 0))
            self.send(Packet(TYPE_EDIT_START, 21, 0))
            await asyncio.sleep(0.05)

            self.assertNotIn("receive_error", [name for name, _ in self.events])
            cancels = [
                p
                for p in self.sender.packets
                if p.type == TYPE_CANCEL and p.session == 21
            ]
            self.assertEqual(len(cancels), 1)
            self.assertEqual(self.selection.captures, 2)

            editor.release.set()
            await self.wait_for(
                lambda: DictationStatus.EDIT_FAILED(0) in self.statuses
            )
            self.assertTrue(self.pipeline.wait_idle(2.0))
            self.assertEqual(len(editor.calls), 1)
            self.assertEqual(self.selection.replaces, [])
            self.assertEqual(self.paster.texts, [])
            self.assertIsNone(self.pipeline.last_edit_result)
            self.assertEqual(
                self.statuses,
                [DictationStatus.EDITING, DictationStatus.EDIT_FAILED(0)],
            )
            status_packets = [p for p in self.sender.packets if p.type == TYPE_STATUS]
            # The Passport shows the newest request, so it hears no more of this one.
            self.assertEqual(
                [(p.session, p.sequence) for p in status_packets],
                [(20, DictationStatus.EDITING.sequence)],
            )

            # Retry edit with a fresh session after the failure.
            self.send(Packet(TYPE_EDIT_START, 22, 0))
            self.send(Packet(TYPE_EDIT_START, 22, 0))
            self.speak(22)
            await self.wait_for(
                lambda: DictationStatus.UPDATED(len("Hello.")) in self.statuses
            )
            self.assertTrue(self.pipeline.wait_idle(2.0))
            self.assertEqual(self.selection.replaces, [(self.selection.snapshot, "Hello.")])
            self.assertEqual(self.pipeline.last_edit_result, "Hello.")
            self.assertEqual(self.paster.texts, [])
            updated = [
                p
                for p in self.sender.packets
                if p.type == TYPE_STATUS
                and p.session == 22
                and p.sequence == DictationStatus.UPDATED(len("Hello.")).sequence
            ]
            self.assertEqual(len(updated), 1)
            self.assertNotIn("receive_error", [name for name, _ in self.events])
        finally:
            await self.finish_runner()

    async def test_overlap_during_successful_edit_keeps_result_and_status(self):
        editor = FakeEditAsker(result="Edited.")
        editor.block_first = editor.started
        runner = self.build(editor=editor)
        await self.start_runner(runner)
        try:
            self.send(Packet(TYPE_EDIT_START, 25, 0))
            self.send(Packet(TYPE_EDIT_START, 25, 0))
            self.speak(25)
            await self.wait_for(editor.started.is_set)

            # The next one is cancelled while it is recorded.
            self.send(Packet(TYPE_EDIT_START, 26, 0))
            self.send(Packet(TYPE_EDIT_START, 26, 0))
            self.send(Packet(TYPE_AUDIO, 26, 0, b"\x01"))
            self.send(Packet(TYPE_CANCEL, 26, 0))
            await self.wait_for(lambda: self.control.aborts == 1)

            self.assertNotIn("receive_error", [name for name, _ in self.events])
            cancels = [
                p
                for p in self.sender.packets
                if p.type == TYPE_CANCEL and p.session == 26
            ]
            self.assertEqual(cancels, [])

            editor.release.set()
            await self.wait_for(
                lambda: DictationStatus.UPDATED(len("Edited.")) in self.statuses
            )
            self.assertTrue(self.pipeline.wait_idle(2.0))
            self.assertEqual(
                self.selection.replaces,
                [(self.selection.snapshot, "Edited.")],
            )
            status_packets = [p for p in self.sender.packets if p.type == TYPE_STATUS]
            self.assertEqual(
                [(p.session, p.sequence) for p in status_packets],
                [(25, DictationStatus.EDITING.sequence)],
            )
            self.assertEqual(self.paster.texts, [])
        finally:
            await self.finish_runner()

    async def test_a_request_spoken_ahead_runs_after_the_first(self):
        editor = FakeEditAsker(result="Edited.")
        editor.block_first = editor.started
        runner = self.build(editor=editor)
        await self.start_runner(runner)
        try:
            self.send(Packet(TYPE_EDIT_START, 27, 0))
            self.speak(27)
            await self.wait_for(editor.started.is_set)
            self.assertFalse(self.pipeline.request_in_line)
            self.send(Packet(TYPE_EDIT_START, 28, 0))
            self.speak(28)
            await self.wait_for(lambda: self.pipeline.ask_full)
            self.assertTrue(self.pipeline.request_in_line)
            self.assertEqual(len(editor.calls), 1)

            editor.release.set()
            await self.wait_for(lambda: len(self.selection.replaces) == 2)
            self.assertTrue(self.pipeline.wait_idle(2.0))
            self.assertFalse(self.pipeline.ask_busy or self.pipeline.request_in_line)
            self.assertEqual(len(editor.calls), 2)
            # The Passport hears about the newest request only.
            done = DictationStatus.UPDATED(len("Edited.")).sequence
            sent = [p for p in self.sender.packets if p.type == TYPE_STATUS]
            self.assertEqual([p.session for p in sent if p.sequence == done], [28])
        finally:
            await self.finish_runner()

    async def test_dictations_spoken_ahead_are_typed_in_order(self):
        started = threading.Event()
        release = threading.Event()
        texts = iter(["first result", "second one"])
        transcriber = FakeTranscriber()

        def transcribe(path):
            text = next(texts)
            if text == "first result":
                started.set()
                release.wait(5.0)
            return text

        transcriber.transcribe = transcribe
        runner = self.build(transcriber=transcriber)
        await self.start_runner(runner)
        try:
            self.send(Packet(TYPE_START, 30, 0))
            self.speak(30)
            await self.wait_for(started.is_set)

            self.send(Packet(TYPE_START, 31, 0))
            self.send(Packet(TYPE_START, 31, 0))
            self.speak(31)
            await self.wait_for(lambda: any(
                p.type == TYPE_DONE and p.session == 31 for p in self.sender.packets))
            self.assertFalse([p for p in self.sender.packets if p.type == TYPE_CANCEL])

            # A third one that the user drops must not touch the two before it.
            stopped = []
            self.pipeline.cancel_fast = lambda: stopped.append(True)
            self.send(Packet(TYPE_START, 32, 0))
            self.send(Packet(TYPE_AUDIO, 32, 0, b"\x01"))
            self.send(Packet(TYPE_CANCEL, 32, 0))
            await self.wait_for(lambda: self.control.aborts == 1)
            self.assertEqual(stopped, [])

            release.set()
            await self.wait_for(lambda: self.paster.texts == ["first result", "second one"])
            self.assertTrue(self.pipeline.wait_idle(2.0))
        finally:
            await self.finish_runner()

    async def test_the_passport_only_hears_about_the_newest_dictation(self):
        started = threading.Event()
        release = threading.Event()
        texts = iter(["first result", "second one"])
        transcriber = FakeTranscriber()

        def transcribe(path):
            text = next(texts)
            if text == "first result":
                started.set()
                release.wait(5.0)
            return text

        transcriber.transcribe = transcribe
        runner = self.build(transcriber=transcriber)
        await self.start_runner(runner)
        try:
            for session in (30, 31):
                self.send(Packet(TYPE_START, session, 0))
                self.speak(session)
                await self.wait_for(started.is_set)
            await self.wait_for(lambda: any(
                p.type == TYPE_DONE and p.session == 31 for p in self.sender.packets))
            release.set()
            await self.wait_for(lambda: len(self.paster.texts) == 2)
            self.assertTrue(self.pipeline.wait_idle(2.0))
            sent = [p for p in self.sender.packets if p.type == TYPE_STATUS]
            self.assertEqual(sent, [
                status_packet(30, DictationStatus.TRANSCRIBING),
                status_packet(31, DictationStatus.TRANSCRIBING),
                status_packet(31, DictationStatus.TYPED(len("second one"))),
            ])
        finally:
            await self.finish_runner()


class OverlapRunnerDefenseTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlap_exception_does_not_invalidate_or_disconnect(self):
        class Overlap(Exception):
            overlap = True

        class ReceiverStub:
            def __init__(self):
                self.disconnects = 0

            def feed(self, data, now):
                raise Overlap("busy")

            def tick(self, now):
                pass

            def disconnect(self, now):
                self.disconnects += 1

        class Control:
            def __init__(self):
                self.forced = 0

            def force_release(self):
                self.forced += 1

        events = []
        stop = asyncio.Event()
        receiver = ReceiverStub()
        control = Control()
        transport = FakeTransport()
        sender = FakeSender()

        def on_event(name, number):
            events.append((name, number))

        runner = BridgeRunner(
            transport,
            "AA:BB:CC:DD:EE:01",
            receiver,
            control,
            sender,
            tick_interval=0.01,
            on_event=on_event,
        )
        task = asyncio.create_task(runner.run(stop))
        deadline = asyncio.get_running_loop().time() + 2.0
        while transport.on_packet is None:
            if asyncio.get_running_loop().time() > deadline:
                self.fail("not connected")
            await asyncio.sleep(0.005)
        transport.on_packet(encode_packet(Packet(TYPE_START, 1, 0)))
        deadline = asyncio.get_running_loop().time() + 2.0
        while not any(name == "overlap_skipped" for name, _ in events):
            if asyncio.get_running_loop().time() > deadline:
                self.fail("timed out")
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.03)
        self.assertIn(("overlap_skipped", 1), events)
        self.assertNotIn("receive_error", [name for name, _ in events])
        self.assertEqual(receiver.disconnects, 0)
        self.assertEqual(control.forced, 0)
        stop.set()
        await asyncio.wait_for(task, 2.0)

    async def test_receive_error_reports_privacy_safe_type_code(self):
        class ReceiverStub:
            def feed(self, data, now):
                raise RuntimeError("private text must not be logged")

            def tick(self, now):
                pass

            def disconnect(self, now):
                pass

        class Control:
            def force_release(self):
                pass

        events = []
        stop = asyncio.Event()
        runner = BridgeRunner(
            FakeTransport(),
            "AA:BB:CC:DD:EE:01",
            ReceiverStub(),
            Control(),
            FakeSender(),
            tick_interval=0.01,
            on_event=lambda name, number: events.append((name, number)),
        )
        task = asyncio.create_task(runner.run(stop))
        await asyncio.sleep(0.05)
        transport = runner._transport
        self.assertIsNotNone(transport.on_packet)
        transport.on_packet(encode_packet(Packet(TYPE_START, 1, 0)))
        deadline = asyncio.get_running_loop().time() + 2.0
        while not any(name == "receive_error" for name, _ in events):
            if asyncio.get_running_loop().time() > deadline:
                self.fail("timed out")
            await asyncio.sleep(0.005)
        self.assertIn(("receive_error", 1), events)
        self.assertIn(("receive_error_type", 1), events)
        stop.set()
        await asyncio.wait_for(task, 2.0)


class CancellationStatusTests(unittest.TestCase):
    def make(self, transcriber=None, editor=None, selection=None):
        self.events = []
        self.statuses = []
        self.paster = FakePaster()
        self.selection = selection or FakeSelection()
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber(),
            self.paster,
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            selection=self.selection,
            on_conversation=EditController(editor or FakeEditAsker()),
        )
        return pipeline

    def test_cancelled_empty_transcription_emits_no_status_or_paste(self):
        valid = [True]

        def transcribe(path):
            valid[0] = False
            return ""

        pipeline = self.make(
            transcriber=SimpleNamespace(
                transcribe=transcribe,
            )
        )
        try:
            self.assertTrue(
                pipeline.submit([b"\x01"], 1, 7, validator=lambda token: valid[0])
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(self.statuses, [DictationStatus.TRANSCRIBING])
        self.assertEqual(self.paster.texts, [])
        self.assertIn(("cancelled", 0), self.events)
        self.assertNotIn("empty_text", [name for name, _ in self.events])

    def test_cancelled_failed_transcription_emits_no_failed_status(self):
        valid = [True]

        class FailingTranscriber:
            def transcribe(self, path):
                valid[0] = False
                raise RuntimeError("no")

        pipeline = self.make(transcriber=FailingTranscriber())
        try:
            self.assertTrue(
                pipeline.submit([b"\x01"], 1, 7, validator=lambda token: valid[0])
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(self.statuses, [DictationStatus.TRANSCRIBING])
        self.assertEqual(self.paster.texts, [])
        self.assertIn(("cancelled", 0), self.events)
        self.assertNotIn("transcribe_error", [name for name, _ in self.events])

    def test_cancelled_failing_edit_emits_no_edit_failed_status(self):
        valid = [True]

        class CancellingAsker:
            def ask(self, target, prompt, **kwargs):
                valid[0] = False
                raise EditError("Minutes edit failed")

            def cancel(self):
                pass

        pipeline = self.make(editor=CancellingAsker())
        try:
            self.assertTrue(
                pipeline.submit_edit(
                    [b"\x01"],
                    1,
                    self.selection.snapshot,
                    validator=lambda token: valid[0],
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(self.statuses, [DictationStatus.EDITING])
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.paster.texts, [])
        self.assertIn(("cancelled", 0), self.events)
        self.assertNotIn("edit_failed", [name for name, _ in self.events])

    def test_overlap_rejection_sends_single_cancel_and_ignores_duplicate_start(self):
        class Outbound:
            def __init__(self):
                self.sent = []

            def send(self, packet):
                self.sent.append(packet)

        outbound = Outbound()
        sink = DirectSink(
            DirectPipeline(
                FakeDecoder(), FakeTranscriber(), FakePaster(), FakeFocus()
            )
        )
        control = DirectControl(
            sink,
            FakeFocus(),
            outbound,
            selection=FakeSelection(),
        )
        # A previous dictation owns the pipeline; new START must be rejected
        # without raising into the runner.
        control._pipeline = SimpleNamespace(busy=True)
        receiver = Receiver(sink, control)
        receiver.feed(encode_packet(Packet(TYPE_START, 40, 0)), 1.0)
        receiver.feed(encode_packet(Packet(TYPE_START, 40, 0)), 1.01)
        self.assertFalse(receiver.is_active)
        self.assertEqual(
            outbound.sent,
            [Packet(TYPE_CANCEL, 40, 0)],
        )

    def test_up_press_during_a_task_stops_it_and_tells_the_device(self):
        class Outbound:
            def __init__(self):
                self.sent = []

            def send(self, packet):
                self.sent.append(packet)

        class Conversation:
            def __init__(self):
                self.active = True

            def task_active(self):
                return self.active

            def stop_task(self):
                self.active = False

        conversation = Conversation()
        outbound = Outbound()
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            on_conversation=conversation,
            task_enabled=lambda: True,
        )
        sink = DirectSink(pipeline)
        control = DirectControl(sink, FakeFocus(), outbound, pipeline=pipeline)
        receiver = Receiver(sink, control)
        try:
            receiver.feed(encode_packet(Packet(TYPE_START, 41, 0)), 1.0)
            receiver.feed(encode_packet(Packet(TYPE_START, 41, 0)), 1.01)
        finally:
            pipeline.close()
        self.assertFalse(conversation.active)
        self.assertFalse(receiver.is_active)
        self.assertEqual(
            outbound.sent,
            [
                Packet(TYPE_CANCEL, 41, 0),
                status_packet(41, DictationStatus.TASK_ENDED(TASK_STOPPED)),
            ],
        )


if __name__ == "__main__":
    unittest.main()
