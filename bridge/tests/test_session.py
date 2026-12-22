import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest

from bridge.protocol import (
    Packet,
    encode_packet,
    TYPE_START,
    TYPE_AUDIO,
    TYPE_END,
    TYPE_CANCEL,
    TYPE_RESEND,
    TYPE_DONE,
)
from bridge.session import Receiver

SESSION = 0x1234
T0 = 1000.0


class FakeAudio:
    def __init__(self):
        self.frames = []
        self.flushes = 0

    def write(self, payload):
        self.frames.append(payload)

    def flush(self):
        self.flushes += 1


class FakeControl:
    def __init__(self):
        self.presses = 0
        self.releases = 0
        self.sent = []

    def press(self):
        self.presses += 1

    def release(self):
        self.releases += 1

    def send(self, packet):
        self.sent.append(packet)

    def sent_types(self, ptype):
        return [p for p in self.sent if p.type == ptype]


def make_receiver(**kwargs):
    audio = FakeAudio()
    control = FakeControl()
    receiver = Receiver(audio, control, **kwargs)
    return receiver, audio, control


def start(receiver, now=T0, session=SESSION):
    receiver.receive(Packet(TYPE_START, session, 0), now)


def audio(seq, session=SESSION, payload=None):
    payload = payload if payload is not None else bytes([seq & 0xFF, 0x01])
    return Packet(TYPE_AUDIO, session, seq, payload)


def end(total, session=SESSION):
    return Packet(TYPE_END, session, total)


class OrderedStreamTests(unittest.TestCase):
    def test_shuffled_frames_delivered_in_order(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        rx.receive(audio(2), T0 + 0.01)
        self.assertEqual(audio_sink.frames, [])  # head (0) not here yet
        rx.receive(audio(0), T0 + 0.02)
        self.assertEqual(audio_sink.frames, [bytes([0, 1])])  # 1 still missing
        rx.receive(audio(3), T0 + 0.03)
        self.assertEqual(audio_sink.frames, [bytes([0, 1])])  # still blocked on 1
        rx.receive(audio(1), T0 + 0.04)
        self.assertEqual(control.presses, 1)
        self.assertEqual(audio_sink.frames, [bytes([i, 1]) for i in range(4)])

    def test_shuffled_completes_when_contiguous(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        for seq in [3, 1, 2, 0]:
            rx.receive(audio(seq), T0 + 0.01)
        rx.receive(end(4), T0 + 0.02)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [4])
        self.assertEqual(control.releases, 1)
        self.assertEqual(rx.state.value, "idle")
        self.assertEqual(len(audio_sink.frames), 4)
        self.assertEqual(audio_sink.frames, [bytes([i, 1]) for i in range(4)])

    def test_missing_first_is_requested_and_recovers(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        for seq in [1, 2, 3]:
            rx.receive(audio(seq), T0 + 0.01)
        # immediate RESEND for missing frame 0
        self.assertIn(0, [p.sequence for p in control.sent_types(TYPE_RESEND)])
        self.assertEqual(audio_sink.frames, [])
        rx.receive(audio(0), T0 + 0.02)
        rx.receive(end(4), T0 + 0.03)
        self.assertEqual(audio_sink.frames, [bytes([i, 1]) for i in range(4)])
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [4])

    def test_missing_last_is_requested_from_end(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        for seq in [0, 1, 2]:
            rx.receive(audio(seq), T0 + 0.01)
        rx.receive(end(4), T0 + 0.02)
        resend_seqs = [p.sequence for p in control.sent_types(TYPE_RESEND)]
        self.assertIn(3, resend_seqs)
        self.assertEqual(control.sent_types(TYPE_DONE), [])
        self.assertEqual(control.releases, 0)
        rx.receive(audio(3), T0 + 0.03)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [4])
        self.assertEqual(len(audio_sink.frames), 4)
        self.assertEqual(control.releases, 1)

    def test_duplicates_ignored(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        start(rx)  # duplicate START
        rx.receive(audio(0), T0 + 0.01)
        rx.receive(audio(0), T0 + 0.02)  # duplicate AUDIO
        rx.receive(audio(1), T0 + 0.03)
        rx.receive(end(2), T0 + 0.04)
        rx.receive(end(2), T0 + 0.05)  # duplicate END after completion -> resend DONE
        self.assertEqual(control.presses, 1)
        self.assertEqual(control.releases, 1)
        self.assertEqual(audio_sink.frames, [bytes([0, 1]), bytes([1, 1])])
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [2, 2])

    def test_silence_frames_are_delivered(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        silence = b"\x00" * 8
        for seq in range(5):
            rx.receive(audio(seq, payload=silence), T0 + 0.01 * (seq + 1))
        rx.receive(end(5), T0 + 0.06)
        self.assertEqual(audio_sink.frames, [silence] * 5)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [5])
        self.assertEqual(control.releases, 1)

    def test_pause_below_stall_timeout_does_not_abort(self):
        rx, audio_sink, control = make_receiver(stall_timeout=2.0)
        start(rx)
        rx.receive(audio(0), T0 + 0.01)
        rx.tick(T0 + 0.5)
        rx.tick(T0 + 1.5)
        self.assertTrue(rx.is_active)
        self.assertEqual(control.releases, 0)
        rx.receive(audio(1), T0 + 1.6)
        rx.receive(end(2), T0 + 1.7)
        self.assertEqual(len(audio_sink.frames), 2)
        self.assertEqual(control.releases, 1)


class TimeoutAndAbortTests(unittest.TestCase):
    def test_stall_timeout_aborts_and_releases_once(self):
        rx, audio_sink, control = make_receiver(stall_timeout=1.0)
        start(rx)
        rx.receive(audio(0), T0 + 0.01)
        rx.tick(T0 + 0.5)
        self.assertTrue(rx.is_active)
        rx.tick(T0 + 1.2)  # past stall timeout
        self.assertFalse(rx.is_active)
        self.assertEqual(control.releases, 1)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_CANCEL)], [0])
        rx.tick(T0 + 5.0)  # no further release
        self.assertEqual(control.releases, 1)

    def test_end_finish_timeout_aborts_when_tail_never_arrives(self):
        rx, audio_sink, control = make_receiver(finish_timeout=1.0, stall_timeout=10.0)
        start(rx)
        rx.receive(audio(0), T0 + 0.01)
        rx.receive(end(2), T0 + 0.02)  # frame 1 missing
        self.assertEqual(control.releases, 0)
        rx.tick(T0 + 1.1)  # past finish deadline
        self.assertFalse(rx.is_active)
        self.assertEqual(control.releases, 1)
        self.assertEqual(len(control.sent_types(TYPE_CANCEL)), 1)

    def test_disconnect_releases_key(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        rx.receive(audio(0), T0 + 0.01)
        self.assertEqual(control.presses, 1)
        rx.disconnect(T0 + 0.02)
        self.assertFalse(rx.is_active)
        self.assertEqual(control.releases, 1)
        rx.disconnect(T0 + 0.03)
        self.assertEqual(control.releases, 1)

    def test_a_failed_link_salvages_the_recording_but_a_cancel_does_not(self):
        def lost(rx):
            rx.disconnect(T0 + 0.02)

        def stalled(rx):
            rx.tick(T0 + 60)

        def cancelled(rx):
            rx.receive(Packet(TYPE_CANCEL, SESSION, 0), T0 + 0.02)

        for end_it, kept in ((lost, 1), (stalled, 1), (cancelled, 0)):
            with self.subTest(end_it=end_it.__name__):
                rx, sink, _control = make_receiver()
                saves = []
                sink.salvage = lambda: saves.append(len(sink.frames))
                start(rx)
                rx.receive(audio(0), T0 + 0.01)
                end_it(rx)
                self.assertEqual(len(saves), kept)
                self.assertFalse(rx.is_active)

    def test_device_cancel_releases_without_cancel_echo(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        rx.receive(audio(0), T0 + 0.01)
        rx.receive(Packet(TYPE_CANCEL, SESSION, 0), T0 + 0.02)
        self.assertFalse(rx.is_active)
        self.assertEqual(control.releases, 1)
        self.assertEqual(control.sent_types(TYPE_CANCEL), [])

    def test_stale_session_packets_ignored(self):
        rx, audio_sink, control = make_receiver()
        start(rx, now=T0, session=SESSION)
        rx.receive(audio(0, session=SESSION), T0 + 0.01)
        stale = SESSION - 1
        rx.receive(audio(1, session=stale), T0 + 0.02)
        rx.receive(end(5, session=stale), T0 + 0.03)
        self.assertTrue(rx.is_active)
        self.assertEqual(audio_sink.frames, [bytes([0, 1])])
        self.assertEqual(control.releases, 0)
        self.assertEqual(control.sent_types(TYPE_DONE), [])

    def test_malformed_feed_is_rejected_without_disturbing_session(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        self.assertFalse(rx.feed(b"\x02\x00", T0 + 0.01))
        self.assertFalse(rx.feed(b"", T0 + 0.01))
        self.assertTrue(rx.is_active)
        self.assertTrue(rx.feed(encode_packet(audio(0)), T0 + 0.02))
        self.assertEqual(audio_sink.frames, [bytes([0, 1])])


class ExactlyOnceReleaseTests(unittest.TestCase):
    def test_release_once_across_completion_disconnect_and_duplicate_end(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        for seq in range(3):
            rx.receive(audio(seq), T0 + 0.01 * (seq + 1))
        rx.receive(end(3), T0 + 0.05)
        self.assertEqual(control.releases, 1)
        rx.receive(end(3), T0 + 0.055)  # duplicate completed END -> resend DONE only
        rx.disconnect(T0 + 0.06)
        rx.receive(end(3), T0 + 0.07)  # history cleared on disconnect
        rx.tick(T0 + 0.08)
        self.assertEqual(control.releases, 1)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [3, 3])

    def test_session_id_reused_after_disconnect(self):
        rx, audio_sink, control = make_receiver()
        start(rx, now=T0, session=1)
        rx.receive(audio(0, session=1), T0 + 0.01)
        rx.receive(audio(1, session=1), T0 + 0.02)
        rx.receive(end(2, session=1), T0 + 0.03)
        self.assertEqual(control.presses, 1)
        self.assertEqual(control.releases, 1)
        rx.disconnect(T0 + 0.04)
        start(rx, now=T0 + 100.0, session=1)
        self.assertTrue(rx.is_active)
        self.assertEqual(control.presses, 2)
        rx.receive(audio(0, session=1), T0 + 100.01)
        rx.receive(end(1, session=1), T0 + 100.02)
        self.assertFalse(rx.is_active)
        self.assertEqual(control.releases, 2)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [2, 1])
        self.assertEqual(len(audio_sink.frames), 3)

    def test_release_once_after_timeout(self):
        rx, audio_sink, control = make_receiver(stall_timeout=1.0)
        start(rx)
        rx.receive(audio(0), T0 + 0.01)
        rx.tick(T0 + 2.0)
        rx.tick(T0 + 3.0)
        rx.disconnect(T0 + 4.0)
        self.assertEqual(control.releases, 1)

    def test_no_press_for_unstarted_packet(self):
        rx, audio_sink, control = make_receiver()
        rx.receive(audio(0), T0 + 0.01)
        rx.receive(end(1), T0 + 0.02)
        self.assertEqual(control.presses, 0)
        self.assertEqual(control.releases, 0)


class EmptySessionTests(unittest.TestCase):
    def test_empty_stream_completes(self):
        rx, audio_sink, control = make_receiver()
        start(rx)
        rx.receive(end(0), T0 + 0.01)
        self.assertEqual([p.sequence for p in control.sent_types(TYPE_DONE)], [0])
        self.assertEqual(control.releases, 1)
        self.assertEqual(audio_sink.frames, [])


class GapRetryTests(unittest.TestCase):
    def test_gap_retried_after_interval(self):
        rx, audio_sink, control = make_receiver(retry_interval=0.25)
        start(rx)
        rx.receive(audio(1), T0 + 0.01)
        first = len(control.sent_types(TYPE_RESEND))
        self.assertGreaterEqual(first, 1)
        rx.tick(T0 + 0.1)  # not yet retried
        self.assertEqual(len(control.sent_types(TYPE_RESEND)), first)
        rx.tick(T0 + 0.4)  # retry window elapsed
        self.assertGreater(len(control.sent_types(TYPE_RESEND)), first)

    def test_bounded_buffer_ignores_far_ahead_frame(self):
        rx, audio_sink, control = make_receiver(max_buffer_frames=4)
        start(rx)
        rx.receive(audio(50), T0 + 0.01)
        self.assertEqual(audio_sink.frames, [])
        self.assertEqual(rx._frames, {})


if __name__ == "__main__":
    unittest.main()
