import os
import queue
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import controls
from bridge.config import Config
from bridge.direct import MinutesNotFoundError
from bridge.onboarding import (
    FAILURES,
    CheckMinutesAgain,
    CodeRequested,
    MinutesChecked,
    PairFinished,
    ScanFinished,
    SetupController,
    SetupState,
    Step,
    SubmitCode,
    SubmitName,
    TryAgain,
    UseKeyboard,
    transition,
)
from bridge.pairing import PairOutcome
from bridge.ui import page_for

ADDRESS = "06:05:04:03:02:01"


def run(state, *events):
    for event in events:
        state = transition(state, event)
    return state


class TransitionTests(unittest.TestCase):
    def test_happy_path_reaches_done(self):
        state = run(
            SetupState(name="Old"),
            SubmitName("  Desk PC  "),
            MinutesChecked(True),
            ScanFinished(ADDRESS),
            CodeRequested(),
            SubmitCode("123 456".replace(" ", "")),
            PairFinished(PairOutcome.PAIRED),
        )
        self.assertEqual(state.step, Step.DONE)
        self.assertEqual(state.name, "Desk PC")
        self.assertEqual(state.address, ADDRESS)
        self.assertEqual(state.error, "")

    def test_blank_name_stays_on_name_with_an_error(self):
        state = run(SetupState(), SubmitName("   "))
        self.assertEqual(state.step, Step.NAME)
        self.assertIn("name", state.error)

    def test_missing_minutes_waits_until_checked_again(self):
        state = run(SetupState(), SubmitName("PC"), MinutesChecked(False))
        self.assertEqual((state.step, state.minutes_missing), (Step.MINUTES, True))
        state = run(state, CheckMinutesAgain())
        self.assertFalse(state.minutes_missing)
        self.assertEqual(run(state, MinutesChecked(True)).step, Step.FIND)

    def test_scan_error_keeps_looking(self):
        find = run(SetupState(), SubmitName("PC"), MinutesChecked(True))
        state = run(find, ScanFinished(error="Turn on Bluetooth"))
        self.assertEqual(state.step, Step.FIND)
        self.assertEqual(state.error, "Turn on Bluetooth")
        self.assertEqual(run(state, ScanFinished(ADDRESS)).error, "")

    def test_short_code_is_refused(self):
        code = run(
            SetupState(), SubmitName("PC"), MinutesChecked(True),
            ScanFinished(ADDRESS), CodeRequested(),
        )
        state = run(code, SubmitCode("12345"))
        self.assertEqual(state.step, Step.CODE)
        self.assertIn("6 digits", state.error)

    def test_each_failure_explains_itself_and_try_again_scans(self):
        link = run(SetupState(), SubmitName("PC"), MinutesChecked(True), ScanFinished(ADDRESS))
        for outcome, text in FAILURES.items():
            failed = run(link, PairFinished(outcome))
            self.assertEqual(failed.step, Step.FAILED)
            self.assertEqual(failed.error, text)
            again = run(failed, TryAgain())
            self.assertEqual((again.step, again.address), (Step.FIND, ""))

    def test_events_out_of_order_change_nothing(self):
        start = SetupState()
        for event in (
            MinutesChecked(True), ScanFinished(ADDRESS), CodeRequested(),
            SubmitCode("123456"), PairFinished(PairOutcome.PAIRED), TryAgain(),
        ):
            self.assertIs(transition(start, event), start)


class PagesTests(unittest.TestCase):
    def test_every_step_has_a_heading_and_a_way_forward(self):
        for step in Step:
            for missing in (False, True):
                for flag in ("minutes_missing", "model_missing"):
                    page = page_for(SetupState(step=step, error="x", **{flag: missing}))
                    self.assertTrue(page.heading)
                    self.assertTrue(page.button or page.busy, step)

    def test_find_step_shows_the_passport_buttons(self):
        page = page_for(SetupState(step=Step.FIND))
        self.assertEqual(page.image, "menu-pair")
        self.assertIn("Pair a computer", page.body)
        # The companion works without the hardware, so setup never traps the user here.
        self.assertEqual(page.button, "No, use my keyboard")

    def test_failed_step_shows_the_reason(self):
        failed = SetupState(step=Step.FAILED, error=FAILURES[PairOutcome.REJECTED])
        self.assertEqual(page_for(failed).body, FAILURES[PairOutcome.REJECTED])


class Harness:
    """Runs the controller like the window does: work on threads, events on one queue."""

    def __init__(self, test, *, minutes=True, scans=(ADDRESS,), outcome=PairOutcome.PAIRED,
                 saved=None):
        self.posted = queue.Queue()
        self.states = []
        self.paired = 0
        self.saved = []
        self.codes = []
        self.pair_calls = []
        self._scans = list(scans)
        self._outcome = outcome
        self._minutes = minutes
        self.has_model = True
        self.opened = []
        self.controller = SetupController(
            post=self.posted.put,
            on_change=self.states.append,
            on_paired=self._on_paired,
            find_minutes=self._find_minutes,
            has_model=lambda: self.has_model,
            open_engine=self.opened.append,
            scan=self._scan,
            pair=self._pair,
            load_config=lambda: saved,
            save_config=self.saved.append,
            default_name=lambda: "Laptop",
        )
        test.addCleanup(self.controller.close)

    def _on_paired(self):
        self.paired += 1

    def _find_minutes(self):
        if not self._minutes:
            raise MinutesNotFoundError("missing")
        return "minutes.exe"

    async def _scan(self):
        return self._scans.pop(0) if self._scans else ""

    def _pair(self, address, get_code):
        self.pair_calls.append(address)
        self.codes.append(get_code())
        return self._outcome

    def pump_until(self, step, timeout=3.0):
        while self.controller.state.step is not step:
            self.posted.get(timeout=timeout)()
        return self.controller.state


class ControllerTests(unittest.TestCase):
    def test_full_setup_saves_the_name_and_pairs_with_the_code(self):
        h = Harness(self, saved=Config(name="Old", mode="cable"))
        self.assertEqual(h.controller.state.name, "Old")
        h.controller.dispatch(SubmitName("Desk PC"))
        self.assertEqual(h.saved, [Config(name="Desk PC", mode="cable")])
        h.pump_until(Step.CODE)
        self.assertEqual(h.pair_calls, [ADDRESS])
        h.controller.dispatch(SubmitCode("123456"))
        h.pump_until(Step.DONE)
        self.assertEqual(h.codes, ["123456"])
        self.assertEqual(h.paired, 1)

    def test_new_computer_uses_the_default_name_and_direct_mode(self):
        h = Harness(self)
        self.assertEqual(h.controller.state.name, "Laptop")
        h.controller.dispatch(SubmitName("Laptop"))
        self.assertEqual(h.saved, [Config(name="Laptop", mode="direct")])

    def test_scans_until_the_passport_shows_up(self):
        h = Harness(self, scans=("", "", ADDRESS))
        h.controller.dispatch(SubmitName("PC"))
        h.pump_until(Step.CODE)
        self.assertEqual(h.pair_calls, [ADDRESS])

    def test_without_a_passport_setup_ends_with_the_keyboard(self):
        h = Harness(self, scans=())
        h.controller.dispatch(SubmitName("PC"))
        h.pump_until(Step.FIND)
        h.controller.dispatch(UseKeyboard())
        self.assertEqual(h.controller.state.step, Step.DONE)
        self.assertEqual((h.paired, h.pair_calls), (1, []))
        h.controller.dispatch(ScanFinished(address=ADDRESS))  # the last scan ends late
        self.assertEqual(h.controller.state.step, Step.DONE)

    def test_the_last_page_names_the_keys_or_the_buttons(self):
        before = dict(controls._state)
        self.addCleanup(lambda: controls._state.update(before))
        controls.update(device=False, voice=True, typing=True, dictation="ctrl_right")
        page = page_for(SetupState(step=Step.DONE))
        self.assertTrue(page.try_it)
        self.assertFalse(page.image)
        self.assertIn("Hold Right Ctrl", page.body)
        self.assertIn("tap Ctrl+Alt+Space", page.body)
        self.assertIn("on the Passport", page_for(SetupState(step=Step.DONE, address=ADDRESS)).body)
        controls.update(voice=False)
        self.assertFalse(page_for(SetupState(step=Step.DONE)).try_it)

    def test_missing_minutes_is_checked_again_on_request(self):
        h = Harness(self, minutes=False)
        h.controller.dispatch(SubmitName("PC"))
        while not h.controller.state.minutes_missing:
            h.posted.get(timeout=3.0)()
        h._minutes = True
        h.controller.dispatch(CheckMinutesAgain())
        h.pump_until(Step.FIND)

    def test_a_new_computer_gets_a_speech_model_before_pairing(self):
        h = Harness(self)
        h.has_model = False
        h.controller.dispatch(SubmitName("PC"))
        while not h.controller.state.model_missing:
            h.posted.get(timeout=3.0)()
        self.assertIn("speech model", page_for(h.controller.state).heading)
        h.controller.choose_model()
        while not h.opened:
            h.posted.get(timeout=3.0)()
        self.assertEqual(h.opened, ["minutes.exe"])
        h.has_model = True
        h.pump_until(Step.FIND, timeout=5.0)
        self.assertFalse(h.controller.state.model_missing)

    def test_rejected_code_fails_and_try_again_pairs_again(self):
        h = Harness(self, scans=(ADDRESS, ADDRESS), outcome=PairOutcome.REJECTED)
        h.controller.dispatch(SubmitName("PC"))
        h.pump_until(Step.CODE)
        h.controller.dispatch(SubmitCode("000000"))
        failed = h.pump_until(Step.FAILED)
        self.assertEqual(failed.error, FAILURES[PairOutcome.REJECTED])
        self.assertEqual(h.paired, 0)
        h._outcome = PairOutcome.PAIRED
        h.controller.dispatch(TryAgain())
        h.pump_until(Step.CODE)
        h.controller.dispatch(SubmitCode("111111"))
        h.pump_until(Step.DONE)
        self.assertEqual(h.pair_calls, [ADDRESS, ADDRESS])

    def test_closing_releases_a_pairing_that_waits_for_the_code(self):
        h = Harness(self)
        h.controller.dispatch(SubmitName("PC"))
        h.pump_until(Step.CODE)
        h.controller.close()
        deadline = threading.Event()
        while not h.codes and not deadline.wait(0.01):
            pass
        self.assertEqual(h.codes, [None])
        h.controller.dispatch(SubmitCode("123456"))
        self.assertEqual(h.controller.state.step, Step.CODE)

    def test_a_name_that_cannot_be_saved_stays_on_the_name_step(self):
        h = Harness(self)

        def refuse(config):
            raise OSError("read only")

        h.controller._save_config = refuse
        h.controller.dispatch(SubmitName("PC"))
        self.assertEqual(h.controller.state.step, Step.NAME)
        self.assertIn("save", h.controller.state.error)


if __name__ == "__main__":
    unittest.main()
