import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import struct
import unittest

from bridge.audio import AudioProcessor
from bridge.cable import (
    AudioDeviceError,
    CableControl,
    CableSink,
    is_cable_input,
    select_cable_device,
)
from bridge.protocol import (
    DictationStatus,
    Packet,
    STATUS_SENT,
    TYPE_DONE,
    TYPE_END,
    TYPE_STATUS,
    decode_status_sequence,
    status_packet,
)


class CableDeviceTests(unittest.TestCase):
    def test_is_cable_input(self):
        self.assertTrue(is_cable_input("CABLE Input"))
        self.assertTrue(is_cable_input("CABLE Input (VB-Audio Virtual Cable)"))
        self.assertTrue(is_cable_input("  cable input "))
        self.assertTrue(is_cable_input("CABLE Input (VB-Audio Virtual C"))
        self.assertFalse(is_cable_input("CABLE In 16ch (VB-Audio Virtual"))
        self.assertFalse(is_cable_input("CABLE Output"))
        self.assertFalse(is_cable_input("Speakers"))
        self.assertFalse(is_cable_input(""))
        self.assertFalse(is_cable_input(None))

    def devices(self):
        return [
            {"name": "Speakers", "index": 0, "max_output_channels": 2},
            {"name": "CABLE Input", "index": 1, "max_output_channels": 2},
            {"name": "CABLE Output", "index": 2, "max_output_channels": 0},
        ]

    def test_selects_single_cable_input_output(self):
        chosen = select_cable_device(self.devices())
        self.assertEqual(chosen["index"], 1)
        self.assertEqual(chosen["name"], "CABLE Input")

    def test_input_only_device_not_selectable(self):
        devices = [
            {"name": "CABLE Input", "index": 3, "max_output_channels": 0, "max_input_channels": 2}
        ]
        with self.assertRaises(AudioDeviceError):
            select_cable_device(devices)

    def test_explicit_index_and_name(self):
        self.assertEqual(select_cable_device(self.devices(), "1")["index"], 1)
        self.assertEqual(select_cable_device(self.devices(), "cable input")["index"], 1)

    def test_explicit_non_cable_rejected(self):
        with self.assertRaises(AudioDeviceError):
            select_cable_device(self.devices(), "0")
        with self.assertRaises(AudioDeviceError):
            select_cable_device(self.devices(), "Speakers")

    def test_missing_or_empty_selection_rejected(self):
        with self.assertRaises(AudioDeviceError):
            select_cable_device(self.devices(), "9")
        with self.assertRaises(AudioDeviceError):
            select_cable_device(self.devices(), "  ")
        with self.assertRaises(AudioDeviceError):
            select_cable_device(self.devices(), "Not There")
        with self.assertRaises(AudioDeviceError):
            select_cable_device(None)

    def test_multiple_cable_inputs_require_explicit_selection(self):
        devices = [
            {"name": "CABLE Input", "index": 1, "max_output_channels": 2},
            {"name": "CABLE Input (VB-Audio Virtual Cable)", "index": 4, "max_output_channels": 2},
        ]
        with self.assertRaises(AudioDeviceError):
            select_cable_device(devices)
        self.assertEqual(select_cable_device(devices, "4")["index"], 4)

    def test_windows_cable_prefers_truncated_mme_endpoint(self):
        devices = [
            {"name": "CABLE Output (VB-Audio Virtual ", "index": 2, "max_output_channels": 0, "hostapi_name": "MME"},
            {"name": "CABLE Input (VB-Audio Virtual C", "index": 5, "max_output_channels": 16, "hostapi_name": "MME"},
            {"name": "CABLE In 16ch (VB-Audio Virtual", "index": 6, "max_output_channels": 16, "hostapi_name": "MME"},
            {"name": "CABLE Input (VB-Audio Virtual Cable)", "index": 12, "max_output_channels": 16, "hostapi_name": "Windows DirectSound"},
            {"name": "CABLE In 16ch (VB-Audio Virtual Cable)", "index": 13, "max_output_channels": 16, "hostapi_name": "Windows DirectSound"},
            {"name": "CABLE Input (VB-Audio Virtual Cable)", "index": 15, "max_output_channels": 2, "hostapi_name": "Windows WASAPI"},
        ]
        self.assertEqual(select_cable_device(devices)["index"], 5)
        self.assertEqual(select_cable_device(devices, "15")["index"], 15)
        with self.assertRaises(AudioDeviceError):
            select_cable_device(devices, "6")

    def test_ambiguous_explicit_name_rejected(self):
        devices = [
            {"name": "CABLE Input", "index": 1, "max_output_channels": 2},
            {"name": "cable input", "index": 2, "max_output_channels": 2},
        ]
        with self.assertRaises(AudioDeviceError):
            select_cable_device(devices, "CABLE Input")


class FakeDecoder:
    def __init__(self):
        self.resets = 0
        self.decoded = []

    def reset(self):
        self.resets += 1

    def decode(self, payload):
        self.decoded.append(payload)
        return struct.pack("<h", 1000)


class FakeOutput:
    def __init__(self):
        self.events = []
        self.writes = []

    def start(self):
        self.events.append("start")

    def write_pcm(self, pcm):
        self.events.append("write")
        self.writes.append(pcm)

    def drain(self):
        self.events.append("drain")

    def abort(self):
        self.events.append("abort")

    def close(self):
        self.events.append("close")


class CableSinkTests(unittest.TestCase):
    def test_prime_before_first_audio_and_drain_on_flush(self):
        decoder = FakeDecoder()
        output = FakeOutput()
        sink = CableSink(decoder, AudioProcessor(), output, prime_bytes=64)
        sink.write(b"\x01\x02")
        self.assertEqual(output.events, ["start", "write", "write"])
        self.assertEqual(output.writes[0], b"\x00" * 64)
        self.assertEqual(output.writes[1], struct.pack("<h", 1000))
        self.assertEqual(decoder.resets, 1)
        self.assertEqual(sink.writes, 1)
        sink.flush()
        self.assertEqual(output.events[-1], "drain")
        self.assertEqual(decoder.resets, 2)
        self.assertEqual(output.events.count("start"), 1)

    def test_second_write_does_not_reprime(self):
        output = FakeOutput()
        sink = CableSink(FakeDecoder(), AudioProcessor(), output, prime_bytes=16)
        sink.write(b"\x01")
        sink.write(b"\x02")
        self.assertEqual(output.events.count("start"), 1)
        self.assertEqual(output.events.count("write"), 3)

    def test_flush_when_inactive_is_noop(self):
        output = FakeOutput()
        sink = CableSink(FakeDecoder(), AudioProcessor(), output, prime_bytes=0)
        sink.flush()
        self.assertEqual(output.events, [])

    def test_abort_resets_decoder(self):
        decoder = FakeDecoder()
        output = FakeOutput()
        sink = CableSink(decoder, AudioProcessor(), output, prime_bytes=0)
        sink.write(b"\x01")
        sink.abort()
        self.assertIn("abort", output.events)
        self.assertEqual(decoder.resets, 2)

    def test_invalid_prime_bytes(self):
        with self.assertRaises(ValueError):
            CableSink(FakeDecoder(), AudioProcessor(), FakeOutput(), prime_bytes=-2)
        with self.assertRaises(ValueError):
            CableSink(FakeDecoder(), AudioProcessor(), FakeOutput(), prime_bytes=3)


class FakeKeyController:
    def __init__(self):
        self.calls = []

    def press(self):
        self.calls.append("press")

    def release(self):
        self.calls.append("release")

    def abort(self):
        self.calls.append("abort")

    def force_release(self):
        self.calls.append("force_release")


class FakeOutbound:
    def __init__(self):
        self.sent = []

    def send(self, packet):
        self.sent.append(packet)


class CableControlTests(unittest.TestCase):
    def test_control_delegation_and_counters(self):
        key = FakeKeyController()
        outbound = FakeOutbound()
        control = CableControl(key, outbound)
        control.press()
        control.press()
        control.release()
        control.abort()
        control.force_release()
        control.link_lost()
        control.send("packet")
        self.assertEqual(
            key.calls,
            ["press", "press", "release", "abort", "force_release", "force_release"],
        )
        self.assertEqual((control.presses, control.releases, control.aborts), (2, 1, 1))
        self.assertEqual(outbound.sent, ["packet"])

    def test_release_after_done_sends_sent_status_once(self):
        key = FakeKeyController()
        outbound = FakeOutbound()
        control = CableControl(key, outbound)
        control.send(Packet(TYPE_DONE, 7, 2))
        control.release()
        self.assertEqual(len(outbound.sent), 2)
        done, status = outbound.sent
        self.assertEqual(done, Packet(TYPE_DONE, 7, 2))
        self.assertEqual(status, status_packet(7, DictationStatus.SENT))
        self.assertEqual(status.type, TYPE_STATUS)
        self.assertEqual(status.session, 7)
        self.assertEqual(
            decode_status_sequence(status.sequence),
            (DictationStatus.SENT.code, 0),
        )
        self.assertEqual(key.calls, ["release"])
        control.release()
        self.assertEqual(len(outbound.sent), 2)

    def test_release_without_done_or_after_non_done_sends_no_status(self):
        outbound = FakeOutbound()
        control = CableControl(FakeKeyController(), outbound)
        control.release()
        self.assertEqual(outbound.sent, [])
        control.send(Packet(TYPE_END, 7, 2))
        control.release()
        self.assertEqual(outbound.sent, [Packet(TYPE_END, 7, 2)])

    def test_abort_and_link_loss_clear_pending_session(self):
        for action in ("abort", "force_release", "link_lost"):
            with self.subTest(action=action):
                outbound = FakeOutbound()
                control = CableControl(FakeKeyController(), outbound)
                control.send(Packet(TYPE_DONE, 7, 2))
                getattr(control, action)()
                control.release()
                self.assertEqual(len(outbound.sent), 1)


if __name__ == "__main__":
    unittest.main()
