"""Foreground BLE receiver for one connection to the bonded device."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from .ble import MAX_NOTIFICATION_BYTES, is_auth_error
from .config import default_name
from .protocol import Packet, edit_enable_packet, hello_packet
from .session import Receiver

DEFAULT_TICK_INTERVAL = 0.05
DEFAULT_NOTIFY_QUEUE = 1024


def _numeric_error(exc: BaseException) -> int:
    for name in ("code", "winerror", "errno"):
        value = getattr(exc, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return int(value) if value >= 0 else -int(value)
    return 1


_ERROR_TYPE_CODES = {
    "OverlapError": 2,
    "TimeoutError": 3,
    "OSError": 4,
    "ValueError": 5,
    "KeyError": 6,
    "RuntimeError": 1,
}


def _is_overlap_error(exc: BaseException) -> bool:
    return getattr(exc, "overlap", False) is True or type(exc).__name__ == "OverlapError"


def _error_type_code(exc: BaseException) -> int:
    """Small privacy-safe code for the exception class, never its message."""

    if _is_overlap_error(exc):
        return _ERROR_TYPE_CODES["OverlapError"]
    for cls in type(exc).__mro__:
        code = _ERROR_TYPE_CODES.get(cls.__name__)
        if code is not None:
            return code
    return 1


def _connect_reason_code(exc: BaseException) -> int:
    """Reason code for a failed connect: 1 timeout, 2 not found, 3 GATT/protocol, 9 other."""

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return 1
    # Bleak often wraps a sleeping-device timeout in a BleakError or OSError
    # whose message says "timeout"/"timed out" rather than raising TimeoutError.
    message = str(exc).casefold()
    if "timeout" in message or "timed out" in message:
        return 1
    # Bleak re-raises its own BleakDeviceNotFoundError through BleakTransport.
    if type(exc).__name__ in (
        "BleDeviceNotFound",
        "BleDeviceError",
        "BleakDeviceNotFoundError",
    ):
        return 2
    if type(exc).__name__ in ("BleGattError", "BleProtocolError", "BlePairingError"):
        return 3
    if isinstance(exc, OSError):
        return 3
    return 9


class BridgeRunner:
    """Connect, drain notifications and tick timers until the link ends."""

    def __init__(
        self,
        transport: Any,
        address: str,
        receiver: Receiver,
        control: Any,
        sender: Any,
        *,
        name: Optional[str] = None,
        tick_interval: float = DEFAULT_TICK_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        on_event: Optional[Callable[[str, int], None]] = None,
        notify_queue_size: int = DEFAULT_NOTIFY_QUEUE,
        edit_enabled: Any = False,
    ) -> None:
        if not isinstance(address, str) or not address.strip():
            raise ValueError("BLE address is required")
        if isinstance(tick_interval, bool) or not isinstance(tick_interval, (int, float)):
            raise ValueError("tick_interval must be numeric")
        if not (0.0 < float(tick_interval) <= 5.0):
            raise ValueError("tick_interval out of range")
        if isinstance(notify_queue_size, bool) or not isinstance(notify_queue_size, int):
            raise ValueError("notify_queue_size must be an integer")
        if notify_queue_size < 1:
            raise ValueError("notify_queue_size must be >= 1")
        hello = hello_packet(name if name is not None else default_name())
        self._transport = transport
        self._address = address.strip()
        self._receiver = receiver
        self._control = control
        self._sender = sender
        self._hello: Packet = hello
        self._tick_interval = float(tick_interval)
        self._clock = clock
        self._on_event = on_event
        self._notify_queue_size = int(notify_queue_size)
        self._edit_enabled = edit_enabled

    def _edit_enabled_now(self) -> bool:
        value = self._edit_enabled
        if callable(value):
            try:
                value = value()
            except Exception:
                return False
        return bool(value)

    def _receiver_active(self) -> bool:
        active = getattr(self._receiver, "is_active", False)
        if callable(active):
            try:
                active = active()
            except Exception:
                return False
        return bool(active)

    def _dictation_busy(self) -> bool:
        for attr in ("dictation_busy", "busy"):
            try:
                value = getattr(self._control, attr, None)
            except Exception:
                value = None
            if value is not None:
                try:
                    if callable(value):
                        value = value()
                    if bool(value):
                        return True
                except Exception:
                    return False
        for attr in ("pipeline", "_pipeline"):
            try:
                pipeline = getattr(self._control, attr, None)
            except Exception:
                pipeline = None
            if pipeline is not None:
                try:
                    value = getattr(pipeline, "busy", False)
                    if callable(value):
                        value = value()
                    if bool(value):
                        return True
                except Exception:
                    return False
        return False

    def _emit(self, name: str, number: int = 0) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(name, int(number))
        except Exception:
            pass

    def _safe_force_release(self) -> None:
        force = getattr(self._control, "force_release", None)
        if force is not None:
            try:
                force()
            except Exception:
                pass
            return
        handler = getattr(self._control, "release", None)
        if handler is not None:
            try:
                handler()
            except Exception:
                pass

    async def _connect(self, on_packet: Callable[[bytes], None], on_disconnect: Callable[[], None]) -> int:
        return await self._transport.connect(self._address, on_packet, on_disconnect)

    async def run(self, stop_event: asyncio.Event) -> None:
        """Serve one connection. The caller scans again before the next one, because the
        Passport may have moved to another computer or opened its pairing window."""

        loop = asyncio.get_running_loop()
        if stop_event.is_set():
            return
        auth_error = False
        queue: "asyncio.Queue[bytes]" = asyncio.Queue(maxsize=self._notify_queue_size)
        disconnected = asyncio.Event()
        dropped = [0]

        def on_packet(data: Any) -> None:
            loop.call_soon_threadsafe(_enqueue_notification, data)

        def _enqueue_notification(data: Any) -> None:
            if not isinstance(data, (bytes, bytearray, memoryview)):
                dropped[0] += 1
                return
            item = bytes(data)
            if len(item) > MAX_NOTIFICATION_BYTES:
                dropped[0] += 1
                return
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                dropped[0] += 1

        def on_disconnect() -> None:
            loop.call_soon_threadsafe(disconnected.set)

        self._sender.bind(loop, self._transport)
        writer_task: Optional[asyncio.Task] = None
        connected = False
        try:
            mtu = await self._connect(on_packet, on_disconnect)
            connected = True
            self._emit("connected", mtu)
            self._sender.send(self._hello)
            edit_sent = False
            edit_opt_out = False
            if self._edit_enabled_now():
                self._sender.send(edit_enable_packet())
                edit_sent = True
            writer_task = asyncio.create_task(self._sender.writer())
            while (
                not stop_event.is_set()
                and not disconnected.is_set()
                and not self._sender.failed
            ):
                data: Optional[bytes] = None
                try:
                    data = await asyncio.wait_for(
                        queue.get(), timeout=self._tick_interval
                    )
                except asyncio.TimeoutError:
                    pass
                now = self._clock()
                try:
                    if data is not None and not self._receiver.feed(data, now):
                        self._emit("malformed", 1)
                    self._receiver.tick(now)
                except Exception as exc:
                    if _is_overlap_error(exc):
                        # A busy rejection is not a link failure; never tear
                        # down or invalidate the work already in flight.
                        self._emit("overlap_skipped", 1)
                    else:
                        self._emit("receive_error", 1)
                        self._emit("receive_error_type", _error_type_code(exc))
                        try:
                            self._receiver.disconnect(now)
                        except Exception:
                            pass
                        self._safe_force_release()
                if dropped[0]:
                    self._emit("notify_dropped", dropped[0])
                    dropped[0] = 0
                if self._sender.failed:
                    self._emit("send_error", self._sender.errors)
                    break
                edit_on = self._edit_enabled_now()
                if edit_on:
                    if not edit_sent:
                        self._sender.send(edit_enable_packet())
                        edit_sent = True
                    edit_opt_out = False
                elif edit_sent:
                    edit_opt_out = True
                if (
                    edit_opt_out
                    and not self._receiver_active()
                    and not self._dictation_busy()
                ):
                    break
                if data is not None:
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if is_auth_error(exc):
                auth_error = True
            else:
                self._emit("connect_error", _connect_reason_code(exc))
        finally:
            now = self._clock()
            try:
                self._receiver.disconnect(now)
            except Exception:
                pass
            self._safe_force_release()
            if writer_task is not None:
                writer_task.cancel()
                try:
                    await writer_task
                except (asyncio.CancelledError, Exception):
                    pass
            self._sender.unbind()
            try:
                await self._transport.disconnect()
            except Exception:
                pass
            if connected:
                self._emit("disconnected", 0)
            if auth_error:
                self._emit("not_paired", 1)


__all__ = [
    "BridgeRunner",
    "DEFAULT_NOTIFY_QUEUE",
    "DEFAULT_TICK_INTERVAL",
]
