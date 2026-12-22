"""The Passport and the keyboard at the same time, and the app without a Passport."""

import unittest
from types import SimpleNamespace

import passport
from bridge import cli, controls, protocol
from bridge.direct import DirectControl, DirectSink, OverlapError
from bridge.press import Look
from bridge.selection import SelectionSnapshot


class Pipeline:
    dictation_full = busy = ask_full = ask_busy = any_busy = False
    conversation = None
    stopped_task = False

    def __init__(self):
        self.submitted = []
        self.edits = []

    def submit(self, frames, token, hwnd, validator):
        self.submitted.append((frames, validator(token)))
        return True

    def submit_edit(self, frames, token, snapshot, validator, **extra):
        self.edits.append((snapshot, extra["window"], validator(token)))
        return True


class Outbound:
    def __init__(self):
        self.sent = []

    def send(self, packet):
        self.sent.append(packet)


class TwoRecorders(unittest.TestCase):
    def setUp(self):
        self.pipeline, self.outbound = Pipeline(), Outbound()
        focus = SimpleNamespace(current=lambda: 77)
        self.selection = SimpleNamespace(capture=lambda: SelectionSnapshot(text="late"))
        self.device = DirectControl(DirectSink(self.pipeline), focus, self.outbound,
                                    pipeline=self.pipeline, selection=self.selection, edit_enabled=lambda: True)
        self.pc = DirectControl(DirectSink(self.pipeline), focus, None,
                                pipeline=self.pipeline, selection=self.selection, edit_enabled=lambda: True)
        self.device.other, self.pc.other = self.pc, self.device

    def test_one_records_at_a_time(self):
        self.pc.press()
        with self.assertRaises(OverlapError):
            self.device.press()
        with self.assertRaises(OverlapError):
            self.device.press_edit()
        self.pc._sink.write(b"x")
        self.pc._sink.flush()
        self.pc.release()
        self.device.press()
        with self.assertRaises(OverlapError):
            self.pc.press()

    def test_a_bluetooth_link_that_drops_leaves_the_pc_recording_alone(self):
        self.pc.press()
        self.pc._sink.write(b"one")
        for _ in range(3):
            self.device.link_lost()
            self.device.abort()
        self.pc._sink.write(b"two")
        self.pc._sink.flush()
        self.assertEqual(self.pipeline.submitted, [((b"one", b"two"), True)])

    def test_the_passport_gets_no_news_about_what_the_pc_heard(self):
        self.device.send(protocol.Packet(protocol.TYPE_DONE, 9, 0, b""))
        self.device.send_status(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(len(self.outbound.sent), 2)
        self.pc.press()
        self.device.send_status(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(len(self.outbound.sent), 2)

    def test_the_passport_still_gets_the_end_of_its_own_job(self):
        self.device.send(protocol.Packet(protocol.TYPE_DONE, 9, 0, b""))
        self.pipeline.any_busy = True
        self.pc.press()
        self.device.send_status(protocol.DictationStatus.TYPED(5))
        self.assertEqual(len(self.outbound.sent), 2)

    def test_the_dictation_key_does_not_stop_a_task(self):
        self.pc._sink.stop_task_press = lambda: self.fail("stopped the task")
        self.pc.press(stops_task=False)
        self.assertTrue(self.pc.recording)

    def test_a_spoken_request_uses_what_was_in_front_at_the_press(self):
        look = Look(window=12, snapshot=SelectionSnapshot(text="first"), app="Word", own=False, adapter=None)
        self.assertTrue(self.pc.press_edit(look=look))
        self.pc._sink.write(b"x")
        self.pc._sink.flush()
        snapshot, window, valid = self.pipeline.edits[0]
        self.assertEqual((snapshot.text, window, valid), ("first", 12, True))

    def test_a_selection_read_after_the_keys_are_up_is_used(self):
        class Copying:
            def needs_copy(self, snapshot):
                return True

            def copy(self):
                return SelectionSnapshot(text="copied")

        look = Look(window=12, snapshot=SelectionSnapshot(), app="", own=False, adapter=Copying())
        self.pc.press_edit(look=look)
        self.pc._sink.write(b"x")
        self.pc.finish_look(look)
        self.pc._sink.flush()
        self.assertEqual(self.pipeline.edits[0][0].text, "copied")

    def test_words_spoken_into_the_open_box_go_on_with_that_talk(self):
        self.pipeline.conversation = SimpleNamespace(window=41)
        look = Look(window=5, snapshot=None, app="", own=True, adapter=None)
        self.pc.press_edit(look=look)
        self.pc._sink.write(b"x")
        self.pc._sink.flush()
        self.assertEqual(self.pipeline.edits[0][:2], (None, 41))


class WithoutAPassport(unittest.TestCase):
    def setUp(self):
        before = dict(controls._state)
        self.addCleanup(lambda: controls._state.update(before))
        controls.update(device=False, voice=True, typing=True, dictation="ctrl_right")
        self.launcher = passport.TrayLauncher(cli, failed_wav_exists=lambda: False)
        self.launcher._session = object()
        self.launcher._state = "disconnected"
        self.event = self.launcher._make_event_handler(self.launcher._generation, "direct")

    def test_it_is_ready_and_says_what_to_press(self):
        for name in ("searching", "connect_error", "bluetooth_off", "not_paired", "disconnected"):
            self.event(name, 0)
            self.assertEqual((self.launcher.status, self.launcher.state), ("Ready", "ready"))
            self.assertEqual(
                self.launcher.detail,
                "Hold Right Ctrl and talk. Your words are typed at the cursor.")
        self.assertEqual(self.launcher.icon_colour, passport.ICON_COLOURS["ready"])

    def test_someone_with_a_passport_is_told_where_it_is(self):
        self.launcher.passport_known = True
        self.event("bluetooth_off", 0)
        self.assertEqual(self.launcher.state, "ready")
        self.assertIn("Bluetooth is off, so your Passport can't connect.", self.launcher.detail)

    def test_the_search_for_a_passport_never_hides_the_news(self):
        for status, state in ((protocol.DictationStatus.TRANSCRIBING, "transcribing"),
                              (protocol.DictationStatus.FAILED(protocol.FAILED_OTHER), "failed")):
            self.launcher.handle_dictation_status(status)
            self.event("searching", 0)
            self.assertEqual(self.launcher.state, state)

    def test_the_first_connection_is_remembered(self):
        known = []
        self.launcher.set_on_passport_known(lambda: known.append(1))
        for name in ("connected", "disconnected", "connected"):
            self.event(name, 0)
        self.assertEqual(known, [1])
        self.assertTrue(controls.has_device())
        self.assertIn("\u25b2 on the Passport, or Right Ctrl,", self.launcher.detail)

    def test_without_any_key_it_waits_for_the_passport(self):
        controls.update(voice=False, typing=False)
        self.event("searching", 0)
        self.assertEqual((self.launcher.status, self.launcher.state), (passport.WAITING, "disconnected"))


if __name__ == "__main__":
    unittest.main()
