"""Bleak Windows BLE transport, device selection and bounded outbound queue."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .protocol import Packet, encode_packet

SERVICE_UUID = "d9df0001-8fe2-4c23-ae2f-d0bbfb52bc30"
TX_UUID = "d9df0002-8fe2-4c23-ae2f-d0bbfb52bc30"
RX_UUID = "d9df0003-8fe2-4c23-ae2f-d0bbfb52bc30"
MIN_MTU = 131
MAX_NOTIFICATION_BYTES = 127
DEFAULT_SCAN_TIMEOUT = 5.0
MAX_SCAN_TIMEOUT = 60.0
MANUFACTURER_ID = 0xFFFF
ADVERTISEMENT_BYTES = 7
PAIRING_WINDOW_BIT = 0x01
ELSEWHERE_RESCAN_DELAY = 5.0
PAIRING_RESCAN_DELAY = 2.0


class BleError(RuntimeError):
    """Base error for BLE operations."""


class BleUnavailable(BleError):
    """Bleak or the BLE stack is unavailable."""


class BleDeviceError(BleError):
    """Explicit device selection failed."""


class BleDeviceNotFound(BleDeviceError):
    """The selected device is not advertising right now."""


class BleAuthError(BleError):
    """The bonded link needs authentication or pairing."""


class BlePairingError(BleAuthError):
    """Passkey pairing failed or was rejected."""


class BleMtuError(BleError):
    """The negotiated ATT MTU is too small for protocol packets."""


class BleNotConnected(BleError):
    """An outbound packet was requested while no link is active."""


@dataclass(frozen=True)
class PassportAdvertisement:
    pairing_window_open: bool
    active_address: Optional[str] = None


@dataclass(frozen=True)
class DeviceInfo:
    name: str
    address: str
    rssi: Optional[int] = None
    passport_advertisement: Optional[PassportAdvertisement] = None


def _rssi_value(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _canonical_address(address: str) -> str:
    return address.strip().replace("-", ":").upper()


def _format_little_endian_address(raw: bytes) -> str:
    return ":".join(f"{byte:02X}" for byte in reversed(bytes(raw)))


def parse_manufacturer_data(manufacturer_data: Any) -> Optional[PassportAdvertisement]:
    """Parse Passport's company 0xFFFF advertisement, or None when absent."""

    if not isinstance(manufacturer_data, dict):
        return None
    data: Any = None
    for key, value in manufacturer_data.items():
        if key == MANUFACTURER_ID:
            data = value
            break
    if data is None:
        return None
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError("manufacturer data must be bytes")
    raw = bytes(data)
    if len(raw) != ADVERTISEMENT_BYTES:
        raise ValueError("Passport manufacturer data must be 7 bytes")
    flags = raw[0]
    address_bytes = raw[1:7]
    active: Optional[str] = None
    if any(address_bytes):
        active = _format_little_endian_address(address_bytes)
    return PassportAdvertisement(
        pairing_window_open=bool(flags & PAIRING_WINDOW_BIT),
        active_address=active,
    )


def advertised_elsewhere(device: DeviceInfo, local_address: Optional[str]) -> bool:
    """True when the device advertises another active computer address."""

    if not isinstance(local_address, str) or not local_address.strip():
        return False
    advertisement = device.passport_advertisement
    if advertisement is None or not advertisement.active_address:
        return False
    return _canonical_address(advertisement.active_address) != _canonical_address(
        local_address
    )


def _format_adapter_address(value: Any) -> Optional[str]:
    if isinstance(value, str):
        parts = value.strip().replace("-", ":").split(":")
        if len(parts) == 6 and all(len(part) == 2 for part in parts):
            try:
                raw = bytes(int(part, 16) for part in parts)
            except ValueError:
                return None
            if any(raw):
                return _canonical_address(value)
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not (0 < value <= 0xFFFFFFFFFFFF):
        return None
    raw = int(value).to_bytes(6, "big")
    return ":".join(f"{byte:02X}" for byte in raw)


async def local_bluetooth_address(adapter_factory: Optional[Callable[[], Any]] = None) -> Optional[str]:
    """Read this computer's Bluetooth address through WinRT BluetoothAdapter."""

    try:
        if adapter_factory is None:
            from winrt.windows.devices.bluetooth import BluetoothAdapter  # type: ignore

            adapter_factory = lambda: BluetoothAdapter.get_default_async()
        adapter = await _maybe_await(adapter_factory())
        if adapter is None:
            return None
        for name in ("bluetooth_address", "address"):
            if hasattr(adapter, name):
                formatted = _format_adapter_address(getattr(adapter, name))
                if formatted is not None:
                    return formatted
        return None
    except Exception:
        return None


def _normalize_found(found: Any) -> List[DeviceInfo]:
    items: List[Tuple[Any, Any]] = []
    if isinstance(found, dict):
        for value in found.values():
            if isinstance(value, (tuple, list)) and len(value) == 2:
                items.append((value[0], value[1]))
            else:
                items.append((value, None))
    elif isinstance(found, Iterable) and not isinstance(found, (str, bytes, bytearray)):
        for value in found:
            if isinstance(value, (tuple, list)) and len(value) == 2:
                items.append((value[0], value[1]))
            else:
                items.append((value, None))
    result: List[DeviceInfo] = []
    seen = set()
    for device, adv in items:
        address = getattr(device, "address", None)
        if not isinstance(address, str) or not address.strip():
            continue
        key = address.strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        name = getattr(device, "name", None)
        if not isinstance(name, str):
            name = ""
        rssi = getattr(adv, "rssi", None)
        if rssi is None:
            rssi = getattr(device, "rssi", None)
        advertisement = None
        manufacturer_data = getattr(adv, "manufacturer_data", None) if adv is not None else None
        try:
            advertisement = parse_manufacturer_data(manufacturer_data)
        except ValueError:
            advertisement = None
        result.append(
            DeviceInfo(
                name=name.strip(),
                address=address.strip(),
                rssi=_rssi_value(rssi),
                passport_advertisement=advertisement,
            )
        )
    result.sort(key=lambda d: (d.name.casefold(), d.address.casefold()))
    return result


async def discover_devices(
    timeout: float = DEFAULT_SCAN_TIMEOUT,
    *,
    stop_when: Optional[Callable[[DeviceInfo], bool]] = None,
) -> List[DeviceInfo]:
    """Scan for the whole timeout, or only until stop_when accepts a device."""

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("scan timeout must be numeric")
    timeout = float(timeout)
    if not (0.0 < timeout <= MAX_SCAN_TIMEOUT):
        raise ValueError("scan timeout out of range")
    try:
        import bleak  # type: ignore
    except Exception as exc:
        raise BleUnavailable("bleak is not installed") from exc
    scanner = getattr(bleak, "BleakScanner", None)
    if scanner is None or not hasattr(scanner, "discover"):
        raise BleUnavailable("BleakScanner is unavailable")
    try:
        if stop_when is None:
            return _normalize_found(
                await scanner.discover(timeout=timeout, return_adv=True)
            )
        accepted = asyncio.Event()

        def on_detection(device: Any, adv: Any) -> None:
            if any(stop_when(info) for info in _normalize_found([(device, adv)])):
                accepted.set()

        async with scanner(detection_callback=on_detection) as active:
            try:
                await asyncio.wait_for(accepted.wait(), timeout)
            except asyncio.TimeoutError:
                pass
            return _normalize_found(active.discovered_devices_and_advertisement_data)
    except Exception as exc:
        raise BleUnavailable("BLE scan failed") from exc


def select_device(devices: Sequence[DeviceInfo], selector: str) -> DeviceInfo:
    if not isinstance(selector, str) or not selector.strip():
        raise BleDeviceError("explicit device selection is required")
    wanted = selector.strip().casefold()
    items = list(devices or [])
    by_address = [d for d in items if d.address.strip().casefold() == wanted]
    if len(by_address) == 1:
        return by_address[0]
    if len(by_address) > 1:
        raise BleDeviceError("device selection is ambiguous")
    by_name = [d for d in items if d.name.strip().casefold() == wanted]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise BleDeviceError("device name matches multiple devices; select by address")
    raise BleDeviceNotFound("selected BLE device was not found")


def is_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, BleAuthError):
        return True
    name = type(exc).__name__.casefold()
    text = str(exc).casefold()
    tokens = (
        "authenticat",
        "insufficient encryption",
        "insufficient authentication",
        "not bonded",
        "not paired",
        "pairing",
        "passkey",
        "security",
        "access denied",
        "0x80070005",
    )
    if any(token in text for token in tokens):
        return True
    return "auth" in name or "pair" in name


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _safe_disconnect(client: Any) -> None:
    if client is None:
        return
    disconnect = getattr(client, "disconnect", None)
    if disconnect is None:
        return
    try:
        await _maybe_await(disconnect())
    except Exception:
        pass


class BleakTransport:
    """Async GATT transport with passkey pairing on authentication failure."""

    def __init__(
        self,
        *,
        client_factory: Optional[Callable[..., Any]] = None,
        bleak_module: Any = None,
        mtu_wait_s: float = 3.0,
    ) -> None:
        self._client_factory = client_factory
        self._mtu_wait_s = mtu_wait_s
        self._bleak = bleak_module
        if self._client_factory is None and self._bleak is None:
            try:
                import bleak as _bleak  # type: ignore
            except Exception as exc:
                raise BleUnavailable("bleak is not installed") from exc
            self._bleak = _bleak
        self._client: Any = None
        self._on_packet: Optional[Callable[[bytes], None]] = None
        self._on_disconnect: Optional[Callable[[], None]] = None
        self._closing = False

    def _make_client(self, address: str, disconnected_callback: Callable[..., None]) -> Any:
        if self._client_factory is not None:
            try:
                return self._client_factory(
                    address, disconnected_callback=disconnected_callback
                )
            except TypeError:
                return self._client_factory(address)
        factory = getattr(self._bleak, "BleakClient", None)
        if factory is None:
            raise BleUnavailable("BleakClient is unavailable")
        return factory(address, disconnected_callback=disconnected_callback)

    def _notify(self, _sender: Any, data: Any) -> None:
        callback = self._on_packet
        if callback is None:
            return
        try:
            if not isinstance(data, (bytes, bytearray, memoryview)):
                return
            callback(bytes(data))
        except Exception:
            pass

    async def pair(self, address: str) -> None:
        client = self._make_client(address, lambda _client: None)
        pair_fn = getattr(client, "pair", None)
        if pair_fn is None:
            await _safe_disconnect(client)
            raise BlePairingError("BLE backend cannot pair")
        try:
            try:
                result = await _maybe_await(pair_fn())
            except Exception:
                await _maybe_await(client.connect())
                result = await _maybe_await(pair_fn())
            if result is False:
                raise BlePairingError("BLE pairing was rejected")
        except BlePairingError:
            raise
        except Exception as exc:
            raise BlePairingError("BLE pairing failed") from exc
        finally:
            await _safe_disconnect(client)

    async def connect(
        self,
        address: str,
        on_packet: Callable[[bytes], None],
        on_disconnect: Callable[[], None],
    ) -> int:
        self._closing = False
        self._on_packet = on_packet
        self._on_disconnect = on_disconnect
        client: Any = None

        def disconnected_callback(_client: Any = None) -> None:
            if self._closing or self._client is not client:
                return
            callback = self._on_disconnect
            if callback is not None:
                try:
                    callback()
                except Exception:
                    pass

        try:
            client = self._make_client(address, disconnected_callback)
            self._client = client
            result = await _maybe_await(client.connect())
            if result is False:
                raise BleError("BLE connection failed")
            start_notify = getattr(client, "start_notify", None)
            if start_notify is None:
                raise BleError("BLE notify characteristic is unavailable")
            await _maybe_await(start_notify(TX_UUID, self._notify))
            return await self._negotiated_mtu(client)
        except BaseException:
            if self._client is client:
                self._client = None
            self._on_packet = None
            self._on_disconnect = None
            await _safe_disconnect(client)
            raise

    async def _negotiated_mtu(self, client: Any) -> int:
        """Windows reports the default MTU until its exchange completes after connect."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._mtu_wait_s
        while True:
            mtu = client.mtu_size
            if isinstance(mtu, int) and not isinstance(mtu, bool) and mtu >= MIN_MTU:
                return mtu
            if loop.time() >= deadline:
                raise BleMtuError("BLE MTU below protocol minimum")
            await asyncio.sleep(0.05)

    async def send(self, data: bytes) -> None:
        client = self._client
        if client is None:
            raise BleNotConnected("BLE link is not connected")
        if getattr(client, "is_connected", True) is False:
            raise BleNotConnected("BLE link is not connected")
        try:
            await _maybe_await(client.write_gatt_char(RX_UUID, data, response=True))
        except BleError:
            raise
        except Exception as exc:
            raise BleError("BLE write failed") from exc

    async def disconnect(self) -> None:
        self._closing = True
        client = self._client
        self._client = None
        self._on_packet = None
        self._on_disconnect = None
        if client is None:
            return
        stop_notify = getattr(client, "stop_notify", None)
        if stop_notify is not None and getattr(client, "is_connected", False):
            try:
                await _maybe_await(stop_notify(TX_UUID))
            except Exception:
                pass
        await _safe_disconnect(client)

    @property
    def connected(self) -> bool:
        client = self._client
        return client is not None and bool(getattr(client, "is_connected", True))


class BleSender:
    """Synchronous packet send facade over a single bounded async writer."""

    def __init__(self, *, max_queue: int = 256) -> None:
        if isinstance(max_queue, bool) or not isinstance(max_queue, int) or max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        self._max_queue = int(max_queue)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._transport: Any = None
        self._queue: Optional["asyncio.Queue[bytes]"] = None
        self._failed = False
        self.dropped = 0
        self.sent = 0
        self.errors = 0

    def bind(self, loop: asyncio.AbstractEventLoop, transport: Any) -> None:
        self._loop = loop
        self._transport = transport
        self._queue = asyncio.Queue(maxsize=self._max_queue)
        self._failed = False

    def unbind(self) -> None:
        self._loop = None
        self._transport = None
        self._queue = None

    @property
    def failed(self) -> bool:
        return self._failed

    @property
    def attached(self) -> bool:
        return self._loop is not None and self._queue is not None

    def send(self, packet: Any) -> None:
        data = encode_packet(packet) if isinstance(packet, Packet) else bytes(packet)
        loop = self._loop
        queue = self._queue
        if loop is None or queue is None or loop.is_closed():
            raise BleNotConnected("BLE link is not connected")
        try:
            loop.call_soon_threadsafe(self._enqueue, queue, data)
        except RuntimeError as exc:
            raise BleNotConnected("BLE link is not connected") from exc

    def _enqueue(self, queue: "asyncio.Queue[bytes]", data: bytes) -> None:
        if self._queue is not queue:
            return
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            self.dropped += 1

    async def writer(self) -> None:
        while True:
            queue = self._queue
            if queue is None:
                return
            data = await queue.get()
            try:
                transport = self._transport
                if transport is None:
                    raise BleNotConnected("BLE link is not connected")
                await transport.send(data)
                self.sent += 1
            except Exception:
                self.errors += 1
                self._failed = True
                return
            finally:
                queue.task_done()


__all__ = [
    "ADVERTISEMENT_BYTES",
    "BleAuthError",
    "BleDeviceError",
    "BleError",
    "BleMtuError",
    "BleNotConnected",
    "BlePairingError",
    "BleSender",
    "BleUnavailable",
    "BleakTransport",
    "DeviceInfo",
    "ELSEWHERE_RESCAN_DELAY",
    "MANUFACTURER_ID",
    "MAX_NOTIFICATION_BYTES",
    "MIN_MTU",
    "PAIRING_RESCAN_DELAY",
    "PAIRING_WINDOW_BIT",
    "PassportAdvertisement",
    "RX_UUID",
    "SERVICE_UUID",
    "TX_UUID",
    "advertised_elsewhere",
    "discover_devices",
    "is_auth_error",
    "local_bluetooth_address",
    "parse_manufacturer_data",
    "select_device",
]
