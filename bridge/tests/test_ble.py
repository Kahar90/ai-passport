import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from bridge.ble import (
    ADVERTISEMENT_BYTES,
    BleAuthError,
    BleDeviceError,
    BleError,
    BleMtuError,
    BleNotConnected,
    BlePairingError,
    BleUnavailable,
    BleakTransport,
    DeviceInfo,
    ELSEWHERE_RESCAN_DELAY,
    MANUFACTURER_ID,
    MAX_NOTIFICATION_BYTES,
    MIN_MTU,
    PAIRING_WINDOW_BIT,
    PassportAdvertisement,
    RX_UUID,
    TX_UUID,
    _normalize_found,
    advertised_elsewhere,
    discover_devices,
    is_auth_error,
    local_bluetooth_address,
    parse_manufacturer_data,
    select_device,
)
from bridge.protocol import Packet, TYPE_END, encode_packet


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.devices = [
            DeviceInfo("Passport", "AA:BB:CC:DD:EE:01", -40),
            DeviceInfo("Passport", "AA:BB:CC:DD:EE:02", -50),
            DeviceInfo("Other", "AA:BB:CC:DD:EE:03", -60),
        ]

    def test_select_by_unique_address_case_insensitive(self):
        chosen = select_device(self.devices, "aa:bb:cc:dd:ee:01")
        self.assertEqual(chosen.address, "AA:BB:CC:DD:EE:01")

    def test_select_by_unique_name(self):
        chosen = select_device(self.devices, "other")
        self.assertEqual(chosen.address, "AA:BB:CC:DD:EE:03")

    def test_duplicate_name_is_ambiguous(self):
        with self.assertRaises(BleDeviceError):
            select_device(self.devices, "Passport")

    def test_missing_or_empty_selection(self):
        with self.assertRaises(BleDeviceError):
            select_device(self.devices, "Nope")
        with self.assertRaises(BleDeviceError):
            select_device(self.devices, "")
        with self.assertRaises(BleDeviceError):
            select_device([], "AA:BB:CC:DD:EE:01")


class FoundNormalizationTests(unittest.TestCase):
    def test_adv_dict_dedupe_and_sort(self):
        dev1 = SimpleNamespace(address=" aa:bb ", name=" Zed ")
        dev2 = SimpleNamespace(address="AA:BB", name="dup")
        adv = SimpleNamespace(rssi=-55)
        found = {
            "aa:bb": (dev1, adv),
            "dup": (dev2, None),
            "bad": (SimpleNamespace(address="", name="x"), adv),
        }
        result = _normalize_found(found)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], DeviceInfo("Zed", "aa:bb", -55))

    def test_iterable_without_adv(self):
        dev = SimpleNamespace(address="11:22", name=None, rssi=-70)
        result = _normalize_found([dev, ("ignored", None), 5])
        self.assertEqual(result, [DeviceInfo("", "11:22", -70)])


class AdvertisementTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(MANUFACTURER_ID, 0xFFFF)
        self.assertEqual(ADVERTISEMENT_BYTES, 7)
        self.assertEqual(ELSEWHERE_RESCAN_DELAY, 5.0)
        self.assertEqual(PAIRING_WINDOW_BIT, 0x01)

    def test_parse_manufacturer_data(self):
        raw = bytes([1, 0x66, 0x55, 0x44, 0x33, 0x22, 0x11])
        expected = PassportAdvertisement(True, "11:22:33:44:55:66")
        self.assertEqual(parse_manufacturer_data({MANUFACTURER_ID: raw}), expected)
        self.assertEqual(parse_manufacturer_data({MANUFACTURER_ID: bytearray(raw)}), expected)
        bleak_raw = bytes([1]) + bytes.fromhex("010203040506")
        self.assertEqual(
            parse_manufacturer_data({MANUFACTURER_ID: bleak_raw}),
            PassportAdvertisement(True, "06:05:04:03:02:01"),
        )
        closed = bytes([2, 0x66, 0x55, 0x44, 0x33, 0x22, 0x11])
        self.assertEqual(
            parse_manufacturer_data({MANUFACTURER_ID: closed}),
            PassportAdvertisement(False, "11:22:33:44:55:66"),
        )
        self.assertEqual(
            parse_manufacturer_data({MANUFACTURER_ID: b"\x02" + b"\x00" * 6}),
            PassportAdvertisement(False, None),
        )

    def test_parse_manufacturer_data_absent_or_invalid(self):
        self.assertIsNone(parse_manufacturer_data(None))
        self.assertIsNone(parse_manufacturer_data([]))
        self.assertIsNone(parse_manufacturer_data("x"))
        self.assertIsNone(parse_manufacturer_data({}))
        self.assertIsNone(parse_manufacturer_data({0x0001: b"\x01"}))
        self.assertIsNone(parse_manufacturer_data({MANUFACTURER_ID: None}))
        for bad in (
            {MANUFACTURER_ID: b"\x01" * 6},
            {MANUFACTURER_ID: b"\x01" * 8},
            {MANUFACTURER_ID: "not-bytes"},
            {MANUFACTURER_ID: 5},
        ):
            with self.assertRaises(ValueError):
                parse_manufacturer_data(bad)

    def test_normalize_found_reads_advertisement(self):
        raw = bytes([1, 0x66, 0x55, 0x44, 0x33, 0x22, 0x11])
        dev = SimpleNamespace(address="11:22:33:44:55:66", name="Passport")
        adv = SimpleNamespace(rssi=-50, manufacturer_data={MANUFACTURER_ID: raw})
        result = _normalize_found({"x": (dev, adv)})
        self.assertEqual(result[0].rssi, -50)
        self.assertEqual(
            result[0].passport_advertisement,
            PassportAdvertisement(True, "11:22:33:44:55:66"),
        )

    def test_normalize_found_ignores_invalid_or_absent_advertisement(self):
        dev = SimpleNamespace(address="11:22:33:44:55:66", name="Passport")
        invalid = SimpleNamespace(rssi=-50, manufacturer_data={MANUFACTURER_ID: b"\x01"})
        self.assertIsNone(_normalize_found({"x": (dev, invalid)})[0].passport_advertisement)
        absent = SimpleNamespace(rssi=-50)
        self.assertIsNone(_normalize_found({"x": (dev, absent)})[0].passport_advertisement)

    def test_advertised_elsewhere(self):
        elsewhere = DeviceInfo(
            "Passport",
            "11:22:33:44:55:66",
            -40,
            PassportAdvertisement(True, "11:22:33:44:55:66"),
        )
        self.assertTrue(advertised_elsewhere(elsewhere, "AA:BB:CC:DD:EE:01"))
        self.assertFalse(advertised_elsewhere(elsewhere, "11-22-33-44-55-66"))
        self.assertFalse(advertised_elsewhere(elsewhere, " 11:22:33:44:55:66 "))
        self.assertFalse(advertised_elsewhere(elsewhere, None))
        self.assertFalse(advertised_elsewhere(elsewhere, ""))
        self.assertFalse(advertised_elsewhere(elsewhere, 5))
        no_adv = DeviceInfo("Passport", "11:22:33:44:55:66", -40)
        self.assertFalse(advertised_elsewhere(no_adv, "AA:BB:CC:DD:EE:01"))
        no_active = DeviceInfo(
            "Passport", "11:22:33:44:55:66", -40, PassportAdvertisement(False, None)
        )
        self.assertFalse(advertised_elsewhere(no_active, "AA:BB:CC:DD:EE:01"))


class LocalAddressTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_string_attribute(self):
        adapter = SimpleNamespace(bluetooth_address="aa-bb-cc-dd-ee-ff")
        self.assertEqual(await local_bluetooth_address(lambda: adapter), "AA:BB:CC:DD:EE:FF")

    async def test_awaits_factory_result(self):
        async def factory():
            return SimpleNamespace(address="11:22:33:44:55:66")

        self.assertEqual(await local_bluetooth_address(factory), "11:22:33:44:55:66")

    async def test_reads_integer_attribute(self):
        adapter = SimpleNamespace(bluetooth_address=0x112233445566)
        self.assertEqual(await local_bluetooth_address(lambda: adapter), "11:22:33:44:55:66")

    async def test_falls_back_to_address_attribute(self):
        adapter = SimpleNamespace(bluetooth_address=0, address="11:22:33:44:55:66")
        self.assertEqual(await local_bluetooth_address(lambda: adapter), "11:22:33:44:55:66")

    async def test_no_adapter_or_errors(self):
        self.assertIsNone(await local_bluetooth_address(lambda: None))

        def boom():
            raise RuntimeError("no radio")

        self.assertIsNone(await local_bluetooth_address(boom))
        self.assertIsNone(
            await local_bluetooth_address(
                lambda: SimpleNamespace(bluetooth_address="not-an-address")
            )
        )
        self.assertIsNone(await local_bluetooth_address(lambda: SimpleNamespace(bluetooth_address=0)))
        self.assertIsNone(
            await local_bluetooth_address(
                lambda: SimpleNamespace(bluetooth_address="00:00:00:00:00:00")
            )
        )
        self.assertIsNone(await local_bluetooth_address(lambda: SimpleNamespace()))


class AuthErrorTests(unittest.TestCase):
    def test_classification(self):
        self.assertTrue(is_auth_error(BleAuthError("x")))
        self.assertTrue(is_auth_error(RuntimeError("Insufficient Authentication")))
        self.assertTrue(is_auth_error(RuntimeError("not paired")))
        self.assertFalse(is_auth_error(RuntimeError("connection timed out")))
        self.assertFalse(is_auth_error(ValueError("boom")))

        class PairFailedError(Exception):
            pass

        self.assertTrue(is_auth_error(PairFailedError("x")))


class FakeClient:
    def __init__(self, mtu=247, connect_result=True, outcomes=None):
        self.mtu_size = mtu
        self.connect_result = connect_result
        self.outcomes = list(outcomes or [True])
        self.is_connected = False
        self.pair_calls = 0
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.notify = None
        self.notify_uuid = None
        self.stop_uuid = None
        self.writes = []

    async def connect(self):
        self.connect_calls += 1
        self.is_connected = True
        return self.connect_result

    async def disconnect(self):
        self.disconnect_calls += 1
        self.is_connected = False

    async def start_notify(self, uuid, callback):
        self.notify_uuid = uuid
        self.notify = callback

    async def stop_notify(self, uuid):
        self.stop_uuid = uuid

    async def write_gatt_char(self, uuid, data, response=False):
        self.writes.append((uuid, bytes(data), response))

    async def pair(self):
        self.pair_calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else True
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class ClientFactory:
    def __init__(self, *clients):
        self.clients = list(clients)
        self.calls = []

    def __call__(self, address, disconnected_callback=None):
        self.calls.append((address, disconnected_callback))
        return self.clients.pop(0)


class BleakTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_send_notify_disconnect(self):
        client = FakeClient(mtu=247)
        transport = BleakTransport(client_factory=ClientFactory(client))
        received = []
        disconnected = []
        mtu = await transport.connect("AA:BB", received.append, lambda: disconnected.append(1))
        self.assertEqual(mtu, 247)
        self.assertEqual(client.notify_uuid, TX_UUID)
        client.notify(None, b"\x01\x02")
        self.assertEqual(received, [b"\x01\x02"])
        client.notify(None, "ignored")
        self.assertEqual(received, [b"\x01\x02"])
        packet = Packet(TYPE_END, 1, 2)
        await transport.send(encode_packet(packet))
        self.assertEqual(client.writes, [(RX_UUID, encode_packet(packet), True)])
        client.notify(None, item := bytearray(b"\x03"))
        self.assertEqual(received[-1], b"\x03")
        self.assertEqual(MAX_NOTIFICATION_BYTES, 127)
        _, callback = transport._client_factory.calls[0]
        callback(client)
        self.assertEqual(disconnected, [1])
        await transport.disconnect()
        self.assertEqual(client.stop_uuid, TX_UUID)
        self.assertEqual(client.disconnect_calls, 1)
        callback(client)
        self.assertEqual(disconnected, [1])
        with self.assertRaises(BleNotConnected):
            await transport.send(b"\x01")

    async def test_connect_waits_for_windows_mtu_exchange(self):
        class LateMtuClient(FakeClient):
            reads = 0

            @property
            def mtu_size(self):
                self.reads += 1
                return 23 if self.reads < 4 else 247

            @mtu_size.setter
            def mtu_size(self, value):
                pass

        client = LateMtuClient()
        transport = BleakTransport(client_factory=ClientFactory(client))
        mtu = await transport.connect("AA:BB", lambda b: None, lambda: None)
        self.assertEqual(mtu, 247)
        self.assertEqual(client.disconnect_calls, 0)

    async def test_connect_rejects_low_mtu(self):
        client = FakeClient(mtu=MIN_MTU - 1)
        transport = BleakTransport(client_factory=ClientFactory(client), mtu_wait_s=0.2)
        with self.assertRaises(BleMtuError):
            await transport.connect("AA:BB", lambda b: None, lambda: None)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertFalse(transport.connected)

    async def test_connect_false_result_fails_and_disconnects(self):
        client = FakeClient(connect_result=False)
        transport = BleakTransport(client_factory=ClientFactory(client))
        with self.assertRaises(BleError):
            await transport.connect("AA:BB", lambda b: None, lambda: None)
        self.assertEqual(client.disconnect_calls, 1)

    async def test_pair_success_rejected_and_retry(self):
        client = FakeClient(outcomes=[True])
        transport = BleakTransport(client_factory=ClientFactory(client))
        await transport.pair("AA:BB")
        self.assertEqual(client.pair_calls, 1)
        self.assertEqual(client.disconnect_calls, 1)

        client = FakeClient(outcomes=[False])
        transport = BleakTransport(client_factory=ClientFactory(client))
        with self.assertRaises(BlePairingError):
            await transport.pair("AA:BB")
        self.assertEqual(client.disconnect_calls, 1)

        client = FakeClient(outcomes=[RuntimeError("needs connect"), True])
        transport = BleakTransport(client_factory=ClientFactory(client))
        await transport.pair("AA:BB")
        self.assertEqual(client.connect_calls, 1)
        self.assertEqual(client.pair_calls, 2)

        client = FakeClient(outcomes=[RuntimeError("denied"), RuntimeError("denied")])
        transport = BleakTransport(client_factory=ClientFactory(client))
        with self.assertRaises(BlePairingError):
            await transport.pair("AA:BB")
        self.assertEqual(client.disconnect_calls, 1)

    async def test_pair_without_pair_api(self):
        class NoPair:
            async def disconnect(self):
                self.closed = True

            closed = False

        client = NoPair()
        transport = BleakTransport(client_factory=lambda address, disconnected_callback=None: client)
        with self.assertRaises(BlePairingError):
            await transport.pair("AA:BB")
        self.assertTrue(client.closed)

    async def test_construct_without_bleak_when_missing(self):
        try:
            import bleak  # noqa: F401
        except Exception:
            with self.assertRaises(BleUnavailable):
                BleakTransport()
        transport = BleakTransport(bleak_module=SimpleNamespace())
        with self.assertRaises(BleUnavailable):
            await transport.connect("AA:BB", lambda b: None, lambda: None)

    async def test_discover_devices_stops_at_the_accepted_device(self):
        advert = SimpleNamespace(
            rssi=-40, manufacturer_data={MANUFACTURER_ID: bytes([1, 6, 5, 4, 3, 2, 1])}
        )
        early = SimpleNamespace(rssi=-40, manufacturer_data={})
        passport = SimpleNamespace(address="AA:BB:CC:DD:EE:01", name="Passport")

        class Scanner:
            discover = None

            def __init__(self, detection_callback):
                self.callback = detection_callback
                self.discovered_devices_and_advertisement_data = {}

            async def __aenter__(self):
                self.callback(passport, early)
                self.callback(passport, advert)
                self.discovered_devices_and_advertisement_data = {"x": (passport, advert)}
                return self

            async def __aexit__(self, *args):
                return None

        with mock.patch.dict("sys.modules", {"bleak": SimpleNamespace(BleakScanner=Scanner)}):
            found = await asyncio.wait_for(
                discover_devices(
                    60.0, stop_when=lambda item: item.passport_advertisement is not None
                ),
                2.0,
            )
        self.assertEqual([item.address for item in found], ["AA:BB:CC:DD:EE:01"])

    async def test_discover_devices_invalid_timeout(self):
        for timeout in (0, -1, 61, True, "5"):
            with self.assertRaises(ValueError):
                await discover_devices(timeout)


if __name__ == "__main__":
    unittest.main()
