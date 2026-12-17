"""Passport pairing window discovery and WinRT passkey pairing."""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, List, Optional, Tuple

from .ble import SERVICE_UUID, PassportAdvertisement, parse_manufacturer_data

DEFAULT_SCAN_TIMEOUT = 5.0
MAX_SCAN_TIMEOUT = 60.0
PIN_DIGITS = 6

_ADDRESS_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")


class PairingError(RuntimeError):
    """Base error for Passport pairing."""


class PairingUnavailable(PairingError):
    """Bleak or WinRT Bluetooth APIs are unavailable."""


class PairOutcome(str, Enum):
    PAIRED = "paired"
    ALREADY_PAIRED = "already_paired"
    REJECTED = "rejected"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class PairingDevice:
    name: str
    address: str
    rssi: Optional[int]
    active_address: Optional[str] = None


def parse_address(address: Any) -> int:
    if not isinstance(address, str):
        raise ValueError("Bluetooth address must be a string")
    text = address.strip()
    if not _ADDRESS_RE.match(text):
        raise ValueError("invalid Bluetooth address")
    return int(text.replace(":", ""), 16)


def clean_pin(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if (
        len(text) != PIN_DIGITS
        or not text.isascii()
        or not text.isdigit()
    ):
        return None
    return text


def _normalize_status_name(value: Any) -> str:
    name = getattr(value, "name", None)
    if not isinstance(name, str) or not name:
        text = str(value)
        name = text.rsplit(".", 1)[-1]
    else:
        name = name.rsplit(".", 1)[-1]
    return re.sub(r"[^A-Z0-9]", "", name.upper())


_STATUS_BY_NAME = {
    "PAIRED": PairOutcome.PAIRED,
    "ALREADYPAIRED": PairOutcome.ALREADY_PAIRED,
    "AUTHENTICATIONFAILURE": PairOutcome.REJECTED,
    "CONNECTIONREJECTED": PairOutcome.REJECTED,
    "ACCESSDENIED": PairOutcome.REJECTED,
    "NOTALLOWED": PairOutcome.REJECTED,
    "TIMEOUT": PairOutcome.TIMED_OUT,
    "AUTHENTICATIONTIMEOUT": PairOutcome.TIMED_OUT,
    "CANCELLED": PairOutcome.CANCELLED,
    "CANCELED": PairOutcome.CANCELLED,
    "NOTREADY": PairOutcome.FAILED,
    "NORESPONDER": PairOutcome.FAILED,
    "TOOMANYCONNECTIONS": PairOutcome.FAILED,
    "HARDWAREFAILURE": PairOutcome.FAILED,
    "AUTHENTICATIONPROTOCOLMISMATCH": PairOutcome.FAILED,
    "OTHERFAILURE": PairOutcome.FAILED,
    "FAILED": PairOutcome.FAILED,
}

_STATUS_BY_INT = {
    0: PairOutcome.PAIRED,
    1: PairOutcome.FAILED,
    2: PairOutcome.REJECTED,
    3: PairOutcome.FAILED,
    4: PairOutcome.REJECTED,
    5: PairOutcome.REJECTED,
    6: PairOutcome.ALREADY_PAIRED,
    7: PairOutcome.REJECTED,
    8: PairOutcome.FAILED,
    9: PairOutcome.FAILED,
    10: PairOutcome.TIMED_OUT,
    11: PairOutcome.TIMED_OUT,
    12: PairOutcome.FAILED,
    13: PairOutcome.FAILED,
}


def map_pairing_status(status: Any) -> PairOutcome:
    """Map a WinRT DevicePairingResultStatus to a clear outcome."""

    if status is None or isinstance(status, bool):
        return PairOutcome.FAILED
    normalized = _normalize_status_name(status)
    outcome = _STATUS_BY_NAME.get(normalized)
    if outcome is not None:
        return outcome
    value = getattr(status, "value", status)
    if isinstance(value, bool):
        return PairOutcome.FAILED
    try:
        number = int(value)
    except (TypeError, ValueError):
        return PairOutcome.FAILED
    return _STATUS_BY_INT.get(number, PairOutcome.FAILED)


async def _resolve(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _advertisement_matches(adv: Any) -> Optional[PassportAdvertisement]:
    if adv is None:
        return None
    uuids = getattr(adv, "service_uuids", None)
    if uuids is None or isinstance(uuids, (str, bytes, bytearray)):
        return None
    try:
        advertised = {str(item).strip().casefold() for item in uuids}
    except TypeError:
        return None
    if SERVICE_UUID.casefold() not in advertised:
        return None
    try:
        parsed = parse_manufacturer_data(getattr(adv, "manufacturer_data", None))
    except ValueError:
        return None
    if parsed is None or not parsed.pairing_window_open:
        return None
    return parsed


def _rssi_value(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _normalize_found(found: Any) -> List[PairingDevice]:
    entries: List[Tuple[Any, Any]] = []
    if isinstance(found, dict):
        for value in found.values():
            if isinstance(value, (tuple, list)) and len(value) == 2:
                entries.append((value[0], value[1]))
            else:
                entries.append((value, None))
    else:
        try:
            values = list(found)
        except TypeError:
            return []
        for value in values:
            if isinstance(value, (tuple, list)) and len(value) == 2:
                entries.append((value[0], value[1]))
            else:
                entries.append((value, None))
    result: List[PairingDevice] = []
    seen = set()
    for device, adv in entries:
        if device is None:
            continue
        address = getattr(device, "address", None)
        if not isinstance(address, str) or not address.strip():
            continue
        key = address.strip().casefold()
        if key in seen:
            continue
        parsed = _advertisement_matches(adv)
        if parsed is None:
            continue
        seen.add(key)
        name = getattr(device, "name", None)
        if not isinstance(name, str):
            name = ""
        if not name.strip():
            local_name = getattr(adv, "local_name", None)
            if isinstance(local_name, str):
                name = local_name
        rssi = getattr(adv, "rssi", None)
        if rssi is None:
            rssi = getattr(device, "rssi", None)
        result.append(
            PairingDevice(
                name=name.strip(),
                address=address.strip(),
                rssi=_rssi_value(rssi),
                active_address=parsed.active_address,
            )
        )
    result.sort(
        key=lambda d: (
            d.rssi is None,
            -(d.rssi if d.rssi is not None else 0),
            d.name.casefold(),
            d.address.casefold(),
        )
    )
    return result


def _load_bleak(bleak_module: Any) -> Any:
    if bleak_module is not None:
        return bleak_module
    try:
        import bleak  # type: ignore
    except Exception as exc:
        raise PairingUnavailable("bleak is not installed") from exc
    return bleak


def _load_bluetooth(module: Any) -> Any:
    if module is not None:
        return module
    try:
        import winrt.windows.devices.bluetooth as bluetooth  # type: ignore
    except Exception as exc:
        raise PairingUnavailable("WinRT Bluetooth is unavailable") from exc
    return bluetooth


def _load_enumeration(module: Any) -> Any:
    if module is not None:
        return module
    try:
        import winrt.windows.devices.enumeration as enumeration  # type: ignore
    except Exception as exc:
        raise PairingUnavailable("WinRT enumeration is unavailable") from exc
    return enumeration


async def scan_for_pairing(
    timeout: float = DEFAULT_SCAN_TIMEOUT,
    *,
    bleak_module: Any = None,
) -> List[PairingDevice]:
    """Scan for Passports advertising the service with the pairing window open."""

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("scan timeout must be numeric")
    timeout = float(timeout)
    if not (0.0 < timeout <= MAX_SCAN_TIMEOUT):
        raise ValueError("scan timeout out of range")
    bleak = _load_bleak(bleak_module)
    scanner = getattr(bleak, "BleakScanner", None)
    if scanner is None or not hasattr(scanner, "discover"):
        raise PairingUnavailable("BleakScanner is unavailable")
    try:
        try:
            found = await _resolve(
                scanner.discover(timeout=timeout, return_adv=True)
            )
        except TypeError:
            found = await _resolve(scanner.discover(timeout=timeout))
    except PairingError:
        raise
    except Exception as exc:
        raise PairingError("Bluetooth scan failed") from exc
    return _normalize_found(found)


def _get_from_address_async(bluetooth: Any) -> Any:
    try:
        return bluetooth.BluetoothLEDevice.from_bluetooth_address_async
    except AttributeError as exc:
        raise PairingUnavailable("BluetoothLEDevice is unavailable") from exc


async def _close_device(device: Any) -> None:
    try:
        await _resolve(device.close())
    except Exception:
        pass


async def pair(
    address: str,
    get_code: Callable[[], Optional[str]],
    *,
    winrt_bluetooth: Any = None,
    winrt_enumeration: Any = None,
) -> PairOutcome:
    """Pair with the Passport through WinRT.

    The Passport shows its code only after Windows starts pairing, so get_code is called at
    that moment, on a WinRT thread, and may block while the user types. A pairing that Windows
    still remembers is removed first: the Passport accepts only fresh pairings in its window.
    """

    if not callable(get_code):
        raise ValueError("get_code must be callable")
    address_int = parse_address(address)
    bluetooth = _load_bluetooth(winrt_bluetooth)
    enumeration = _load_enumeration(winrt_enumeration)
    from_async = _get_from_address_async(bluetooth)
    try:
        provide_pin = enumeration.DevicePairingKinds.PROVIDE_PIN
        protection_level = (
            enumeration.DevicePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION
        )
    except AttributeError as exc:
        raise PairingUnavailable("device pairing enums are unavailable") from exc

    device: Any = None
    custom: Any = None
    token: Any = None
    registered = False
    state = {"cancelled": False, "failed": False}

    try:
        for attempt in range(2):
            try:
                device = await _resolve(from_async(address_int))
            except Exception:
                return PairOutcome.FAILED
            if device is None:
                return PairOutcome.FAILED
            try:
                pairing_info = device.device_information.pairing
                if not pairing_info.is_paired:
                    custom = pairing_info.custom
                    break
                if attempt == 1:
                    return PairOutcome.ALREADY_PAIRED
                await _resolve(pairing_info.unpair_async())
            except Exception:
                return PairOutcome.FAILED
            await _close_device(device)
            device = None
        if custom is None:
            return PairOutcome.FAILED

        def on_pairing_requested(sender: Any, args: Any) -> None:
            deferral: Any = None
            try:
                deferral = args.get_deferral()
                try:
                    raw_code = get_code()
                except Exception:
                    state["failed"] = True
                    return
                code = clean_pin(raw_code)
                if code is None:
                    state["cancelled"] = True
                    return
                args.accept_with_pin(code)
            except Exception:
                state["failed"] = True
            finally:
                if deferral is not None:
                    try:
                        deferral.complete()
                    except Exception:
                        pass

        try:
            token = custom.add_pairing_requested(on_pairing_requested)
            registered = True
        except Exception:
            return PairOutcome.FAILED

        try:
            result = await _resolve(
                custom.pair_async(provide_pin, protection_level)
            )
        except asyncio.CancelledError:
            return PairOutcome.CANCELLED
        except Exception:
            if state["cancelled"]:
                return PairOutcome.CANCELLED
            return PairOutcome.FAILED
        if state["cancelled"]:
            return PairOutcome.CANCELLED
        if state["failed"]:
            return PairOutcome.FAILED
        if result is None:
            return PairOutcome.FAILED
        try:
            status = result.status
        except AttributeError:
            return PairOutcome.FAILED
        return map_pairing_status(status)
    finally:
        if custom is not None and registered:
            try:
                custom.remove_pairing_requested(token)
            except Exception:
                pass
        if device is not None:
            await _close_device(device)


__all__ = [
    "DEFAULT_SCAN_TIMEOUT",
    "MAX_SCAN_TIMEOUT",
    "PairOutcome",
    "PairingDevice",
    "PairingError",
    "PairingUnavailable",
    "clean_pin",
    "map_pairing_status",
    "pair",
    "parse_address",
    "scan_for_pairing",
]
