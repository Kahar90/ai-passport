"""Command line entry point for the AI Passport bridge.

Third-party packages (bleak, sounddevice, av, pystray) are imported lazily so
``python -m bridge --help`` and the offline tests work without them installed.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import re
import signal
import sys
from typing import Any, Callable, List, Optional, Tuple

from . import __version__
from .audio import AudioError, AudioProcessor, DecoderUnavailable, create_opus_decoder
from .config import clean_name, default_name
from .keys import HoldKeyController, KeySpecError, parse_key_spec

DEFAULT_KEY = "f8"
DEFAULT_GAIN = 0.0
DEFAULT_LIMIT = 0.95
DEFAULT_TIMEOUT = 30.0
DEFAULT_RECONNECT_DELAY = 0.5
DEFAULT_SCAN_TIMEOUT = 5.0
SEARCH_LOG_EVERY = 60
SEARCH_BACKOFF_START = 0.5
SEARCH_BACKOFF_MAX = 4.0
SELF_TEST_FRAME = b"\xf8\xff\xfe"
SELF_TEST_FRAMES = 3
_ADDRESS_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridge",
        description=(
            "AI Passport Bluetooth push-to-talk bridge for Minutes. "
            "Receives Opus audio over BLE and feeds an explicitly selected "
            "virtual cable while holding a configureable Minutes shortcut."
        ),
        epilog=(
            "The device (Passport) owns capture; this bridge owns ordered "
            "playback and the single held shortcut. Minutes owns transcription."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="scan and list nearby BLE devices, then exit",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="print numeric diagnostics for the selected mode, then exit",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run the offline synthetic Opus and key-path self-test, then exit",
    )
    parser.add_argument(
        "--mode",
        choices=("cable", "direct"),
        default="cable",
        help="cable: stream to CABLE Input while holding a key; direct: paste via Minutes",
    )
    parser.add_argument(
        "--name",
        default=default_name(),
        help="computer display name sent in HELLO (1..20 UTF-8 bytes)",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="explicit BLE device address (or unique advertised name)",
    )
    parser.add_argument(
        "--audio-device",
        default=None,
        help="explicit CABLE Input output index or name",
    )
    parser.add_argument(
        "--key",
        default=DEFAULT_KEY,
        help="held shortcut for cable mode (default: f8)",
    )
    parser.add_argument(
        "--gain",
        type=float,
        default=DEFAULT_GAIN,
        help="cable mode gain in dB (-60..30)",
    )
    parser.add_argument(
        "--limit",
        type=float,
        default=DEFAULT_LIMIT,
        help="cable mode peak limiter in (0, 1]",
    )
    parser.add_argument(
        "--minutes-exe",
        default=None,
        help="explicit path to Minutes.exe for direct mode",
    )
    parser.add_argument(
        "--polish",
        action="store_true",
        help="direct mode: send text and Custom Words to the Minutes AI provider",
    )
    parser.add_argument(
        "--edit",
        "--edit-selection",
        dest="edit",
        action="store_true",
        help=(
            "direct mode: selected text, spoken instruction and Custom Words "
            "are sent to DeepSeek through Minutes "
            "--edit-selection"
        ),
    )
    parser.add_argument(
        "--fast-ac",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "direct mode: reuse Minutes' worker while on AC power "
            "(on by default in the tray app)"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help="direct mode transcription timeout in seconds",
    )
    parser.add_argument(
        "--reconnect-delay",
        type=float,
        default=DEFAULT_RECONNECT_DELAY,
        help="seconds to wait before reconnecting (0..5)",
    )
    parser.add_argument(
        "--scan-timeout",
        type=float,
        default=DEFAULT_SCAN_TIMEOUT,
        help="BLE scan timeout in seconds when resolving a device name",
    )
    return parser


def _accepts_param(func: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _error_code(exc: BaseException) -> int:
    for name in ("code", "winerror", "errno"):
        value = getattr(exc, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return abs(int(value))
    return 1


class _SelfTestKeySink:
    def __init__(self) -> None:
        self.events: List[Tuple[str, int]] = []
        self.down_vks: List[int] = []

    def down(self, vk: int) -> None:
        self.down_vks.append(vk)
        self.events.append(("down", vk))

    def up(self, vk: int) -> None:
        if vk in self.down_vks:
            self.down_vks.remove(vk)
        self.events.append(("up", vk))

    def release_tracked(self) -> List[int]:
        for vk in list(reversed(self.down_vks)):
            self.up(vk)
        return []


class _SelfTestOutput:
    def __init__(self) -> None:
        self.starts = 0
        self.drains = 0
        self.aborts = 0
        self.writes = 0
        self.bytes_written = 0

    def start(self) -> None:
        self.starts += 1

    def write_pcm(self, pcm: bytes) -> None:
        self.writes += 1
        self.bytes_written += len(pcm)

    def drain(self) -> None:
        self.drains += 1

    def abort(self) -> None:
        self.aborts += 1

    def close(self) -> None:
        self.aborts += 1


class _SelfTestOutbound:
    def __init__(self) -> None:
        self.packets: List[Any] = []

    def send(self, packet: Any) -> None:
        self.packets.append(packet)


def run_self_test(
    key_spec_text: str = DEFAULT_KEY,
    gain_db: float = DEFAULT_GAIN,
    limit: float = DEFAULT_LIMIT,
    *,
    decoder: Any = None,
    key_sink: Any = None,
) -> int:
    from .cable import CableControl, CableSink
    from .protocol import TYPE_AUDIO, TYPE_DONE, TYPE_END, TYPE_START, Packet, encode_packet
    from .session import Receiver

    try:
        spec = parse_key_spec(key_spec_text)
        processor = AudioProcessor(gain_db, limit)
    except (KeySpecError, AudioError) as exc:
        print("self_test 0", flush=True)
        print(f"config_error {_error_code(exc)}", flush=True)
        return 2
    if decoder is None:
        decoder = create_opus_decoder()
    try:
        available = bool(decoder.available)
    except Exception:
        available = False
    if not available:
        print("self_test 0", flush=True)
        print("decoder_unavailable 1", flush=True)
        return 2
    sink_key = key_sink if key_sink is not None else _SelfTestKeySink()
    controller = HoldKeyController(spec, sink_key)
    outbound = _SelfTestOutbound()
    control = CableControl(controller, outbound)
    output = _SelfTestOutput()
    audio = CableSink(decoder, processor, output)
    receiver = Receiver(audio, control)
    frames = (SELF_TEST_FRAME,) * SELF_TEST_FRAMES
    try:
        now = 0.0
        receiver.feed(encode_packet(Packet(TYPE_START, 1, 0)), now)
        for seq, payload in enumerate(frames):
            now += 0.06
            receiver.feed(encode_packet(Packet(TYPE_AUDIO, 1, seq, payload)), now)
        now += 0.06
        receiver.feed(encode_packet(Packet(TYPE_END, 1, len(frames))), now)
    except Exception:
        print("self_test 0", flush=True)
        print("runtime_error 1", flush=True)
        return 1
    done = any(
        packet.type == TYPE_DONE and packet.session == 1 and packet.sequence == len(frames)
        for packet in outbound.packets
    )
    keys_clear = not getattr(sink_key, "down_vks", []) and not controller.held
    ok = (
        done
        and not receiver.is_active
        and output.starts == 1
        and output.drains == 1
        and output.aborts == 0
        and output.writes >= 1
        and output.bytes_written > 0
        and control.presses == 1
        and control.releases == 1
        and keys_clear
    )
    print("self_test 1" if ok else "self_test 0", flush=True)
    print(f"frames {len(frames)}", flush=True)
    print(f"pcm_bytes {output.bytes_written}", flush=True)
    print(f"key_presses {control.presses}", flush=True)
    print(f"key_releases {control.releases}", flush=True)
    print(f"done_sent {1 if done else 0}", flush=True)
    return 0 if ok else 1


def _default_bleak_probe() -> bool:
    try:
        import bleak  # type: ignore  # noqa: F401
        return True
    except Exception:
        return False


def _default_cable_probe(audio_device: Optional[str]) -> bool:
    from .cable import query_output_devices, select_cable_device

    try:
        import sounddevice as sd  # type: ignore
        devices = query_output_devices(sd)
    except Exception:
        return False
    select_cable_device(devices, audio_device)
    return True


def _default_minutes_probe(exe: Optional[str]) -> bool:
    from .direct import find_minutes_exe

    find_minutes_exe(exe)
    return True


def run_diagnose(
    args: argparse.Namespace,
    *,
    decoder_factory: Callable[[], Any] = create_opus_decoder,
    cable_probe: Optional[Callable[[Optional[str]], bool]] = None,
    minutes_probe: Optional[Callable[[Optional[str]], bool]] = None,
    bleak_probe: Optional[Callable[[], bool]] = None,
) -> int:
    failures = 0
    try:
        parse_key_spec(args.key)
        key_ok = True
    except Exception:
        key_ok = False
    print(f"diagnose key {1 if key_ok else 0}", flush=True)
    if not key_ok:
        failures += 1
    try:
        decoder = decoder_factory()
        decoder_ok = bool(decoder.available)
    except Exception:
        decoder_ok = False
    print(f"diagnose decoder {1 if decoder_ok else 0}", flush=True)
    if not decoder_ok:
        failures += 1
    try:
        bleak_ok = bool((bleak_probe or _default_bleak_probe)())
    except Exception:
        bleak_ok = False
    print(f"diagnose bleak {1 if bleak_ok else 0}", flush=True)
    if not bleak_ok:
        failures += 1
    if args.mode == "direct":
        try:
            minutes_ok = bool((minutes_probe or _default_minutes_probe)(args.minutes_exe))
        except Exception:
            minutes_ok = False
        print(f"diagnose minutes_exe {1 if minutes_ok else 0}", flush=True)
        if not minutes_ok:
            failures += 1
    else:
        try:
            cable_ok = bool((cable_probe or _default_cable_probe)(args.audio_device))
        except Exception:
            cable_ok = False
        print(f"diagnose cable_input {1 if cable_ok else 0}", flush=True)
        if not cable_ok:
            failures += 1
    print(f"diagnose failed {failures}", flush=True)
    return 0 if failures == 0 else 1


def _event_printer(name: str, number: int) -> None:
    print(f"event {name} {int(number)}", flush=True)


async def _resolve_address(args: argparse.Namespace, *, discover=None, select=None) -> str:
    raw = args.device
    if isinstance(raw, str) and _ADDRESS_RE.match(raw.strip()):
        return raw.strip()
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("explicit --device address or unique name is required")
    from .ble import discover_devices, select_device

    devices = await (discover or discover_devices)(args.scan_timeout)
    return (select or select_device)(devices, raw).address


async def _wait_or_stop(stop: asyncio.Event, timeout: float) -> None:
    if timeout <= 0:
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass


async def _read_local_address(local_address: Any) -> Optional[str]:
    try:
        if local_address is None:
            from .ble import local_bluetooth_address

            value = await local_bluetooth_address()
        elif callable(local_address):
            value = local_address()
            if inspect.isawaitable(value):
                value = await value
        else:
            value = local_address
    except Exception:
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


async def _search_for_address(
    args: argparse.Namespace,
    stop: asyncio.Event,
    emit: Callable[[str, int], None],
    *,
    discover=None,
    select=None,
    local_address: Any = None,
    known_address: Optional[str] = None,
) -> Optional[str]:
    """Find the Passport and wait while it is busy with another computer.

    known_address is where it was last seen. A sleeping Passport does not advertise, and
    Windows waits for a known address with less radio work than repeated scans.
    """

    from . import ble

    raw = args.device
    if isinstance(raw, str) and _ADDRESS_RE.match(raw.strip()):
        return raw.strip()
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("explicit --device address or unique name is required")
    wanted = raw.strip().casefold()

    async def scan_until_seen(timeout: float) -> Any:
        return await ble.discover_devices(
            timeout,
            stop_when=lambda found: found.name.casefold() == wanted
            and found.passport_advertisement is not None,
        )

    resolver = discover or scan_until_seen
    selector = select or ble.select_device
    attempt = 0
    backoff = SEARCH_BACKOFF_START
    local_loaded = False
    local_value: Optional[str] = None
    while not stop.is_set():
        try:
            devices = await resolver(args.scan_timeout)
            device = selector(devices, raw)
        except ble.BleDeviceNotFound:
            attempt += 1
            if known_address is not None:
                return known_address
            if attempt == 1 or attempt % SEARCH_LOG_EVERY == 1:
                emit("searching", attempt)
            await _wait_or_stop(stop, backoff)
            backoff = min(backoff * 2.0, SEARCH_BACKOFF_MAX)
            continue
        except ble.BleUnavailable:
            # Bluetooth is off or missing. Keep the session, and with it Ask.
            attempt += 1
            emit("bluetooth_off", attempt)
            await _wait_or_stop(stop, args.reconnect_delay)
            continue
        backoff = SEARCH_BACKOFF_START
        advertisement = getattr(device, "passport_advertisement", None)
        if advertisement is not None and advertisement.pairing_window_open:
            # The window is open for a new computer. Connecting now would take its place.
            emit("pairing" if advertisement.active_address else "not_paired", 1)
            await _wait_or_stop(stop, ble.PAIRING_RESCAN_DELAY)
            continue
        if advertisement is not None and advertisement.active_address:
            if not local_loaded:
                local_value = await _read_local_address(local_address)
                local_loaded = True
            if ble.advertised_elsewhere(device, local_value):
                emit("elsewhere", 1)
                await _wait_or_stop(stop, ble.ELSEWHERE_RESCAN_DELAY)
                continue
        return device.address
    return None


def _build_cable_runtime(
    args: argparse.Namespace, sender: Any, on_dictation_status: Any = None
):
    from .cable import (
        CableControl,
        CableSink,
        SoundDeviceCableOutput,
        query_output_devices,
        select_cable_device,
    )
    from .keys import WindowsKeySink

    try:
        import sounddevice as sd  # type: ignore
    except Exception as exc:
        raise AudioError("sounddevice is not installed") from exc
    try:
        devices = query_output_devices(sd)
    except Exception as exc:
        raise AudioError("sounddevice query failed") from exc
    chosen = select_cable_device(devices, args.audio_device)
    decoder = create_opus_decoder()
    if not decoder.available:
        raise DecoderUnavailable("Opus decoder is unavailable")
    processor = AudioProcessor(args.gain, args.limit)
    spec = parse_key_spec(args.key)
    output = SoundDeviceCableOutput(chosen["index"], device_name=chosen.get("name"))
    sink = CableSink(decoder, processor, output)
    controller = HoldKeyController(spec, WindowsKeySink())
    if on_dictation_status is None:
        control = CableControl(controller, sender)
    else:
        control = CableControl(
            controller, sender, on_dictation_status=on_dictation_status
        )
    return sink, control, output.close


def _polish_enabled(args: argparse.Namespace) -> bool:
    """Live polish flag read from the shared args; never reloads disk per dictation."""

    return bool(getattr(args, "polish", False))


def _load_selection_adapter() -> Any:
    try:
        from .copy_selection import AnySelection

        return AnySelection()
    except Exception:
        return None


def _build_direct_runtime(
    args: argparse.Namespace,
    sender: Any,
    on_dictation_status: Any = None,
    on_dictation_event: Any = None,
    on_edit_recovery: Any = None,
    progress: Any = None,
    on_conversation: Any = None,
):
    from .direct import (
        DirectControl,
        DirectPipeline,
        DirectSink,
        MinutesAsker,
        MinutesEditor,
        MinutesPolisher,
        MinutesTranscriber,
        WindowsClipboardPaster,
        WindowsForegroundTracker,
        failed_wav_dir,
        find_minutes_exe,
        minutes_supports,
    )
    from .keys import WindowsKeySink

    decoder = create_opus_decoder()
    if not decoder.available:
        raise DecoderUnavailable("Opus decoder is unavailable")
    exe = find_minutes_exe(args.minutes_exe)
    transcriber = MinutesTranscriber(exe, timeout=args.timeout)
    polisher = MinutesPolisher(exe)
    editor = MinutesEditor(exe)
    selection = _load_selection_adapter()
    edit_supported = False
    asker = None
    if selection is not None:
        try:
            edit_supported = bool(minutes_supports(exe, "--edit-selection"))
        except Exception:
            edit_supported = False
        if edit_supported:
            try:
                ask_supported = bool(minutes_supports(exe, "--ask-selection"))
            except Exception:
                ask_supported = False
            if ask_supported:
                asker = MinutesAsker(exe)
    companion_supported = False
    if asker is not None:
        try:
            companion_supported = bool(minutes_supports(exe, "screen-router"))
        except Exception:
            companion_supported = False
    companion_progress = False
    if companion_supported:
        try:
            companion_progress = bool(minutes_supports(exe, "screen-progress"))
        except Exception:
            companion_progress = False
    task_supported = None

    def task_enabled() -> bool:
        nonlocal task_supported
        if task_supported is not None:
            return task_supported
        supported = False
        if companion_supported:
            try:
                supported = bool(minutes_supports(exe, "task-router"))
            except Exception:
                supported = False
        task_supported = supported
        return task_supported
    if asker is not None:
        asker = MinutesAsker(exe, progress=companion_progress)

    def edit_enabled() -> bool:
        return bool(getattr(args, "edit", False)) and edit_supported

    key_sink = WindowsKeySink()
    paster = WindowsClipboardPaster(key_sink)
    focus = WindowsForegroundTracker()
    control_holder: dict = {}

    def send_dictation_status(status) -> None:
        control = control_holder.get("control")
        if control is not None:
            control.send_status(status)
        if on_dictation_status is not None:
            try:
                on_dictation_status(status)
            except Exception:
                pass

    def emit_status(event: str, number: int) -> None:
        _event_printer(event, number)
        if on_dictation_event is not None:
            try:
                on_dictation_event(event, number)
            except Exception:
                pass

    pipeline = DirectPipeline(
        decoder,
        transcriber,
        paster,
        focus,
        on_status=emit_status,
        on_dictation_status=send_dictation_status,
        failed_dir=failed_wav_dir(),
        polisher=polisher,
        polish_enabled=lambda: _polish_enabled(args),
        editor=editor,
        asker=asker,
        selection=selection,
        on_edit_recovery=on_edit_recovery,
        progress=progress,
        on_conversation=on_conversation,
        companion=companion_supported,
        task_enabled=task_enabled,
    )
    fast = None
    if bool(getattr(args, "fast_ac", False)):
        try:
            from .fast import FastDictation

            fast = FastDictation(exe)
        except Exception:
            fast = None
    sink = DirectSink(pipeline, fast=fast, progress=progress)
    control = DirectControl(
        sink,
        focus,
        sender,
        pipeline=pipeline,
        selection=selection,
        edit_enabled=edit_enabled,
    )
    control_holder["control"] = control
    attach = getattr(on_conversation, "attach_device_status", None)
    if callable(attach):
        attach(control.send_status)

    def close() -> None:
        try:
            control.shutdown()
        finally:
            try:
                pipeline.close()
            finally:
                if fast is not None:
                    try:
                        fast.close()
                    except Exception:
                        pass

    return sink, control, close


async def _list_devices(args: argparse.Namespace, *, discover=None) -> int:
    from .ble import discover_devices

    try:
        devices = await (discover or discover_devices)(args.scan_timeout)
    except Exception as exc:
        print(f"list_error {_error_code(exc)}", flush=True)
        return 1
    for index, device in enumerate(devices):
        rssi = device.rssi if isinstance(device.rssi, int) else -999
        print(f"device {index} rssi {rssi} {device.address}", flush=True)
    print(f"devices {len(devices)}", flush=True)
    return 0


async def _run_bridge(
    args: argparse.Namespace,
    *,
    transport: Any = None,
    sender: Any = None,
    on_event: Optional[Callable[[str, int], None]] = None,
    on_dictation_status: Any = None,
    on_dictation_event: Any = None,
    on_edit_recovery: Any = None,
    on_conversation: Any = None,
    progress: Any = None,
    discover: Any = None,
    select: Any = None,
    local_address: Any = None,
    runtime_factory: Any = None,
    stop_event: Any = None,
) -> int:
    from .ble import BleSender
    from .progress import DictationProgress
    from .runner import BridgeRunner
    from .session import Receiver

    if progress is None:
        progress = DictationProgress()
    if sender is None:
        sender = BleSender()
    if transport is None:
        from .ble import BleakTransport

        transport = BleakTransport()
    stop = stop_event if stop_event is not None else asyncio.Event()
    emit = on_event if on_event is not None else _event_printer
    raw_name = getattr(args, "name", None)
    if raw_name is None:
        name = default_name()
    else:
        name = clean_name(raw_name)
        if not name:
            raise ValueError("name must not be empty")
    if runtime_factory is None:
        builder = (
            _build_cable_runtime if args.mode == "cable" else _build_direct_runtime
        )

        def runtime_factory(a: Any, s: Any):
            kwargs: dict = {}
            if on_dictation_status is not None:
                kwargs["on_dictation_status"] = on_dictation_status
            if on_dictation_event is not None and builder is _build_direct_runtime:
                kwargs["on_dictation_event"] = on_dictation_event
            if (
                on_edit_recovery is not None
                and builder is _build_direct_runtime
                and _accepts_param(builder, "on_edit_recovery")
            ):
                kwargs["on_edit_recovery"] = on_edit_recovery
            if (
                on_conversation is not None
                and builder is _build_direct_runtime
                and _accepts_param(builder, "on_conversation")
            ):
                kwargs["on_conversation"] = on_conversation
            if (
                builder is _build_direct_runtime
                and _accepts_param(builder, "progress")
            ):
                kwargs["progress"] = progress
            if not kwargs:
                return builder(a, s)
            return builder(a, s, **kwargs)

    factory_kwargs: dict = {}
    if _accepts_param(runtime_factory, "progress"):
        factory_kwargs["progress"] = progress
    # Built before the search: Ask runs on the computer and must work while the
    # Passport is still out of range.
    sink, control, close = runtime_factory(args, sender, **factory_kwargs)
    receiver = Receiver(sink, control)
    address = None
    try:
        address = await _search_for_address(
            args,
            stop,
            emit,
            discover=discover,
            select=select,
            local_address=local_address,
        )
    finally:
        if address is None:
            try:
                close()
            except Exception:
                pass
    if address is None:
        return 0

    def edit_enabled() -> bool:
        if getattr(args, "mode", "direct") != "direct":
            return False
        if not bool(getattr(args, "edit", False)):
            return False
        checker = getattr(control, "edit_available", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        if isinstance(checker, bool):
            return checker
        return True

    def request_stop(*_ignored: Any) -> None:
        stop.set()

    previous_handler: Any = None
    handler_installed = False
    try:
        previous_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, request_stop)
        handler_installed = True
    except (ValueError, OSError):
        handler_installed = False
    exit_code = 0
    # Reason codes already logged in this search streak, before any connection.
    # A sleeping Passport fails the same way every cycle, so log each distinct
    # reason once until a real connection resets the streak.
    logged_codes: set = set()

    reset_events = ("connected", "bluetooth_off", "elsewhere", "pairing", "not_paired")

    def runner_emit(name: str, number: int) -> None:
        # A state change (connected, Bluetooth back on, Passport left another
        # computer) starts a fresh streak, so the next failure is logged again.
        if name in reset_events:
            logged_codes.clear()
        elif name == "connect_error":
            if number in logged_codes:
                return
            logged_codes.add(number)
        emit(name, number)

    try:
        while True:
            runner = BridgeRunner(
                transport,
                address,
                receiver,
                control,
                sender,
                name=name,
                on_event=runner_emit,
                edit_enabled=edit_enabled,
            )
            try:
                await runner.run(stop)
            except Exception as exc:
                print(f"error {_error_code(exc)}", flush=True)
                exit_code = 1
                break
            if stop.is_set():
                break
            await _wait_or_stop(stop, args.reconnect_delay)
            if stop.is_set():
                break
            try:
                next_address = await _search_for_address(
                    args,
                    stop,
                    runner_emit,
                    discover=discover,
                    select=select,
                    local_address=local_address,
                    known_address=address,
                )
            except Exception as exc:
                print(f"error {_error_code(exc)}", flush=True)
                exit_code = 1
                break
            if next_address is None:
                break
            address = next_address
    finally:
        if handler_installed:
            try:
                signal.signal(signal.SIGINT, previous_handler)
            except Exception:
                pass
        try:
            close()
        except Exception:
            pass
        print(f"presses {int(getattr(control, 'presses', 0))}", flush=True)
        print(f"releases {int(getattr(control, 'releases', 0))}", flush=True)
        print(f"aborts {int(getattr(control, 'aborts', 0))}", flush=True)
    return exit_code


def main(argv: Optional[List[str]] = None, *, deps: Optional[dict] = None) -> int:
    deps = dict(deps or {})
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 1
    if args.self_test:
        return run_self_test(
            args.key,
            args.gain,
            args.limit,
            decoder=deps.get("decoder"),
            key_sink=deps.get("key_sink"),
        )
    if args.diagnose:
        kwargs = {
            key: deps[key]
            for key in ("decoder_factory", "cable_probe", "minutes_probe", "bleak_probe")
            if key in deps
        }
        return run_diagnose(args, **kwargs)
    if args.list:
        try:
            return asyncio.run(_list_devices(args, discover=deps.get("discover")))
        except Exception as exc:
            print(f"error {_error_code(exc)}", flush=True)
            return 1
    kwargs = {
        key: deps[key]
        for key in (
            "transport",
            "sender",
            "on_event",
            "on_dictation_status",
            "on_dictation_event",
            "on_edit_recovery",
            "on_conversation",
            "progress",
            "discover",
            "select",
            "local_address",
            "runtime_factory",
            "stop_event",
        )
        if key in deps
    }
    try:
        return asyncio.run(_run_bridge(args, **kwargs))
    except Exception as exc:
        print(f"error {_error_code(exc)}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
