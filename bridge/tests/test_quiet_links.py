import asyncio
import contextlib
import io
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from unittest import mock

from bridge import ble, cli
from bridge import hermes_gateway as hg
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


class FakeSink:
    def write(self, payload):
        pass

    def flush(self):
        pass

    def abort(self):
        pass


class FakeControl:
    def __init__(self):
        self.forced = 0
        self.presses = 0
        self.releases = 0
        self.aborts = 0

    def press(self):
        self.presses += 1

    def release(self):
        self.releases += 1

    def abort(self):
        self.aborts += 1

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
        BleakDeviceNotFoundError = type("BleakDeviceNotFoundError", (Exception,), {})
        self.assertEqual(_connect_reason_code(BleakDeviceNotFoundError("x")), 2)
        self.assertEqual(_connect_reason_code(OSError(5, "io")), 3)
        self.assertEqual(_connect_reason_code(ValueError("x")), 9)

    def test_bleak_timeout_message_maps_to_one(self):
        BleakError = type("BleakError", (Exception,), {})
        self.assertEqual(_connect_reason_code(BleakError("Timeout")), 1)
        self.assertEqual(_connect_reason_code(BleakError("Connection timed out")), 1)


class ConnectErrorDedupTests(unittest.IsolatedAsyncioTestCase):
    async def test_50_repeated_preconnection_failures_log_once(self):
        events = []

        class BleakError(Exception):
            pass

        stop = asyncio.Event()

        class FlakyTransport:
            def __init__(self):
                self.connects = 0

            async def connect(self, address, on_packet, on_disconnect):
                self.connects += 1
                if self.connects >= 50:
                    stop.set()
                raise BleakError("Timeout")

            async def disconnect(self):
                pass

        transport = FlakyTransport()

        async def discover(timeout):
            return [DeviceInfo("Passport", "11:22:33:44:55:66", -40)]

        args = cli.build_parser().parse_args(
            ["--device", "Passport", "--reconnect-delay", "0"]
        )

        def on_event(name, number):
            events.append((name, number))

        async def fake_wait(s, timeout):
            await asyncio.sleep(0)

        with mock.patch.object(cli, "_wait_or_stop", fake_wait), contextlib.redirect_stdout(
            io.StringIO()
        ):
            await asyncio.wait_for(
                cli._run_bridge(
                    args,
                    transport=transport,
                    sender=FakeSender(),
                    on_event=on_event,
                    discover=discover,
                    runtime_factory=lambda a, o: (FakeSink(), FakeControl(), lambda: None),
                    stop_event=stop,
                ),
                10.0,
            )
        self.assertGreaterEqual(transport.connects, 50)
        self.assertEqual([e for e in events if e[0] == "connect_error"], [("connect_error", 1)])

    async def test_bluetooth_off_resets_streak_so_next_error_logs(self):
        events = []
        stop = asyncio.Event()

        class BleakError(Exception):
            pass

        class FlakyTransport:
            def __init__(self):
                self.connects = 0

            async def connect(self, address, on_packet, on_disconnect):
                self.connects += 1
                if self.connects >= 2:
                    stop.set()
                raise BleakError("Timeout")

            async def disconnect(self):
                pass

        transport = FlakyTransport()
        scans = [0]

        async def discover(timeout):
            scans[0] += 1
            if scans[0] == 2:
                raise ble.BleUnavailable("bluetooth off")
            return [DeviceInfo("Passport", "11:22:33:44:55:66", -40)]

        args = cli.build_parser().parse_args(
            ["--device", "Passport", "--reconnect-delay", "0"]
        )

        def on_event(name, number):
            events.append((name, number))

        async def fake_wait(s, timeout):
            await asyncio.sleep(0)

        with mock.patch.object(cli, "_wait_or_stop", fake_wait), contextlib.redirect_stdout(
            io.StringIO()
        ):
            await asyncio.wait_for(
                cli._run_bridge(
                    args,
                    transport=transport,
                    sender=FakeSender(),
                    on_event=on_event,
                    discover=discover,
                    runtime_factory=lambda a, o: (FakeSink(), FakeControl(), lambda: None),
                    stop_event=stop,
                ),
                10.0,
            )
        connect_errors = [e for e in events if e[0] == "connect_error"]
        self.assertEqual(connect_errors, [("connect_error", 1), ("connect_error", 1)])
        self.assertIn(("bluetooth_off", 1), events)


class _QuietWS:
    """A minimal loopback WebSocket: replies to session.resume/submit, or is closed."""

    def __init__(self, closed=False):
        self.subprotocol = "hermes-gateway-v1"
        self.state = "CLOSED" if closed else "OPEN"
        self.closed = closed
        self.sent = []
        self._inbox = []
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def push(self, message):
        with self._cond:
            self._inbox.append(json.dumps(message))
            self._cond.notify_all()

    def send(self, data):
        if self.closed:
            raise ConnectionError("closed")
        message = json.loads(data)
        method = message.get("method")
        req_id = message.get("id")
        with self._lock:
            self.sent.append(message)
        if method == "session.resume":
            self.push(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"session_id": "sess-1", "execution_generation": "gen-1"},
                }
            )
        elif method == "prompt.submit":
            self.push(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"admission_id": "adm-1", "execution_generation": "gen-1"},
                }
            )
            self.push(
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {
                        "type": "message.complete",
                        "session_id": "sess-1",
                        "admission_id": "adm-1",
                        "payload": {"text": "hello"},
                    },
                }
            )

    def recv(self, timeout=None):
        if self.closed:
            raise ConnectionError("closed")
        with self._cond:
            if not self._inbox:
                raise TimeoutError("timed out")
            return self._inbox.pop(0)

    def close(self):
        with self._cond:
            self.closed = True
            self.state = "CLOSED"
            self._cond.notify_all()


class _DropAfterSubmitWS(_QuietWS):
    """Answers the resume, then closes the socket right after the prompt is sent."""

    def send(self, data):
        message = json.loads(data)
        if message.get("method") == "prompt.submit":
            with self._lock:
                self.sent.append(message)
            self.closed = True
            self.state = "CLOSED"
            raise ConnectionError("closed")
        super().send(data)


def _ready_record():
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    profile = os.path.join(local, "hermes")
    return {
        "state": "ready",
        "endpoint": {
            "profile_id": profile,
            "api_origin": "http://127.0.0.1:5050",
            "code_sha": "abc123",
            "runtime_protocol": 1,
        },
        "client_code_sha": "abc123",
        "protocol": "hermes-gateway-v1",
        "protocols": ["hermes-gateway-v1", "hermes-gateway-ticket.tkt"],
        "ticket": "tkt",
        "url": "ws://127.0.0.1:5050/api/ws",
    }


class _Completed:
    def __init__(self, stdout, returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class HermesQuietLinkTests(unittest.TestCase):
    def _patch_discovery(self):
        return mock.patch.object(
            hg.subprocess,
            "run",
            return_value=_Completed(json.dumps(_ready_record())),
        )

    def test_open_passes_no_ping(self):
        ws = _QuietWS()
        calls = []

        def connect(uri, **kwargs):
            calls.append(kwargs)
            return ws

        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", connect
        ):
            client = hg.DesktopGateway()
            try:
                client._open()
            finally:
                client.close()
        self.assertEqual(calls[0]["ping_interval"], None)
        self.assertEqual(calls[0]["ping_timeout"], None)

    def test_closed_connection_reopened_once_and_ask_succeeds(self):
        first = _QuietWS(closed=True)
        second = _QuietWS()
        sockets = [first, second]
        calls = []

        def connect(uri, **kwargs):
            calls.append(uri)
            return sockets.pop(0)

        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", connect
        ):
            client = hg.DesktopGateway()
            try:
                result = client.ask("sess-1", "hi")
            finally:
                client.close()
        self.assertEqual(result, "hello")
        self.assertEqual(len(calls), 2)

    def test_two_closed_connections_raise_gateway_error(self):
        sockets = [_QuietWS(closed=True), _QuietWS(closed=True)]

        def connect(uri, **kwargs):
            return sockets.pop(0)

        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", connect
        ):
            client = hg.DesktopGateway()
            try:
                with self.assertRaises(hg.GatewayError):
                    client.ask("sess-1", "hi")
            finally:
                client.close()

    def test_disconnect_after_submit_raises_with_one_submit(self):
        ws = _DropAfterSubmitWS()
        sockets = [ws]

        def connect(uri, **kwargs):
            return sockets.pop(0)

        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", connect
        ):
            client = hg.DesktopGateway()
            try:
                with self.assertRaises(hg.GatewayError):
                    client.ask("sess-1", "hi")
            finally:
                client.close()
        submits = [m for m in ws.sent if m.get("method") == "prompt.submit"]
        self.assertEqual(len(submits), 1)


if __name__ == "__main__":
    unittest.main()
