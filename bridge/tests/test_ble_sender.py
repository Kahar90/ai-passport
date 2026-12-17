import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import asyncio
import unittest

from bridge.ble import BleNotConnected, BleSender
from bridge.protocol import Packet, decode_packet, encode_packet, TYPE_AUDIO


class FakeTransport:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send(self, data):
        if self.fail:
            raise RuntimeError("write failed")
        self.sent.append(bytes(data))


class BleSenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_encodes_and_writer_delivers(self):
        loop = asyncio.get_running_loop()
        transport = FakeTransport()
        sender = BleSender()
        sender.bind(loop, transport)
        task = asyncio.create_task(sender.writer())
        packet = Packet(TYPE_AUDIO, 1, 2, b"\xaa\xbb")
        sender.send(packet)
        sender.send(encode_packet(packet))
        for _ in range(100):
            if len(transport.sent) >= 2:
                break
            await asyncio.sleep(0.005)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self.assertEqual(transport.sent, [encode_packet(packet), encode_packet(packet)])
        self.assertEqual(sender.sent, 2)
        self.assertFalse(sender.failed)
        sender.unbind()
        self.assertFalse(sender.attached)

    async def test_send_without_bind_raises(self):
        sender = BleSender()
        with self.assertRaises(BleNotConnected):
            sender.send(Packet(TYPE_AUDIO, 1, 0, b"\x01"))

    async def test_bounded_queue_drops_excess(self):
        loop = asyncio.get_running_loop()
        sender = BleSender(max_queue=1)
        sender.bind(loop, FakeTransport())
        for _ in range(3):
            sender.send(Packet(TYPE_AUDIO, 1, 0, b"\x01"))
        await asyncio.sleep(0.02)
        self.assertEqual(sender.dropped, 2)
        sender.unbind()

    async def test_writer_failure_marks_sender_failed(self):
        loop = asyncio.get_running_loop()
        sender = BleSender()
        sender.bind(loop, FakeTransport(fail=True))
        sender.send(Packet(TYPE_AUDIO, 1, 0, b"\x01"))
        await asyncio.wait_for(sender.writer(), 1.0)
        self.assertTrue(sender.failed)
        self.assertEqual(sender.errors, 1)
        sender.unbind()

    def test_invalid_max_queue(self):
        for value in (0, -1, True, "3"):
            with self.assertRaises(ValueError):
                BleSender(max_queue=value)


if __name__ == "__main__":
    unittest.main()
