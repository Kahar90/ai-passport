import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from unittest import mock

from bridge import ble, cli
from bridge.ble import DeviceInfo
from bridge.protocol import TYPE_DONE
from bridge.runner import BridgeRunner, _connect_reason_code
from bridge.session import Receiver


class FakeTransport:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes) if outcomes else []
        self.connects = []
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
        pass

    async def disconnect(self):
        self.disconnects += 1
        self.on_packet = None
        self.on_disconnect = None


class FakeSender:
    def __init__(self):
        self.failed = False
        self.errors = 0
        self.unbinds = 0
        self.packets = []

    def bind(self, loop, transport):
        self.failed = False

    def unbind(self):
        self.unbinds += 1

    def send(self, packet):
        self.packets.append(packet)

    async def writer(self):
        await asyncio.Event().wait()


class FakeControl:
    def __init__(self):
        self.forced = 0

    def force_release(self):
        self.forced += 1


class FakeAudio:
    def write(self, payload):
        pass

    def flush(self):
        pass

    def abort(self):
        pass


def make_runner(transport, events, **kwargs):
    control = FakeControl()
    kwargs.setdefault("tick_interval", 0.01)
    return BridgeRunner(
        transport,
        "AA:BB:CC:DD:EE:01",
        Receiver(FakeAudio(), control),
        control,
        FakeSender(),
        on_event=lambda name, number: events.append((name, number)),
        **kwargs,
    )


class QuietSearchTests(unittest.IsolatedAsyncioTestCase):
    def _args(self):
        return cli.build_parser().parse_args(["--device", "Passport", "--reconnect-delay", "0"])

    async def test_100_missed_scans_emit_at_most_3_searching(self):
        events = []
        calls = [0]

        async def discover(timeout):
            calls[0] += 1
            if calls[0] > 100:
                return [DeviceInfo("Passport", "11:22:33:44:55:66", -40)]
            raise ble.BleDeviceNotFound("no Passport")

        delays = []

        async def fake_wait(stop, timeout):
            delays.append(timeout)

        with mock.patch.object(cli, "_wait_or_stop", fake_wait):
            result = await cli._search_for_address(
                self._args(),
                asyncio.Event(),
                lambda name, number: events.append((name, number)),
                discover=discover,
            )
        self.assertEqual(result, "11:22:33:44:55:66")
        searching = [e for e in events if e[0] == "searching"]
        self.assertLessEqual(len(searching), 3)
        self.assertEqual(searching[0], ("searching", 1))

    async def test_backoff_delays_follow_0_5_1_2_4_4(self):
        calls = [0]

        async def discover(timeout):
            calls[0] += 1
            if calls[0] > 6:
                return [DeviceInfo("Passport", "11:22:33:44:55:66", -40)]
            raise ble.BleDeviceNotFound("no Passport")

        delays = []

        async def fake_wait(stop, timeout):
            delays.append(timeout)

        with mock.patch.object(cli, "_wait_or_stop", fake_wait):
            await cli._search_for_address(
                self._args(),
                asyncio.Event(),
                lambda name, number: None,
                discover=discover,
            )
        self.assertEqual(delays[:6], [0.5, 1.0, 2.0, 4.0, 4.0, 4.0])

    async def test_backoff_resets_after_device_found(self):
        calls = [0]

        async def discover(timeout):
            calls[0] += 1
            if calls[0] <= 2:
                raise ble.BleDeviceNotFound("no Passport")
            return [DeviceInfo("Passport", "11:22:33:44:55:66", -40)]

        delays = []

        async def fake_wait(stop, timeout):
            delays.append(timeout)

        with mock.patch.object(cli, "_wait_or_stop", fake_wait):
            await cli._search_for_address(
                self._args(),
                asyncio.Event(),
                lambda name, number: None,
                discover=discover,
            )
        self.assertEqual(delays[:2], [0.5, 1.0])

    async def test_known_address_timeout_returns_without_searching(self):
        events = []

        async def discover(timeout):
            raise ble.BleDeviceNotFound("no Passport")

        result = await cli._search_for_address(
            self._args(),
            asyncio.Event(),
            lambda name, number: events.append((name, number)),
            discover=discover,
            known_address="11:22:33:44:55:66",
        )
        self.assertEqual(result, "11:22:33:44:55:66")
        self.assertEqual([e for e in events if e[0] == "searching"], [])


class ConnectEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_connect_emits_no_disconnected(self):
        events = []
        transport = FakeTransport(outcomes=[asyncio.TimeoutError()])
        runner = make_runner(transport, events)
        await asyncio.wait_for(runner.run(asyncio.Event()), 2.0)
        self.assertNotIn("disconnected", [name for name, _ in events])
        self.assertIn(("connect_error", 1), events)

    async def test_real_connection_then_drop_emits_one_disconnected(self):
        events = []
        transport = FakeTransport()
        runner = make_runner(transport, events)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        while not transport.connects:
            if loop.time() > deadline:
                self.fail(f"no connect; events={events}")
            await asyncio.sleep(0.005)
        transport.on_disconnect()
        await asyncio.wait_for(task, 2.0)
        self.assertEqual([e for e in events if e[0] == "disconnected"], [("disconnected", 0)])

    def test_reason_codes_map(self):
        self.assertEqual(_connect_reason_code(asyncio.TimeoutError()), 1)
        self.assertEqual(_connect_reason_code(TimeoutError()), 1)
        self.assertEqual(_connect_reason_code(ble.BleDeviceNotFound("x")), 2)
        self.assertEqual(_connect_reason_code(OSError(5, "io")), 3)
        self.assertEqual(_connect_reason_code(ValueError("x")), 9)


if __name__ == "__main__":
    unittest.main()
