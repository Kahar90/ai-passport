import asyncio
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from types import SimpleNamespace
from unittest import mock

from bridge import ble, cli
from bridge.ble import DeviceInfo, PassportAdvertisement
from bridge.config import default_name
from bridge.protocol import (
    DictationStatus,
    Packet,
    TYPE_DONE,
    hello_packet,
    status_packet,
)


class FakeDecoder:
    def __init__(self, available=True, chunk=b"\x01\x00" * 960):
        self.available = available
        self.chunk = chunk
        self.calls = 0

    def reset(self):
        pass

    def decode(self, payload):
        self.calls += 1
        return self.chunk


class FakeKeySink:
    def __init__(self):
        self.down_vks = []
        self.events = []

    def down(self, vk):
        self.down_vks.append(vk)
        self.events.append(("down", vk))

    def up(self, vk):
        if vk in self.down_vks:
            self.down_vks.remove(vk)
        self.events.append(("up", vk))

    def release_tracked(self):
        for vk in list(reversed(self.down_vks)):
            self.up(vk)
        return []


def run_captured(func, *args, **kwargs):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = func(*args, **kwargs)
    return result, buffer.getvalue()


class ParserTests(unittest.TestCase):
    def test_defaults(self):
        args = cli.build_parser().parse_args([])
        self.assertEqual(args.mode, "cable")
        self.assertEqual(args.key, "f8")
        self.assertEqual(args.gain, 0.0)
        self.assertEqual(args.limit, 0.95)
        self.assertEqual(args.timeout, 30.0)
        self.assertEqual(args.reconnect_delay, 0.5)
        self.assertEqual(args.name, default_name())
        self.assertIsNone(args.device)
        self.assertFalse(args.self_test)

    def test_options(self):
        args = cli.build_parser().parse_args(
            [
                "--mode",
                "direct",
                "--name",
                "My PC",
                "--device",
                "AA:BB:CC:DD:EE:FF",
                "--key",
                "ctrl_left+space",
                "--gain",
                "-3",
                "--limit",
                "0.5",
                "--timeout",
                "12",
                "--reconnect-delay",
                "0.1",
                "--scan-timeout",
                "2",
                "--minutes-exe",
                "C:/Minutes/Minutes.exe",
                "--audio-device",
                "3",
            ]
        )
        self.assertEqual(args.mode, "direct")
        self.assertEqual(args.name, "My PC")
        self.assertEqual(args.device, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(args.key, "ctrl_left+space")
        self.assertEqual(args.gain, -3.0)
        self.assertEqual(args.limit, 0.5)
        self.assertEqual(args.timeout, 12.0)
        self.assertEqual(args.reconnect_delay, 0.1)
        self.assertEqual(args.scan_timeout, 2.0)
        self.assertEqual(args.minutes_exe, "C:/Minutes/Minutes.exe")
        self.assertEqual(args.audio_device, "3")

    def test_help_and_version_exit_zero(self):
        code, out = run_captured(cli.main, ["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--self-test", out)
        code, out = run_captured(cli.main, ["--version"])
        self.assertEqual(code, 0)
        self.assertIn("bridge", out)


class SelfTestCliTests(unittest.TestCase):
    def test_self_test_passes_with_fake_decoder(self):
        decoder = FakeDecoder()
        sink = FakeKeySink()
        code, out = run_captured(
            cli.main,
            ["--self-test"],
            deps={"decoder": decoder, "key_sink": sink},
        )
        self.assertEqual(code, 0, out)
        self.assertIn("self_test 1", out)
        self.assertIn("frames 3", out)
        self.assertIn("done_sent 1", out)
        self.assertEqual(decoder.calls, 3)
        self.assertEqual(sink.down_vks, [])

    def test_self_test_missing_decoder(self):
        code, out = run_captured(
            cli.main,
            ["--self-test"],
            deps={"decoder": FakeDecoder(available=False)},
        )
        self.assertEqual(code, 2)
        self.assertIn("decoder_unavailable 1", out)

    def test_self_test_rejects_enter_key(self):
        code, out = run_captured(
            cli.main,
            ["--self-test", "--key", "enter"],
            deps={"decoder": FakeDecoder()},
        )
        self.assertEqual(code, 2)
        self.assertIn("self_test 0", out)
        self.assertIn("config_error", out)


class DiagnoseCliTests(unittest.TestCase):
    def test_diagnose_success(self):
        code, out = run_captured(
            cli.main,
            ["--diagnose"],
            deps={
                "decoder_factory": lambda: FakeDecoder(),
                "cable_probe": lambda _device: True,
                "bleak_probe": lambda: True,
            },
        )
        self.assertEqual(code, 0, out)
        self.assertIn("diagnose key 1", out)
        self.assertIn("diagnose decoder 1", out)
        self.assertIn("diagnose bleak 1", out)
        self.assertIn("diagnose cable_input 1", out)
        self.assertIn("diagnose failed 0", out)

    def test_diagnose_counts_failures(self):
        code, out = run_captured(
            cli.main,
            ["--diagnose", "--mode", "direct"],
            deps={
                "decoder_factory": lambda: FakeDecoder(available=False),
                "minutes_probe": lambda _exe: False,
                "bleak_probe": lambda: True,
            },
        )
        self.assertEqual(code, 1)
        self.assertIn("diagnose decoder 0", out)
        self.assertIn("diagnose minutes_exe 0", out)
        self.assertIn("diagnose failed 2", out)


class FakeTransport:
    def __init__(self, outcomes=None):
        self.connects = 0
        self.disconnects = 0
        self.outcomes = list(outcomes or [])
        self.on_packet = None
        self.on_disconnect = None

    async def connect(self, address, on_packet, on_disconnect):
        self.connects += 1
        self.on_packet = on_packet
        self.on_disconnect = on_disconnect
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return 131

    async def pair(self, address):
        raise AssertionError("pairing not expected")

    async def send(self, data):
        pass

    async def disconnect(self):
        self.disconnects += 1


class FakeSender:
    def __init__(self):
        self.failed = False
        self.errors = 0
        self.sent = 0
        self.bound = 0
        self.unbinds = 0
        self.packets = []

    def bind(self, loop, transport):
        self.bound += 1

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
        self.presses = 0
        self.releases = 0
        self.aborts = 0
        self.sent = []

    def press(self):
        self.presses += 1

    def release(self):
        self.releases += 1

    def abort(self):
        self.aborts += 1

    def force_release(self):
        pass

    def send(self, packet):
        self.sent.append(packet)


class FakeDirectTranscriber:
    def transcribe(self, path):
        return "hello"


class FakeDirectPaster:
    def paste(self, text):
        pass


class FakeDirectFocus:
    def current(self):
        return 7


class RuntimeTests(unittest.TestCase):
    def test_resolve_address_passthrough_and_name(self):
        args = cli.build_parser().parse_args(["--device", "aa:bb:cc:dd:ee:ff"])
        self.assertEqual(
            asyncio.run(cli._resolve_address(args)), "aa:bb:cc:dd:ee:ff"
        )

        async def discover(timeout):
            return [DeviceInfo(name="Passport", address="11:22:33:44:55:66", rssi=-40)]

        args = cli.build_parser().parse_args(["--device", "Passport"])
        resolved = asyncio.run(cli._resolve_address(args, discover=discover))
        self.assertEqual(resolved, "11:22:33:44:55:66")

    def test_resolve_address_requires_device(self):
        args = cli.build_parser().parse_args([])
        with self.assertRaises(ValueError):
            asyncio.run(cli._resolve_address(args))

    def test_list_devices_numeric_output(self):
        async def discover(timeout):
            return [DeviceInfo(name="Passport", address="11:22:33:44:55:66", rssi=-40)]

        code, out = run_captured(
            cli.main, ["--list"], deps={"discover": discover}
        )
        self.assertEqual(code, 0, out)
        self.assertIn("device 0 rssi -40 11:22:33:44:55:66", out)
        self.assertIn("devices 1", out)

    def test_run_bridge_connects_and_stops_on_event(self):
        transport = FakeTransport()
        sender = FakeSender()
        control = FakeControl()
        closed = []

        def factory(args, outbound):
            return FakeSink(), control, lambda: closed.append(True)

        args = cli.build_parser().parse_args(["--device", "AA:BB:CC:DD:EE:FF"])
        stop = asyncio.Event()

        def on_event(name, number):
            if name == "connected":
                stop.set()

        code, out = run_captured(
            lambda: asyncio.run(
                cli._run_bridge(
                    args,
                    transport=transport,
                    sender=sender,
                    on_event=on_event,
                    runtime_factory=factory,
                    stop_event=stop,
                )
            )
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(transport.connects, 1)
        self.assertEqual(transport.disconnects, 1)
        self.assertEqual(sender.unbinds, 1)
        self.assertEqual(closed, [True])
        self.assertEqual(sender.packets, [hello_packet(default_name())])
        self.assertIn("presses 0", out)
        self.assertIn("releases 0", out)
        self.assertIn("aborts 0", out)

    def test_run_bridge_builds_runtime_before_the_passport_is_found(self):
        # Ask runs on the computer, so it works while the Passport is out of range.
        built = []
        closed = []
        seen_while_searching = []

        def factory(args, outbound):
            built.append(True)
            return FakeSink(), FakeControl(), lambda: closed.append(True)

        async def discover(timeout):
            raise ble.BleDeviceNotFound("no Passport")

        args = cli.build_parser().parse_args(
            ["--device", "Passport", "--reconnect-delay", "0"]
        )
        stop = asyncio.Event()

        def on_event(name, number):
            if name == "searching":
                seen_while_searching.append(bool(built))
                stop.set()

        code, out = run_captured(
            lambda: asyncio.run(
                cli._run_bridge(
                    args,
                    transport=FakeTransport(),
                    sender=FakeSender(),
                    on_event=on_event,
                    discover=discover,
                    runtime_factory=factory,
                    stop_event=stop,
                )
            )
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(seen_while_searching, [True])
        self.assertEqual(closed, [True])

    def test_run_bridge_keeps_searching_while_bluetooth_is_off(self):
        # Bluetooth off must not end the session, or Ask goes down with it.
        events = []
        closed = []

        async def discover(timeout):
            raise ble.BleUnavailable("BLE scan failed")

        args = cli.build_parser().parse_args(
            ["--device", "Passport", "--reconnect-delay", "0"]
        )
        stop = asyncio.Event()

        def on_event(name, number):
            events.append((name, number))
            if len(events) == 2:
                stop.set()

        code, out = run_captured(
            lambda: asyncio.run(
                cli._run_bridge(
                    args,
                    transport=FakeTransport(),
                    sender=FakeSender(),
                    on_event=on_event,
                    discover=discover,
                    runtime_factory=lambda a, o: (
                        FakeSink(), FakeControl(), lambda: closed.append(True)
                    ),
                    stop_event=stop,
                )
            )
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(events, [("bluetooth_off", 1), ("bluetooth_off", 2)])
        self.assertEqual(closed, [True])

    def test_run_bridge_cleans_custom_name_for_hello(self):
        transport = FakeTransport()
        sender = FakeSender()
        args = cli.build_parser().parse_args(
            ["--device", "AA:BB:CC:DD:EE:FF", "--name", "  My PC  "]
        )
        stop = asyncio.Event()

        def on_event(name, number):
            if name == "connected":
                stop.set()

        code, out = run_captured(
            lambda: asyncio.run(
                cli._run_bridge(
                    args,
                    transport=transport,
                    sender=sender,
                    on_event=on_event,
                    runtime_factory=lambda a, o: (FakeSink(), FakeControl(), lambda: None),
                    stop_event=stop,
                )
            )
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(sender.packets, [hello_packet("My PC")])

    def test_run_bridge_rejects_empty_name(self):
        args = cli.build_parser().parse_args(
            ["--device", "AA:BB:CC:DD:EE:FF", "--name", " \t "]
        )
        with self.assertRaises(ValueError):
            asyncio.run(
                cli._run_bridge(
                    args,
                    transport=FakeTransport(),
                    sender=FakeSender(),
                    on_event=lambda name, number: None,
                    runtime_factory=lambda a, o: (FakeSink(), FakeControl(), lambda: None),
                    stop_event=asyncio.Event(),
                )
            )

    def test_run_bridge_rescans_after_not_paired(self):
        transport = FakeTransport(
            outcomes=[RuntimeError("Insufficient Authentication"), 131]
        )
        sender = FakeSender()
        control = FakeControl()
        args = cli.build_parser().parse_args(
            ["--device", "AA:BB:CC:DD:EE:FF", "--reconnect-delay", "0"]
        )
        stop = asyncio.Event()
        events = []

        def on_event(name, number):
            events.append((name, number))
            if name == "connected":
                stop.set()

        code, out = run_captured(
            lambda: asyncio.run(
                cli._run_bridge(
                    args,
                    transport=transport,
                    sender=sender,
                    on_event=on_event,
                    runtime_factory=lambda a, o: (FakeSink(), control, lambda: None),
                    stop_event=stop,
                )
            )
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(transport.connects, 2)
        self.assertEqual(
            events[:3], [("disconnected", 0), ("not_paired", 1), ("connected", 131)]
        )
        self.assertEqual(sender.packets, [hello_packet(default_name())])

    def test_search_skips_device_on_another_computer_then_reconnects(self):
        local = "AA:BB:CC:DD:EE:01"
        elsewhere = DeviceInfo(
            "Passport",
            "11:22:33:44:55:66",
            -40,
            PassportAdvertisement(False, "11:22:33:44:55:66"),
        )
        mine = DeviceInfo(
            "Passport",
            "11:22:33:44:55:66",
            -40,
            PassportAdvertisement(False, local),
        )
        scans = []

        async def discover(timeout):
            scans.append(timeout)
            return [elsewhere] if len(scans) == 1 else [mine]

        args = cli.build_parser().parse_args(
            ["--device", "Passport", "--reconnect-delay", "0"]
        )
        events = []
        with mock.patch.object(ble, "ELSEWHERE_RESCAN_DELAY", 0.0):
            result = asyncio.run(
                cli._search_for_address(
                    args,
                    asyncio.Event(),
                    lambda name, number: events.append((name, number)),
                    discover=discover,
                    local_address=lambda: local,
                )
            )
        self.assertEqual(result, "11:22:33:44:55:66")
        self.assertEqual(events, [("elsewhere", 1)])
        self.assertEqual(len(scans), 2)

    def test_search_connects_when_advertised_address_matches_local(self):
        local = "AA:BB:CC:DD:EE:01"
        device = DeviceInfo(
            "Passport", "11:22:33:44:55:66", -40, PassportAdvertisement(False, local)
        )

        async def discover(timeout):
            return [device]

        args = cli.build_parser().parse_args(["--device", "Passport"])
        reads = []
        events = []
        result = asyncio.run(
            cli._search_for_address(
                args,
                asyncio.Event(),
                lambda name, number: events.append((name, number)),
                discover=discover,
                local_address=lambda: reads.append(True) or local,
            )
        )
        self.assertEqual(result, "11:22:33:44:55:66")
        self.assertEqual(events, [])
        self.assertEqual(reads, [True])

    def test_search_connects_without_advertisement_or_local_address(self):
        no_adv = DeviceInfo("Passport", "11:22:33:44:55:66", -40)

        async def discover(timeout):
            return [no_adv]

        args = cli.build_parser().parse_args(["--device", "Passport"])
        reads = []
        result = asyncio.run(
            cli._search_for_address(
                args,
                asyncio.Event(),
                lambda name, number: None,
                discover=discover,
                local_address=lambda: reads.append(True) or "AA:BB:CC:DD:EE:01",
            )
        )
        self.assertEqual(result, "11:22:33:44:55:66")
        self.assertEqual(reads, [])

        active = DeviceInfo(
            "Passport",
            "11:22:33:44:55:66",
            -40,
            PassportAdvertisement(False, "11:22:33:44:55:66"),
        )

        async def discover_active(timeout):
            return [active]

        events = []
        result = asyncio.run(
            cli._search_for_address(
                args,
                asyncio.Event(),
                lambda name, number: events.append((name, number)),
                discover=discover_active,
                local_address=lambda: None,
            )
        )
        self.assertEqual(result, "11:22:33:44:55:66")
        self.assertEqual(events, [])

    def test_build_direct_runtime_wires_status_through_control(self):
        from bridge import direct as direct_module
        from bridge import keys as keys_module

        args = cli.build_parser().parse_args(["--mode", "direct"])
        outbound = FakeControl()
        with mock.patch.object(cli, "create_opus_decoder", lambda: SimpleNamespace(available=True)), \
                mock.patch.object(cli, "_event_printer", lambda name, number: None), \
                mock.patch.object(direct_module, "find_minutes_exe", lambda explicit: "C:/Minutes/Minutes.exe"), \
                mock.patch.object(direct_module, "MinutesTranscriber", lambda exe, timeout: FakeDirectTranscriber()), \
                mock.patch.object(direct_module, "WindowsClipboardPaster", lambda sink: FakeDirectPaster()), \
                mock.patch.object(direct_module, "WindowsForegroundTracker", lambda: FakeDirectFocus()), \
                mock.patch.object(keys_module, "WindowsKeySink", lambda: object()):
            sink, control, close = cli._build_direct_runtime(args, outbound)
            try:
                control.send(Packet(TYPE_DONE, 3, 2))
                pipeline = control._pipeline
                pipeline._status("transcribing", 0)
                pipeline._status("pasted", 5)
                pipeline._status("cancelled", 0)
            finally:
                close()
        self.assertEqual(
            outbound.sent,
            [
                Packet(TYPE_DONE, 3, 2),
                status_packet(3, DictationStatus.TRANSCRIBING),
                status_packet(3, DictationStatus.TYPED(5)),
            ],
        )

    def test_companion_true_only_when_help_has_screen_router(self):
        from bridge import direct as direct_module
        from bridge import keys as keys_module

        args = cli.build_parser().parse_args(["--mode", "direct"])

        def build(supports):
            outbound = FakeControl()
            with mock.patch.object(cli, "create_opus_decoder", lambda: SimpleNamespace(available=True)), \
                    mock.patch.object(cli, "_event_printer", lambda name, number: None), \
                    mock.patch.object(cli, "_load_selection_adapter", lambda: object()), \
                    mock.patch.object(direct_module, "find_minutes_exe", lambda explicit: "C:/Minutes/Minutes.exe"), \
                    mock.patch.object(direct_module, "MinutesTranscriber", lambda exe, timeout: FakeDirectTranscriber()), \
                    mock.patch.object(direct_module, "MinutesAsker", lambda exe, progress=False: object()), \
                    mock.patch.object(direct_module, "WindowsClipboardPaster", lambda sink: FakeDirectPaster()), \
                    mock.patch.object(direct_module, "WindowsForegroundTracker", lambda: FakeDirectFocus()), \
                    mock.patch.object(direct_module, "minutes_supports", supports), \
                    mock.patch.object(keys_module, "WindowsKeySink", lambda: object()):
                sink, control, close = cli._build_direct_runtime(args, outbound)
                try:
                    return control._pipeline._companion
                finally:
                    close()

        self.assertTrue(
            build(lambda exe, flag: flag in ("--edit-selection", "--ask-selection", "screen-router"))
        )
        self.assertFalse(
            build(lambda exe, flag: flag in ("--edit-selection", "--ask-selection"))
        )

    def test_task_enabled_requires_companion_and_task_capabilities(self):
        from bridge import direct as direct_module
        from bridge import keys as keys_module

        args = cli.build_parser().parse_args(["--mode", "direct"])

        def build(supports):
            outbound = FakeControl()
            with mock.patch.object(cli, "create_opus_decoder", lambda: SimpleNamespace(available=True)), \
                    mock.patch.object(cli, "_event_printer", lambda name, number: None), \
                    mock.patch.object(cli, "_load_selection_adapter", lambda: object()), \
                    mock.patch.object(direct_module, "find_minutes_exe", lambda explicit: "C:/Minutes/Minutes.exe"), \
                    mock.patch.object(direct_module, "MinutesTranscriber", lambda exe, timeout: FakeDirectTranscriber()), \
                    mock.patch.object(direct_module, "MinutesAsker", lambda exe, progress=False: object()), \
                    mock.patch.object(direct_module, "WindowsClipboardPaster", lambda sink: FakeDirectPaster()), \
                    mock.patch.object(direct_module, "WindowsForegroundTracker", lambda: FakeDirectFocus()), \
                    mock.patch.object(direct_module, "minutes_supports", supports), \
                    mock.patch.object(keys_module, "WindowsKeySink", lambda: object()):
                sink, control, close = cli._build_direct_runtime(args, outbound)
                try:
                    return control._pipeline._task_enabled()
                finally:
                    close()

        base = {"--edit-selection", "--ask-selection", "screen-router"}
        self.assertTrue(build(lambda exe, flag: flag in base | {"task-router"}))
        self.assertFalse(build(lambda exe, flag: flag in base))
        self.assertFalse(
            build(
                lambda exe, flag: flag
                in ("--edit-selection", "--ask-selection", "task-router")
            )
        )

        def boom(exe, flag):
            if flag == "task-router":
                raise RuntimeError("help failed")
            return flag in base

        self.assertFalse(build(boom))

    def test_reconnect_waits_while_the_user_pairs_another_computer(self):
        local = "AA:BB:CC:DD:EE:01"

        def seen(window_open, active):
            return [
                DeviceInfo(
                    "Passport",
                    "11:22:33:44:55:66",
                    -40,
                    PassportAdvertisement(window_open, active),
                )
            ]

        transport = FakeTransport()
        stop = asyncio.Event()
        events = []
        scans = [seen(False, local), seen(True, local), seen(True, local), seen(False, local)]
        connects_at_pairing = []

        async def discover(timeout):
            return scans.pop(0)

        original = transport.connect

        async def connect(address, on_packet, on_disconnect):
            result = await original(address, on_packet, on_disconnect)
            if transport.connects == 1:
                asyncio.get_running_loop().call_soon(on_disconnect)
            return result

        transport.connect = connect

        def on_event(name, number):
            events.append(name)
            if name == "pairing":
                connects_at_pairing.append(transport.connects)
            if name == "connected" and transport.connects == 2:
                stop.set()

        args = cli.build_parser().parse_args(
            ["--device", "Passport", "--reconnect-delay", "0"]
        )
        with mock.patch.object(ble, "PAIRING_RESCAN_DELAY", 0.0):
            code, out = run_captured(
                lambda: asyncio.run(
                    cli._run_bridge(
                        args,
                        transport=transport,
                        sender=FakeSender(),
                        on_event=on_event,
                        discover=discover,
                        local_address=local,
                        runtime_factory=lambda a, o: (FakeSink(), FakeControl(), lambda: None),
                        stop_event=stop,
                    )
                )
            )
        self.assertEqual(code, 0, out)
        self.assertEqual(
            events[:5], ["connected", "disconnected", "pairing", "pairing", "connected"]
        )
        self.assertEqual(connects_at_pairing, [1, 1])

    def test_search_reports_a_passport_without_computers_as_not_paired(self):
        stop = asyncio.Event()
        events = []

        async def discover(timeout):
            return [
                DeviceInfo(
                    "Passport", "11:22:33:44:55:66", -40, PassportAdvertisement(True, None)
                )
            ]

        def emit(name, number):
            events.append(name)
            stop.set()

        args = cli.build_parser().parse_args(["--device", "Passport"])
        result = asyncio.run(cli._search_for_address(args, stop, emit, discover=discover))
        self.assertIsNone(result)
        self.assertEqual(events, ["not_paired"])

    def test_search_falls_back_to_the_known_address_when_asleep(self):
        async def discover(timeout):
            return []

        args = cli.build_parser().parse_args(["--device", "Passport"])
        result = asyncio.run(
            cli._search_for_address(
                args,
                asyncio.Event(),
                lambda name, number: None,
                discover=discover,
                known_address="11:22:33:44:55:66",
            )
        )
        self.assertEqual(result, "11:22:33:44:55:66")

    def test_run_bridge_keeps_searching_until_passport_appears(self):
        transport = FakeTransport()
        scans = []
        events = []

        async def discover(timeout):
            scans.append(timeout)
            if len(scans) < 3:
                return [DeviceInfo(name="Speaker", address="11:11:11:11:11:11", rssi=-70)]
            return [DeviceInfo(name="Passport Minutes", address="11:22:33:44:55:66", rssi=-40)]

        def factory(args, outbound):
            return FakeSink(), FakeControl(), lambda: None

        args = cli.build_parser().parse_args(
            ["--device", "Passport Minutes", "--reconnect-delay", "0"]
        )
        stop = asyncio.Event()

        def on_event(name, number):
            events.append((name, number))
            if name == "connected":
                stop.set()

        code, out = run_captured(
            lambda: asyncio.run(
                cli._run_bridge(
                    args,
                    transport=transport,
                    sender=FakeSender(),
                    on_event=on_event,
                    discover=discover,
                    runtime_factory=factory,
                    stop_event=stop,
                )
            )
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(len(scans), 3)
        self.assertEqual([e for e in events if e[0] == "searching"], [("searching", 1)])
        self.assertEqual(transport.connects, 1)

    def test_run_bridge_ambiguous_name_still_fails(self):
        async def discover(timeout):
            return [
                DeviceInfo(name="Passport Minutes", address="11:22:33:44:55:66", rssi=-40),
                DeviceInfo(name="Passport Minutes", address="66:55:44:33:22:11", rssi=-50),
            ]

        args = cli.build_parser().parse_args(["--device", "Passport Minutes"])
        with self.assertRaises(Exception):
            asyncio.run(
                cli._run_bridge(
                    args,
                    transport=FakeTransport(),
                    sender=FakeSender(),
                    on_event=lambda name, number: None,
                    discover=discover,
                    runtime_factory=lambda a, o: (FakeSink(), FakeControl(), lambda: None),
                    stop_event=asyncio.Event(),
                )
            )


if __name__ == "__main__":
    unittest.main()
