import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import asyncio
import threading
import unittest

from bridge.config import default_name
from bridge.protocol import (
    HELLO_SEQUENCE,
    HELLO_SESSION,
    Packet,
    TYPE_DONE,
    TYPE_END,
    TYPE_HELLO,
    TYPE_START,
    encode_packet,
    hello_packet,
)
from bridge.runner import BridgeRunner
from bridge.session import Receiver


class FakeTransport:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes) if outcomes else []
        self.connects = []
        self.pairs = []
        self.disconnects = 0
        self.on_packet = None
        self.on_disconnect = None

    async def connect(self, address, on_packet, on_disconnect):
        self.connects.append(address)
        self.on_packet = on_packet
        self.on_disconnect = on_disconnect
        outcome = self.outcomes.pop(0) if self.outcomes else 247
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def pair(self, address):
        self.pairs.append(address)

    async def disconnect(self):
        self.disconnects += 1
        self.on_packet = None
        self.on_disconnect = None


class FakeSender:
    def __init__(self, fail=False, errors=0):
        self.fail = fail
        self.errors = errors
        self.failed = False
        self.bound = []
        self.unbinds = 0
        self.packets = []

    def bind(self, loop, transport):
        self.bound.append((loop, transport))
        self.failed = False

    def unbind(self):
        self.unbinds += 1

    def send(self, packet):
        self.packets.append(packet)

    async def writer(self):
        if self.fail:
            self.failed = True
            self.errors = self.errors or 1
            return
        await asyncio.Event().wait()


class FakeAudio:
    def __init__(self):
        self.writes = []
        self.flushes = 0
        self.aborts = 0

    def write(self, payload):
        self.writes.append(payload)

    def flush(self):
        self.flushes += 1

    def abort(self):
        self.aborts += 1


class FakeControl:
    def __init__(self):
        self.presses = 0
        self.releases = 0
        self.aborts = 0
        self.sent = []
        self.forced = 0

    def press(self):
        self.presses += 1

    def release(self):
        self.releases += 1

    def abort(self):
        self.aborts += 1

    def force_release(self):
        self.forced += 1

    def send(self, packet):
        self.sent.append(packet)


class FakeReceiver:
    def __init__(self, fail=False):
        self.fail = fail
        self.feeds = 0
        self.ticks = 0
        self.disconnects = 0

    def feed(self, data, now):
        self.feeds += 1
        if self.fail:
            raise RuntimeError("receiver failure")
        return True

    def tick(self, now):
        self.ticks += 1

    def disconnect(self, now):
        self.disconnects += 1


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def make(self, transport=None, sender=None, receiver=None, control=None, **kwargs):
        self.transport = transport or FakeTransport()
        self.sender = sender or FakeSender()
        self.audio = FakeAudio()
        self.control = control or FakeControl()
        self.receiver = receiver or Receiver(self.audio, self.control)
        self.events = []
        kwargs.setdefault("tick_interval", 0.01)
        return BridgeRunner(
            self.transport,
            "AA:BB:CC:DD:EE:01",
            self.receiver,
            self.control,
            self.sender,
            on_event=lambda name, number: self.events.append((name, number)),
            **kwargs,
        )

    async def wait_for(self, predicate, timeout=2.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail(f"timed out; events={self.events}")
            await asyncio.sleep(0.005)

    def test_constructor_validation(self):
        receiver = Receiver(FakeAudio(), FakeControl())
        sender = FakeSender()
        transport = FakeTransport()
        for address in ("", "   ", None, 5):
            with self.assertRaises(ValueError):
                BridgeRunner(transport, address, receiver, FakeControl(), sender)
        for interval in (0.0, -1.0, 5.1, False, "x"):
            with self.assertRaises(ValueError):
                BridgeRunner(
                    transport, "AA:BB", receiver, FakeControl(), sender, tick_interval=interval
                )
        for size in (0, True, 1.5, "2"):
            with self.assertRaises(ValueError):
                BridgeRunner(
                    transport,
                    "AA:BB",
                    receiver,
                    FakeControl(),
                    sender,
                    notify_queue_size=size,
                )
        for name in ("", "x" * 21, b"x", "é" * 11):
            with self.assertRaises(ValueError):
                BridgeRunner(transport, "AA:BB", receiver, FakeControl(), sender, name=name)
        BridgeRunner(transport, "AA:BB", receiver, FakeControl(), sender, name="é" * 10)

    async def test_stream_session_end_to_end(self):
        runner = self.make()
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)

        def send_all():
            self.transport.on_packet(encode_packet(Packet(TYPE_START, 1, 0)))
            self.transport.on_packet(encode_packet(Packet(TYPE_START, 1, 1) if False else Packet(TYPE_START, 1, 1)))
            self.transport.on_packet(encode_packet(Packet(2, 1, 0, b"\x01")))
            self.transport.on_packet(encode_packet(Packet(2, 1, 1, b"\x02")))
            self.transport.on_packet(encode_packet(Packet(TYPE_END, 1, 2)))

        thread = threading.Thread(target=send_all)
        thread.start()
        thread.join()
        await self.wait_for(lambda: any(p.type == TYPE_DONE for p in self.control.sent))
        self.assertEqual(self.audio.writes, [b"\x01", b"\x02"])
        self.assertEqual(self.audio.flushes, 1)
        self.assertEqual(self.control.presses, 1)
        self.assertEqual(self.control.releases, 1)
        self.assertIn(("connected", 247), self.events)
        self.assertEqual(len(self.sender.bound), 1)
        stop.set()
        await asyncio.wait_for(task, 2.0)
        self.assertEqual(self.sender.unbinds, 1)
        self.assertIn(("disconnected", 0), self.events)
        self.assertGreaterEqual(self.transport.disconnects, 1)

    async def test_invalid_and_oversize_notifications_dropped(self):
        runner = self.make(notify_queue_size=1)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)
        self.transport.on_packet(None)
        self.transport.on_packet(b"x" * 128)
        await self.wait_for(lambda: ("notify_dropped", 2) in self.events)
        stop.set()
        await asyncio.wait_for(task, 2.0)

    async def test_queue_full_notification_dropped(self):
        runner = self.make(notify_queue_size=1, tick_interval=0.05)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)
        payload = encode_packet(Packet(TYPE_START, 9, 0))
        for _ in range(3):
            self.transport.on_packet(payload)
        await self.wait_for(
            lambda: any(name == "notify_dropped" and number >= 1 for name, number in self.events)
        )
        stop.set()
        await asyncio.wait_for(task, 2.0)

    async def test_malformed_packet_event(self):
        runner = self.make()
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)
        self.transport.on_packet(b"\x00")
        await self.wait_for(lambda: ("malformed", 1) in self.events)
        stop.set()
        await asyncio.wait_for(task, 2.0)

    async def test_disconnect_mid_session_releases_and_ends(self):
        runner = self.make()
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)
        self.transport.on_packet(encode_packet(Packet(TYPE_START, 4, 0)))
        await self.wait_for(lambda: self.control.presses == 1)
        old_disconnect = self.transport.on_disconnect
        old_disconnect()
        await asyncio.wait_for(task, 2.0)
        self.assertEqual(len(self.transport.connects), 1)
        self.assertEqual(self.control.aborts, 1)
        self.assertEqual(self.audio.aborts, 1)
        self.assertEqual(self.sender.unbinds, 1)
        self.assertEqual(self.transport.pairs, [])

    async def test_auth_error_emits_not_paired(self):
        transport = FakeTransport(outcomes=[RuntimeError("Insufficient Authentication")])
        runner = self.make(transport=transport)
        stop = asyncio.Event()
        await asyncio.wait_for(runner.run(stop), 2.0)
        self.assertEqual(transport.connects, ["AA:BB:CC:DD:EE:01"])
        self.assertEqual(transport.pairs, [])
        self.assertEqual(transport.disconnects, 1)
        self.assertEqual(self.sender.packets, [])
        self.assertIn(("not_paired", 1), self.events)
        self.assertNotIn("disconnected", [name for name, _ in self.events])
        self.assertNotIn("connect_error", [name for name, _ in self.events])
        self.assertNotIn("paired", [name for name, _ in self.events])

    async def test_hello_sent_once_after_connect(self):
        runner = self.make()
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)
        await self.wait_for(lambda: len(self.sender.packets) == 1)
        packet = self.sender.packets[0]
        self.assertEqual(packet, hello_packet(default_name()))
        self.assertEqual(packet.type, TYPE_HELLO)
        self.assertEqual(packet.session, HELLO_SESSION)
        self.assertEqual(packet.sequence, HELLO_SEQUENCE)
        self.assertNotIn("connect_error", [name for name, _ in self.events])
        stop.set()
        await asyncio.wait_for(task, 2.0)
        self.assertEqual(len(self.sender.packets), 1)

    async def test_custom_name_sent_in_hello(self):
        runner = self.make(name="My PC")
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.sender.packets) == 1)
        self.assertEqual(self.sender.packets[0], hello_packet("My PC"))
        stop.set()
        await asyncio.wait_for(task, 2.0)

    async def test_connect_error_numeric_and_stop(self):
        transport = FakeTransport(outcomes=[OSError(5, "io")])
        self.transport = transport
        self.sender = FakeSender()
        self.audio = FakeAudio()
        self.control = FakeControl()
        self.events = []
        stop = asyncio.Event()

        def on_event(name, number):
            self.events.append((name, number))
            if name == "connect_error":
                stop.set()

        runner = BridgeRunner(
            transport,
            "AA:BB:CC:DD:EE:01",
            Receiver(self.audio, self.control),
            self.control,
            self.sender,
            tick_interval=0.01,
            on_event=on_event,
        )
        task = asyncio.create_task(runner.run(stop))
        await asyncio.wait_for(task, 2.0)
        self.assertIn(("connect_error", 3), self.events)
        self.assertEqual(self.sender.unbinds, 1)

    async def test_sender_failure_emits_send_error(self):
        sender = FakeSender(fail=True, errors=3)
        self.transport = FakeTransport()
        self.sender = sender
        self.audio = FakeAudio()
        self.control = FakeControl()
        self.events = []
        stop = asyncio.Event()

        def on_event(name, number):
            self.events.append((name, number))
            if name == "send_error":
                stop.set()

        runner = BridgeRunner(
            self.transport,
            "AA:BB:CC:DD:EE:01",
            Receiver(self.audio, self.control),
            self.control,
            sender,
            tick_interval=0.01,
            on_event=on_event,
        )
        task = asyncio.create_task(runner.run(stop))
        await asyncio.wait_for(task, 2.0)
        self.assertIn(("send_error", 3), self.events)
        self.assertEqual(sender.unbinds, 1)

    async def test_receiver_error_disconnects_and_releases(self):
        receiver = FakeReceiver(fail=True)
        self.transport = FakeTransport()
        self.sender = FakeSender()
        self.control = FakeControl()
        self.events = []
        stop = asyncio.Event()

        def on_event(name, number):
            self.events.append((name, number))
            if name == "receive_error":
                stop.set()

        runner = BridgeRunner(
            self.transport,
            "AA:BB:CC:DD:EE:01",
            receiver,
            self.control,
            self.sender,
            tick_interval=0.01,
            on_event=on_event,
        )
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(self.transport.connects) == 1)
        self.transport.on_packet(encode_packet(Packet(TYPE_START, 1, 0)))
        await asyncio.wait_for(task, 2.0)
        self.assertIn(("receive_error", 1), self.events)
        self.assertGreaterEqual(receiver.disconnects, 1)
        self.assertGreaterEqual(self.control.forced, 1)

    async def test_stop_event_preset_skips_connect(self):
        runner = self.make()
        stop = asyncio.Event()
        stop.set()
        await asyncio.wait_for(runner.run(stop), 1.0)
        self.assertEqual(self.transport.connects, [])
        self.assertEqual(self.sender.bound, [])


if __name__ == "__main__":
    unittest.main()
