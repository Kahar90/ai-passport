import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest

from bridge.protocol import (
    DictationStatus,
    FAILED_AUDIO_ERROR,
    FAILED_FOCUS_CHANGED,
    FAILED_MINUTES_NOT_FOUND,
    FAILED_NO_SPEECH,
    FAILED_OTHER,
    FAILED_PASTE_ERROR,
    FAILED_TIMEOUT,
    HELLO_SEQUENCE,
    HELLO_SESSION,
    HEADER_SIZE,
    MAX_AUDIO_BYTES,
    MAX_HELLO_BYTES,
    Packet,
    STATUS_FAILED,
    STATUS_SENT,
    STATUS_TRANSCRIBING,
    STATUS_TYPED,
    TYPE_AUDIO,
    TYPE_CANCEL,
    TYPE_DONE,
    TYPE_END,
    TYPE_HELLO,
    TYPE_RESEND,
    TYPE_START,
    TYPE_STATUS,
    decode_packet,
    decode_status_sequence,
    encode_packet,
    hello_packet,
    status_packet,
    status_sequence,
)


class ProtocolRoundTripTests(unittest.TestCase):
    def test_start_roundtrip(self):
        packet = Packet(TYPE_START, 0x1234, 0)
        raw = encode_packet(packet)
        self.assertEqual(raw.hex(), "01341200000000")
        self.assertEqual(decode_packet(raw), packet)

    def test_audio_roundtrip(self):
        packet = Packet(TYPE_AUDIO, 0x1234, 1, b"\xaa\xbb")
        raw = encode_packet(packet)
        self.assertEqual(raw.hex(), "02341201000000aabb")
        self.assertEqual(decode_packet(raw), packet)

    def test_end_roundtrip(self):
        packet = Packet(TYPE_END, 0x1234, 2)
        raw = encode_packet(packet)
        self.assertEqual(raw.hex(), "03341202000000")
        self.assertEqual(decode_packet(raw), packet)

    def test_all_types_encode_decode(self):
        for ptype in (TYPE_START, TYPE_END, TYPE_CANCEL, TYPE_RESEND, TYPE_DONE):
            packet = Packet(ptype, 7, 9)
            self.assertEqual(decode_packet(encode_packet(packet)), packet)
        audio = Packet(TYPE_AUDIO, 7, 9, b"x" * MAX_AUDIO_BYTES)
        self.assertEqual(decode_packet(encode_packet(audio)), audio)


class ProtocolValidationTests(unittest.TestCase):
    def test_reject_short_header(self):
        with self.assertRaises(ValueError):
            decode_packet(b"\x01\x02")
        with self.assertRaises(ValueError):
            decode_packet(b"\x01" * (HEADER_SIZE - 1))

    def test_reject_none(self):
        with self.assertRaises(ValueError):
            decode_packet(None)

    def test_reject_zero_session(self):
        with self.assertRaises(ValueError):
            decode_packet(bytes([TYPE_START, 0x00, 0x00, 0, 0, 0, 0]))

    def test_reject_unknown_type(self):
        with self.assertRaises(ValueError):
            decode_packet(bytes([99, 0x34, 0x12, 0, 0, 0, 0]))

    def test_reject_audio_without_payload(self):
        raw = encode_header_only(TYPE_AUDIO, 1, 0)
        with self.assertRaises(ValueError):
            decode_packet(raw)

    def test_reject_audio_too_large(self):
        raw = encode_header_only(TYPE_AUDIO, 1, 0) + b"x" * (MAX_AUDIO_BYTES + 1)
        with self.assertRaises(ValueError):
            decode_packet(raw)

    def test_reject_payload_on_control_packet(self):
        raw = encode_header_only(TYPE_END, 1, 2) + b"\x00"
        with self.assertRaises(ValueError):
            decode_packet(raw)

    def test_packet_dataclass_validation(self):
        with self.assertRaises(ValueError):
            Packet(TYPE_START, 0, 0)
        with self.assertRaises(ValueError):
            Packet(TYPE_AUDIO, 1, 0)
        with self.assertRaises(ValueError):
            Packet(TYPE_END, 1, 0, b"data")

    def test_reject_session_out_of_range(self):
        with self.assertRaises(ValueError):
            Packet(TYPE_START, 0x10000, 0)


class HelloPacketTests(unittest.TestCase):
    def test_hello_encoding(self):
        packet = hello_packet("PC")
        self.assertEqual(packet.type, TYPE_HELLO)
        self.assertEqual(packet.session, HELLO_SESSION)
        self.assertEqual(packet.sequence, HELLO_SEQUENCE)
        self.assertEqual(packet.payload, b"PC")
        raw = encode_packet(packet)
        self.assertEqual(raw.hex(), "070100020000005043")
        self.assertEqual(decode_packet(raw), packet)

    def test_hello_limits_and_utf8(self):
        self.assertEqual(hello_packet("x" * MAX_HELLO_BYTES).payload, b"x" * 20)
        multi = hello_packet("é" * 10)
        self.assertEqual(len(multi.payload), 20)
        self.assertEqual(decode_packet(encode_packet(multi)), multi)
        for name in ("", "x" * 21, "é" * 11, "x" * 19 + "é", 5, None, b"PC"):
            with self.assertRaises(ValueError):
                hello_packet(name)

    def test_packet_rejects_bad_hello_payload(self):
        for payload in (b"", b"x" * 21, b"\xff\xfe"):
            with self.assertRaises(ValueError):
                Packet(TYPE_HELLO, 1, 2, payload)
        with self.assertRaises(ValueError):
            decode_packet(encode_header_only(TYPE_HELLO, 1, 2))
        with self.assertRaises(ValueError):
            decode_packet(encode_header_only(TYPE_HELLO, 1, 2) + b"\xff")
        with self.assertRaises(ValueError):
            decode_packet(encode_header_only(TYPE_STATUS, 1, 0) + b"\x01")


class StatusTests(unittest.TestCase):
    def test_status_packet_matches_protocol_example(self):
        packet = status_packet(0x1234, DictationStatus.TYPED(1196))
        raw = encode_packet(packet)
        self.assertEqual(raw.hex(), "083412ac040002")
        self.assertEqual(decode_packet(raw), packet)
        self.assertEqual(packet.type, TYPE_STATUS)
        self.assertEqual(packet.session, 0x1234)
        self.assertEqual(decode_status_sequence(packet.sequence), (STATUS_TYPED, 1196))
        self.assertEqual(status_packet(5, DictationStatus.SENT), Packet(TYPE_STATUS, 5, 3 << 24))
        self.assertEqual(
            status_packet(5, STATUS_TYPED, 7), Packet(TYPE_STATUS, 5, (2 << 24) | 7)
        )

    def test_status_sequence_layout(self):
        self.assertEqual(status_sequence(STATUS_TRANSCRIBING), 1 << 24)
        self.assertEqual(status_sequence(STATUS_SENT), 3 << 24)
        self.assertEqual(status_sequence(STATUS_FAILED, FAILED_TIMEOUT), (4 << 24) | 1)
        self.assertEqual(DictationStatus.TRANSCRIBING.sequence, 1 << 24)
        self.assertEqual(DictationStatus.SENT.sequence, 3 << 24)
        self.assertEqual(DictationStatus.FAILED(FAILED_OTHER).sequence, (4 << 24) | 7)
        self.assertEqual(DictationStatus.TYPED(0).sequence, 2 << 24)
        self.assertEqual(decode_status_sequence(0), (0, 0))

    def test_status_validation(self):
        for args in (
            (0,),
            (5,),
            (True,),
            (STATUS_TYPED, -1),
            (STATUS_TYPED, 0xFFFFFF + 1),
            (STATUS_TYPED, True),
            (STATUS_TYPED, "1"),
            (STATUS_TRANSCRIBING, 1),
            (STATUS_SENT, 1),
            (STATUS_FAILED, 0),
            (STATUS_FAILED, 8),
        ):
            with self.assertRaises(ValueError):
                DictationStatus(*args)
        for bad in (-1, True, "3", None, 2.0):
            with self.assertRaises(ValueError):
                DictationStatus.TYPED(bad)
        for bad in (0, 8, True, "1", None):
            with self.assertRaises(ValueError):
                DictationStatus.FAILED(bad)
        with self.assertRaises(ValueError):
            status_sequence(99)
        with self.assertRaises(ValueError):
            status_sequence(STATUS_TYPED, -1)
        for bad in (-1, 1 << 32, True, "1", None):
            with self.assertRaises(ValueError):
                decode_status_sequence(bad)

    def test_status_value_object(self):
        typed = DictationStatus.TYPED(3)
        self.assertEqual(typed, DictationStatus.TYPED(3))
        self.assertEqual(hash(typed), hash(DictationStatus.TYPED(3)))
        self.assertNotEqual(typed, DictationStatus.TYPED(4))
        self.assertNotEqual(typed, "x")
        self.assertIn("code=2", repr(typed))
        self.assertEqual(typed.code, STATUS_TYPED)
        self.assertEqual(typed.value, 3)
        with self.assertRaises(AttributeError):
            typed.code = STATUS_SENT
        with self.assertRaises(AttributeError):
            typed.value = 1


def encode_header_only(ptype, session, sequence):
    return bytes(
        [
            ptype,
            session & 0xFF,
            (session >> 8) & 0xFF,
            sequence & 0xFF,
            (sequence >> 8) & 0xFF,
            (sequence >> 16) & 0xFF,
            (sequence >> 24) & 0xFF,
        ]
    )


if __name__ == "__main__":
    unittest.main()
