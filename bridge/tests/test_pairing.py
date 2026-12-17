import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from enum import Enum
from types import SimpleNamespace

from bridge.ble import MANUFACTURER_ID as COMPANY_ID, SERVICE_UUID
from bridge.pairing import (
    PairOutcome,
    PairingDevice,
    PairingError,
    PairingUnavailable,
    clean_pin,
    map_pairing_status,
    pair,
    parse_address,
    scan_for_pairing,
)


PAYLOAD_OPEN = bytes([0x01, 0xFF, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA])
PAYLOAD_CLOSED = bytes([0x00, 0xFF, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA])
PAYLOAD_NO_ACTIVE = bytes([0x01, 0, 0, 0, 0, 0, 0])


class AddressAndPinTests(unittest.TestCase):
    def test_parse_address(self):
        self.assertEqual(parse_address("AA:BB:CC:DD:EE:FF"), 0xAABBCCDDEEFF)
        self.assertEqual(parse_address(" aa:bb:cc:dd:ee:01 "), 0xAABBCCDDEE01)

    def test_parse_address_rejects_invalid(self):
        for value in (
            None,
            5,
            "",
            "AA:BB:CC:DD:EE",
            "AA:BB:CC:DD:EE:FF:00",
            "AA-BB-CC-DD-EE-FF",
            "GG:BB:CC:DD:EE:FF",
            "AABBCCDDEEFF",
        ):
            with self.assertRaises(ValueError):
                parse_address(value)

    def test_clean_pin(self):
        self.assertEqual(clean_pin("123456"), "123456")
        self.assertEqual(clean_pin(" 123456 "), "123456")
        self.assertEqual(clean_pin(123456), "123456")
        for value in (
            None,
            True,
            12345,
            "",
            "12345",
            "1234567",
            "12345a",
            "123 456",
            "\uff11\uff12\uff13\uff14\uff15\uff16",
        ):
            self.assertIsNone(clean_pin(value), value)


class FakePairingStatus(Enum):
    PAIRED = 0
    ALREADY_PAIRED = 6
    AUTHENTICATION_FAILURE = 5
    TIMEOUT = 10
    FAILED = 2
    CANCELLED = 14


class StatusMappingTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(map_pairing_status(FakePairingStatus.PAIRED), PairOutcome.PAIRED)
        self.assertEqual(
            map_pairing_status(FakePairingStatus.ALREADY_PAIRED),
            PairOutcome.ALREADY_PAIRED,
        )
        self.assertEqual(
            map_pairing_status(FakePairingStatus.AUTHENTICATION_FAILURE),
            PairOutcome.REJECTED,
        )
        self.assertEqual(
            map_pairing_status(FakePairingStatus.TIMEOUT), PairOutcome.TIMED_OUT
        )
        self.assertEqual(
            map_pairing_status(FakePairingStatus.CANCELLED), PairOutcome.CANCELLED
        )
        self.assertEqual(
            map_pairing_status(SimpleNamespace(name="ConnectionRejected")),
            PairOutcome.REJECTED,
        )
        self.assertEqual(
            map_pairing_status(SimpleNamespace(name="DevicePairingResultStatus.AlreadyPaired")),
            PairOutcome.ALREADY_PAIRED,
        )
        self.assertEqual(
            map_pairing_status(SimpleNamespace(name="AuthenticationTimeout")),
            PairOutcome.TIMED_OUT,
        )
        self.assertEqual(
            map_pairing_status(SimpleNamespace(name="AccessDenied")),
            PairOutcome.REJECTED,
        )
        self.assertEqual(
            map_pairing_status(SimpleNamespace(name="OtherFailure")),
            PairOutcome.FAILED,
        )

    def test_integers_and_unknown(self):
        self.assertEqual(map_pairing_status(0), PairOutcome.PAIRED)
        self.assertEqual(map_pairing_status(6), PairOutcome.ALREADY_PAIRED)
        for value in (2, 4, 5, 7):
            self.assertEqual(map_pairing_status(value), PairOutcome.REJECTED)
        for value in (10, 11):
            self.assertEqual(map_pairing_status(value), PairOutcome.TIMED_OUT)
        for value in (1, 3, 8, 9, 12, 13, 99, -1):
            self.assertEqual(map_pairing_status(value), PairOutcome.FAILED)
        self.assertEqual(map_pairing_status(None), PairOutcome.FAILED)
        self.assertEqual(map_pairing_status(True), PairOutcome.FAILED)
        self.assertEqual(map_pairing_status("nonsense"), PairOutcome.FAILED)


class FakeScanner:
    result = {}
    calls = []
    error = None

    @classmethod
    async def discover(cls, **kwargs):
        cls.calls.append(kwargs)
        if cls.error is not None:
            raise cls.error
        return cls.result


class ScanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeScanner.calls = []
        FakeScanner.error = None
        FakeScanner.result = {}
        self.bleak = SimpleNamespace(BleakScanner=FakeScanner)

    async def test_filters_service_company_and_flag(self):
        def adv(services, manufacturer, rssi=-50, local_name=None):
            return SimpleNamespace(
                service_uuids=services,
                manufacturer_data=manufacturer,
                rssi=rssi,
                local_name=local_name,
            )

        dev_open = SimpleNamespace(address="AA:BB:CC:DD:EE:01", name="Passport Minutes")
        dev_lower = SimpleNamespace(address="AA:BB:CC:DD:EE:02", name="")
        dev_closed = SimpleNamespace(address="AA:BB:CC:DD:EE:03", name="Passport Minutes")
        dev_other_service = SimpleNamespace(address="AA:BB:CC:DD:EE:04", name="Passport Minutes")
        dev_wrong_company = SimpleNamespace(address="AA:BB:CC:DD:EE:05", name="Passport Minutes")
        dev_bad_payload = SimpleNamespace(address="AA:BB:CC:DD:EE:06", name="Passport Minutes")
        dev_dup = SimpleNamespace(address="aa:bb:cc:dd:ee:01", name="Duplicate")
        FakeScanner.result = {
            "open": (dev_open, adv([SERVICE_UUID.upper()], {COMPANY_ID: PAYLOAD_OPEN}, -60)),
            "lower": (
                dev_lower,
                adv([SERVICE_UUID], {COMPANY_ID: PAYLOAD_NO_ACTIVE}, -40, "Passport Minutes"),
            ),
            "closed": (dev_closed, adv([SERVICE_UUID], {COMPANY_ID: PAYLOAD_CLOSED}, -30)),
            "other": (
                dev_other_service,
                adv(["0000180f-0000-1000-8000-00805f9b34fb"], {COMPANY_ID: PAYLOAD_OPEN}, -20),
            ),
            "wrong": (
                dev_wrong_company,
                adv([SERVICE_UUID], {0x1234: PAYLOAD_OPEN}, -10),
            ),
            "bad": (
                dev_bad_payload,
                adv([SERVICE_UUID], {COMPANY_ID: b"\x01"}, -10),
            ),
            "dup": (dev_dup, adv([SERVICE_UUID], {COMPANY_ID: PAYLOAD_OPEN}, -70)),
        }
        devices = await scan_for_pairing(1.5, bleak_module=self.bleak)
        self.assertEqual(FakeScanner.calls, [{"timeout": 1.5, "return_adv": True}])
        self.assertEqual(
            devices,
            [
                PairingDevice(
                    name="Passport Minutes",
                    address="AA:BB:CC:DD:EE:02",
                    rssi=-40,
                    active_address=None,
                ),
                PairingDevice(
                    name="Passport Minutes",
                    address="AA:BB:CC:DD:EE:01",
                    rssi=-60,
                    active_address="AA:BB:CC:DD:EE:FF",
                ),
            ],
        )

    async def test_timeout_validation(self):
        for timeout in (0, -1, 61, True, "5", None):
            with self.assertRaises(ValueError):
                await scan_for_pairing(timeout, bleak_module=self.bleak)
        self.assertEqual(FakeScanner.calls, [])

    async def test_missing_bleak_and_scan_error(self):
        with self.assertRaises(PairingUnavailable):
            await scan_for_pairing(1.0, bleak_module=SimpleNamespace())
        FakeScanner.error = RuntimeError("adapter off")
        with self.assertRaises(PairingError):
            await scan_for_pairing(1.0, bleak_module=self.bleak)

    async def test_bleak_without_return_adv(self):
        class OldScanner:
            calls = []

            @classmethod
            async def discover(cls, timeout=None, return_adv=False):
                cls.calls.append((timeout, return_adv))
                if return_adv:
                    raise TypeError("no return_adv")
                dev = SimpleNamespace(address="AA:BB:CC:DD:EE:07", name="Passport Minutes")
                adv = SimpleNamespace(
                    service_uuids=[SERVICE_UUID],
                    manufacturer_data={COMPANY_ID: PAYLOAD_OPEN},
                    rssi=-45,
                    local_name=None,
                )
                return [(dev, adv)]

        devices = await scan_for_pairing(
            2.0, bleak_module=SimpleNamespace(BleakScanner=OldScanner)
        )
        self.assertEqual(OldScanner.calls, [(2.0, True), (2.0, False)])
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].address, "AA:BB:CC:DD:EE:07")


class FakeDeferral:
    def __init__(self):
        self.completed = 0

    def complete(self):
        self.completed += 1


class FakeArgs:
    def __init__(self):
        self.deferral = FakeDeferral()
        self.pins = []
        self.accept_error = None

    def get_deferral(self):
        return self.deferral

    def accept_with_pin(self, pin):
        if self.accept_error is not None:
            raise self.accept_error
        self.pins.append(pin)


class FakeCustomPairing:
    def __init__(self, status=FakePairingStatus.PAIRED, error=None, args_error=None):
        self.status = status
        self.error = error
        self.args_error = args_error
        self.handler = None
        self.handler_removed = []
        self.pair_calls = []
        self.added = 0
        self.args = FakeArgs()
        self.args.accept_error = args_error

    def add_pairing_requested(self, handler):
        self.added += 1
        self.handler = handler
        return "token-1"

    def remove_pairing_requested(self, token):
        self.handler_removed.append(token)
        self.handler = None

    async def pair_async(self, kinds, protection_level):
        self.pair_calls.append((kinds, protection_level))
        if self.handler is not None:
            self.handler(self, self.args)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(status=self.status)


class FakeDevice:
    def __init__(self, pairing):
        self.device_information = SimpleNamespace(pairing=pairing)
        self.closed = 0

    def close(self):
        self.closed += 1


class FakeBluetoothModule:
    def __init__(self, device=None, error=None):
        self.device = device
        self.error = error
        self.calls = []
        outer = self

        class BluetoothLEDevice:
            @staticmethod
            async def from_bluetooth_address_async(address):
                outer.calls.append(address)
                if outer.error is not None:
                    raise outer.error
                return outer.device

        self.BluetoothLEDevice = BluetoothLEDevice


class FakePairingKinds(Enum):
    PROVIDE_PIN = 4


class FakePairingProtectionLevel(Enum):
    ENCRYPTION_AND_AUTHENTICATION = 3


FAKE_ENUMERATION = SimpleNamespace(
    DevicePairingKinds=FakePairingKinds,
    DevicePairingProtectionLevel=FakePairingProtectionLevel,
)


def pairing_device(custom, is_paired=False, unpair_async=None):
    pairing = SimpleNamespace(is_paired=is_paired, custom=custom)
    if unpair_async is not None:
        pairing.unpair_async = unpair_async
    return FakeDevice(pairing)


class PairTests(unittest.IsolatedAsyncioTestCase):
    async def test_pair_success_uses_pin_and_cleans_up(self):
        custom = FakeCustomPairing(FakePairingStatus.PAIRED)
        device = pairing_device(custom)
        bluetooth = FakeBluetoothModule(device)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: " 654321 ",
            winrt_bluetooth=bluetooth,
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.PAIRED)
        self.assertEqual(outcome.value, "paired")
        self.assertEqual(bluetooth.calls, [0xAABBCCDDEEFF])
        self.assertEqual(
            custom.pair_calls,
            [
                (
                    FakePairingKinds.PROVIDE_PIN,
                    FakePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION,
                )
            ],
        )
        self.assertEqual(custom.args.pins, ["654321"])
        self.assertEqual(custom.args.deferral.completed, 1)
        self.assertEqual(custom.handler_removed, ["token-1"])
        self.assertEqual(device.closed, 1)

    async def test_pair_passes_protection_level_enum_not_string(self):
        custom = FakeCustomPairing(FakePairingStatus.PAIRED)
        device = pairing_device(custom)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.PAIRED)
        self.assertEqual(len(custom.pair_calls), 1)
        kinds, protection_level = custom.pair_calls[0]
        self.assertIs(kinds, FakePairingKinds.PROVIDE_PIN)
        self.assertIsInstance(protection_level, FakePairingProtectionLevel)
        self.assertNotIsInstance(protection_level, str)
        self.assertEqual(
            protection_level,
            FakePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION,
        )

    async def test_cancel_when_code_missing_or_invalid(self):
        for raw in (None, "", "12345", "12a456", 12345):
            custom = FakeCustomPairing(FakePairingStatus.FAILED)
            device = pairing_device(custom)
            bluetooth = FakeBluetoothModule(device)
            outcome = await pair(
                "AA:BB:CC:DD:EE:FF",
                lambda value=raw: value,
                winrt_bluetooth=bluetooth,
                winrt_enumeration=FAKE_ENUMERATION,
            )
            self.assertEqual(outcome, PairOutcome.CANCELLED, raw)
            self.assertEqual(custom.args.pins, [])
            self.assertEqual(custom.args.deferral.completed, 1)
            self.assertEqual(custom.handler_removed, ["token-1"])
            self.assertEqual(device.closed, 1)

    async def test_get_code_error_is_failed(self):
        custom = FakeCustomPairing(FakePairingStatus.PAIRED)
        device = pairing_device(custom)
        bluetooth = FakeBluetoothModule(device)

        def boom():
            raise RuntimeError("window closed")

        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            boom,
            winrt_bluetooth=bluetooth,
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)
        self.assertEqual(custom.args.pins, [])
        self.assertEqual(custom.args.deferral.completed, 1)
        self.assertEqual(device.closed, 1)

    async def test_accept_error_is_failed_and_deferral_completes(self):
        custom = FakeCustomPairing(
            FakePairingStatus.PAIRED, args_error=RuntimeError("bad pin")
        )
        device = pairing_device(custom)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)
        self.assertEqual(custom.args.deferral.completed, 1)

    async def test_pair_async_exception(self):
        custom = FakeCustomPairing(error=RuntimeError("stack"))
        device = pairing_device(custom)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)
        self.assertEqual(device.closed, 1)
        custom = FakeCustomPairing(error=RuntimeError("stack"))
        device = pairing_device(custom)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: None,
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.CANCELLED)

    async def test_statuses_map_through_pair(self):
        cases = [
            (FakePairingStatus.PAIRED, PairOutcome.PAIRED),
            (FakePairingStatus.ALREADY_PAIRED, PairOutcome.ALREADY_PAIRED),
            (FakePairingStatus.AUTHENTICATION_FAILURE, PairOutcome.REJECTED),
            (FakePairingStatus.TIMEOUT, PairOutcome.TIMED_OUT),
            (FakePairingStatus.FAILED, PairOutcome.FAILED),
        ]
        for status, expected in cases:
            custom = FakeCustomPairing(status)
            device = pairing_device(custom)
            outcome = await pair(
                "AA:BB:CC:DD:EE:FF",
                lambda: "123456",
                winrt_bluetooth=FakeBluetoothModule(device),
                winrt_enumeration=FAKE_ENUMERATION,
            )
            self.assertEqual(outcome, expected, status)

    async def test_pairing_windows_still_remembers_is_replaced(self):
        custom = FakeCustomPairing()
        device = pairing_device(custom, is_paired=True)
        pairing_info = device.device_information.pairing

        async def unpair_async():
            pairing_info.is_paired = False

        pairing_info.unpair_async = unpair_async
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.PAIRED)
        self.assertEqual(custom.args.pins, ["123456"])

    async def test_pairing_windows_will_not_forget_is_reported(self):
        custom = FakeCustomPairing()

        async def unpair_async():
            return None

        device = pairing_device(custom, is_paired=True, unpair_async=unpair_async)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.ALREADY_PAIRED)
        self.assertEqual(custom.pair_calls, [])

    async def test_missing_device_or_lookup_error_fails(self):
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(None),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(error=RuntimeError("radio off")),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)

    async def test_missing_custom_or_api_fails(self):
        device = FakeDevice(SimpleNamespace(is_paired=False, custom=None))
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)

        class BareCustom:
            pass

        device = pairing_device(BareCustom())
        outcome = await pair(
            "AA:BB:CC:DD:EE:FF",
            lambda: "123456",
            winrt_bluetooth=FakeBluetoothModule(device),
            winrt_enumeration=FAKE_ENUMERATION,
        )
        self.assertEqual(outcome, PairOutcome.FAILED)

    async def test_invalid_inputs_and_unavailable_api(self):
        with self.assertRaises(ValueError):
            await pair(
                "not-an-address",
                lambda: "123456",
                winrt_bluetooth=FakeBluetoothModule(None),
                winrt_enumeration=FAKE_ENUMERATION,
            )
        with self.assertRaises(ValueError):
            await pair(
                "AA:BB:CC:DD:EE:FF",
                None,
                winrt_bluetooth=FakeBluetoothModule(None),
                winrt_enumeration=FAKE_ENUMERATION,
            )
        with self.assertRaises(PairingUnavailable):
            await pair(
                "AA:BB:CC:DD:EE:FF",
                lambda: "123456",
                winrt_bluetooth=SimpleNamespace(),
                winrt_enumeration=FAKE_ENUMERATION,
            )
        for enumeration in (
            SimpleNamespace(DevicePairingKinds=SimpleNamespace()),
            SimpleNamespace(DevicePairingKinds=FakePairingKinds),
        ):
            with self.assertRaises(PairingUnavailable):
                await pair(
                    "AA:BB:CC:DD:EE:FF",
                    lambda: "123456",
                    winrt_bluetooth=FakeBluetoothModule(None),
                    winrt_enumeration=enumeration,
                )


if __name__ == "__main__":
    unittest.main()
