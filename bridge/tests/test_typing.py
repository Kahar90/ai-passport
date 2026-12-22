"""Typing a request: what the box knows, and getting the answer back into the document.

``World`` keeps track of which window has the keyboard. A paste or a replacement
goes to that window, as in Windows, so a box that keeps the keyboard is caught.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from concurrent.futures import Future
from types import SimpleNamespace
from unittest import mock

import passport
from bridge import controls, copy_selection, focus, keys, press
from bridge.ask import AskConversation, AskImage, AskResult
from bridge.cells import Cells
from bridge.direct import DirectPipeline
from bridge.selection import SelectionSnapshot
from bridge.tests.hermes_fakes import FakeHermesAsker as FakeAsker

WORD, CHROME, PANEL = 11, 22, 99
PNG = AskImage("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 8)


def setUpModule():
    unittest.enterModuleContext(mock.patch.object(passport, "hermes_desktop_installed", return_value=True))
    unittest.enterModuleContext(mock.patch.object(focus, "app_name", {WORD: "Word", CHROME: "Chrome"}.get))
    unittest.enterModuleContext(mock.patch.object(copy_selection, "is_terminal", lambda window: False))


class World:
    def __init__(self):
        self.front = WORD
        self.selected = {}
        self.typed = []
        self.refuses = False  # the window in front doesn't come forward

    # focus
    def current(self):
        return self.front

    def bring_forward(self, window):
        if not self.refuses:
            self.front = window
        return not self.refuses

    # selection
    def capture(self):
        return SelectionSnapshot(text=self.selected.get(self.front), editable=True)

    def replace(self, snapshot, text):
        if self.selected.get(self.front) != snapshot.text:
            return False
        self.typed.append((self.front, text))
        return True

    # paster
    before_paste = staticmethod(lambda: None)

    def ready(self):
        self.before_paste()  # Ctrl goes up
        return True

    def paste(self, text):
        self.typed.append((self.front, text))


class Panel:
    """The Ask panel without Tk: it takes the keyboard when it is told to."""

    def __init__(self, world, on_action):
        self.world, self.on_action, self.view, self.draft = world, on_action, None, ""

    def show(self, view, activate=False):
        self.view = view
        if activate:
            self.activate()

    def activate(self):
        self.world.front = PANEL

    def handles(self):
        return (PANEL,)

    def owns_foreground(self):
        return self.world.front == PANEL

    def release_focus(self):
        pass

    def close(self):
        pass


class Typing(unittest.TestCase):
    def setUp(self):
        self.world = world = World()
        self.asker = FakeAsker(results=[])
        self.clipboard = []
        self.snips = []
        self.controller = passport.AskPanelController(
            post=lambda work: work(),
            panel_factory=lambda on_action: Panel(world, on_action),
            load_selection=lambda: world,
            clipboard_factory=lambda: SimpleNamespace(set_text=self.clipboard.append),
            snip_factory=lambda *_a: SimpleNamespace(capture=self.snips.append),
        )
        self.controller.hermes_asker = lambda: self.asker
        self.controller.resolve_desktop_target = lambda snapshot=None: "hermes"
        self.pipeline = DirectPipeline(
            SimpleNamespace(reset=lambda: None, decode=lambda frame: b""),
            SimpleNamespace(transcribe=lambda path: ""),
            world, world, selection=world, on_conversation=self.controller, companion=True,
        )
        self.addCleanup(self.pipeline.close)
        self.controller._pipeline = self.pipeline
        real = focus.give_focus
        for patch in (
            mock.patch.object(focus, "foreground", world.current),
            mock.patch.object(focus, "bring_forward", world.bring_forward),
            mock.patch.object(focus, "FOCUS_WAIT_SECONDS", 0.05),
            mock.patch.object(focus, "give_focus", lambda window, own: real(
                window, own, front=world.current, bring_forward=world.bring_forward,
                has_keyboard=lambda _w: True, sleep=lambda _s: None)),
            mock.patch("bridge.cells.start_reading", lambda window: self.reading),
            mock.patch("bridge.direct.capture_window", lambda window: None),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.reading = None

    @property
    def view(self):
        return self.controller._view_state()

    def tap(self, window=None):
        if window is not None:
            self.world.front = window
        self.controller.open_typed(self.controller.look())

    def ask(self, words, answer):
        self.asker.results.append(answer)
        self.controller._on_action("typed_submit", words)
        self.assertTrue(self.pipeline.wait_idle(5))

    def use(self):
        self.controller._on_action("use", None)
        for _ in range(500):
            if not self.controller._replacing:
                return
            __import__("time").sleep(0.01)
        self.fail("still busy with the answer")


class BoxKnowsWhatIsInFront(Typing):
    def test_selected_text_and_its_app(self):
        self.world.selected[WORD] = "hey team the deploy is late"
        self.tap()
        self.assertEqual(self.view.context, "Word \u00b7 6 words")
        self.assertEqual(self.view.conversation.window, WORD)
        self.assertEqual(self.world.front, PANEL)

    def test_no_selection_still_names_the_window(self):
        self.tap(CHROME)
        self.assertEqual((self.view.context, self.view.conversation.window), ("Chrome", CHROME))

    def test_excel_says_which_cells_and_the_question_uses_them(self):
        self.reading = Future()
        self.tap()
        self.reading.set_result(Cells("'Q3 plan'!B4:C5", "Name\tCost\nTea\t3"))
        self.assertEqual(self.view.context, "Word \u00b7 B4:C5")
        self.ask("what is the most expensive one?", AskResult("answer", "Tea"))
        self.assertIn("Tea\t3", self.asker.calls[-1]["prompt"])

    def test_dropping_it_keeps_the_talk_and_asks_about_nothing(self):
        self.world.selected[WORD] = "secret plan"
        self.tap()
        self.ask("what is this?", AskResult("answer", "A plan."))
        self.controller._on_action("drop_context", None)
        self.assertEqual((self.view.context, len(self.view.conversation.turns)), ("", 1))
        self.ask("and what is a tide?", AskResult("answer", "Water."))
        self.assertNotIn("secret plan", self.asker.calls[-1]["prompt"])
        self.assertFalse(self.asker.calls[-1]["new_chat"])

    def test_a_screen_area_joins_the_selected_text(self):
        self.world.selected[WORD] = "a label"
        self.tap()
        self.controller._on_action("add_area", None)
        self.snips[-1](PNG)
        self.assertEqual(self.view.context, "Word \u00b7 2 words \u00b7 Screen area")
        self.assertTrue(self.view.kept)
        self.ask("do these match?", AskResult("answer", "Yes."))
        self.assertEqual(self.asker.calls[-1]["images"], (PNG,))
        self.assertIn("a label", self.asker.calls[-1]["prompt"])

    def test_a_cancelled_area_goes_back_to_the_box(self):
        self.tap()
        before = self.view.conversation
        self.controller._on_action("add_area", None)
        self.world.front = WORD
        self.snips[-1](None)
        self.assertIs(self.view.conversation, before)
        self.assertEqual(self.world.front, PANEL)

    def test_too_long_a_selection_is_said_not_ignored(self):
        self.world.capture = lambda: copy_selection.CopiedSelection(too_long=True)
        self.tap()
        self.assertEqual(self.view.context, "Word \u00b7 selection too long")
        self.controller._on_action("typed_submit", "summarize this")
        self.assertTrue(self.pipeline.wait_idle(5))
        self.assertEqual(self.asker.calls, [])
        self.assertIn("too long", self.view.latest_turn.answer.lower())


class TapWithTheBoxOpen(Typing):
    def test_it_goes_on_with_the_same_talk(self):
        self.world.selected[WORD] = "one two"
        self.tap()
        talk = self.view.conversation
        self.world.selected.clear()
        self.tap(WORD)
        self.assertIs(self.view.conversation, talk)
        self.assertEqual(self.world.front, PANEL)

    def test_from_the_box_itself_nothing_changes(self):
        self.tap()
        talk = self.view.conversation
        self.tap()
        self.assertIs(self.view.conversation, talk)

    def test_another_window_is_followed(self):
        self.tap(CHROME)
        self.ask("what is a tide?", AskResult("answer", "Water."))
        self.tap(WORD)
        self.assertEqual((self.view.context, self.view.conversation.window), ("Word", WORD))
        self.assertEqual(len(self.view.conversation.turns), 1)
        self.use()
        self.assertEqual(self.world.typed, [(WORD, "Water.")])

    def test_a_new_selection_starts_over_and_the_draft_is_not_lost(self):
        self.tap(CHROME)
        self.controller._panel.draft = "half a question"
        self.world.selected[WORD] = "new text"
        self.tap(WORD)
        self.assertEqual(self.view.conversation.text, "new text")
        self.assertEqual(list(self.controller._recent), ["half a question"])

    def test_while_hermes_answers_it_never_stops_the_answer(self):
        self.tap()
        self.controller._apply(("typed_submit", "a question"))
        stopped = []
        self.controller.interrupt = lambda *a, **k: stopped.append(1)
        self.tap(WORD)
        self.assertTrue(self.view.busy)
        self.assertEqual(stopped, [])


class AnswersReachTheDocument(Typing):
    def test_a_typed_rewrite_replaces_the_selection(self):
        self.world.selected[WORD] = "long text"
        self.tap()
        self.ask("make this shorter", AskResult("replace", "short"))
        self.assertEqual(self.world.typed, [(WORD, "short")])
        self.assertEqual(self.world.front, WORD)

    def test_replace_selection_from_the_box(self):
        self.world.selected[WORD] = "long text"
        self.tap()
        self.ask("what would be shorter?", AskResult("answer", "**short**"))
        self.use()
        self.assertEqual(self.world.typed, [(WORD, "short")])
        self.assertEqual((self.view.mode, self.world.front), ("closed", WORD))

    def test_without_a_selection_it_is_typed_at_the_cursor(self):
        self.tap()
        self.ask("write a greeting", AskResult("answer", "Hello Sam"))
        self.assertEqual(self.view.can_use, "insert")
        self.use()
        self.assertEqual(self.world.typed, [(WORD, "Hello Sam")])
        self.assertEqual((self.view.mode, self.world.front), ("closed", WORD))

    def test_a_window_that_will_not_come_back_gets_nothing(self):
        self.tap()
        self.ask("write a greeting", AskResult("answer", "Hello Sam"))
        self.world.refuses = True
        self.use()
        self.assertEqual(self.world.typed, [])
        self.assertEqual(self.clipboard[-1:], ["Hello Sam"])
        self.assertIn("Answer copied", self.view.error)

    def test_switching_windows_with_ctrl_still_down_types_nothing_there(self):
        self.tap()
        self.ask("write a greeting", AskResult("answer", "Hello Sam"))
        self.world.before_paste = lambda: setattr(self.world, "front", CHROME)
        self.use()
        self.assertEqual((self.world.typed, self.clipboard[-1:]), ([], ["Hello Sam"]))

    def test_a_terminal_never_gets_it_typed(self):
        self.tap()
        self.ask("a command to list files", AskResult("answer", "dir"))
        with mock.patch.object(copy_selection, "is_terminal", lambda window: True):
            self.use()
        self.assertEqual((self.world.typed, self.clipboard[-1:]), ([], ["dir"]))

    def test_after_dropping_the_window_it_is_only_copied(self):
        self.tap()
        self.controller._on_action("drop_context", None)
        self.ask("what is a tide?", AskResult("answer", "Water."))
        self.assertEqual(self.view.can_use, "copy")
        self.use()
        self.assertEqual((self.world.typed, self.clipboard[-1:]), ([], ["Water."]))

    def test_closing_gives_the_keyboard_back(self):
        self.tap(CHROME)
        self.controller._on_action("close", None)
        self.assertEqual(self.world.front, CHROME)

    def test_closing_leaves_a_window_the_user_went_to_alone(self):
        self.tap(CHROME)
        self.world.front = WORD
        self.controller._on_action("close", None)
        self.assertEqual(self.world.front, WORD)


class Recent(Typing):
    def test_newest_first_without_repeats_or_buttons(self):
        self.tap()
        for words in ("one", "two", "one", "Next step", "I clicked it"):
            self.controller._remember(words)
        self.assertEqual(list(self.controller._recent), ["one", "two"])

    def test_a_draft_closed_with_escape_comes_back(self):
        self.tap()
        self.controller._panel.draft = "not sent yet"
        self.controller._on_action("close", None)
        self.assertEqual(list(self.controller._recent), ["not sent yet"])


class ModifierKeys(unittest.TestCase):
    def wait(self, held, seconds=1.0):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        return keys.wait_for_modifiers(
            seconds, held=lambda: held(now[0]), sleep=sleep, clock=lambda: now[0]), now[0]

    def test_waits_until_they_are_up(self):
        done, at = self.wait(lambda now: (0xA2, 0xA4) if now < 0.3 else ())
        self.assertTrue(done)
        self.assertAlmostEqual(at, 0.3, delta=0.02)

    def test_gives_up(self):
        self.assertFalse(self.wait(lambda now: (0xA2,))[0])

    def test_ctrl_c_is_never_sent_with_alt_down(self):
        from bridge import selection

        sent = []
        sink = SimpleNamespace(down=sent.append, up=sent.append)
        with mock.patch.object(keys, "WindowsKeySink", lambda: sink), \
                mock.patch.object(keys, "wait_for_modifiers", lambda: False):
            with self.assertRaises(Exception):
                selection._send_ctrl("c")
        self.assertEqual(sent, [])


class GiveFocus(unittest.TestCase):
    def give(self, front, comes=True, window=WORD):
        state = {"front": front, "now": 0.0}

        def bring(hwnd):
            if comes:
                state["front"] = hwnd

        def sleep(seconds):
            state["now"] += seconds

        done = focus.give_focus(
            window, (PANEL,), front=lambda: state["front"], bring_forward=bring,
            has_keyboard=lambda _w: True, sleep=sleep, clock=lambda: state["now"])
        return done, state["front"]

    def test_from_the_panel(self):
        self.assertEqual(self.give(PANEL), (True, WORD))

    def test_never_takes_it_from_another_window(self):
        self.assertEqual(self.give(CHROME), (True, CHROME))

    def test_says_when_it_did_not_work(self):
        self.assertFalse(self.give(PANEL, comes=False)[0])
        self.assertFalse(self.give(PANEL, window=0)[0])


class Looking(unittest.TestCase):
    def adapter(self, seen, copied):
        calls = []

        class Adapter:
            look = staticmethod(lambda: calls.append("look") or seen)
            needs_copy = staticmethod(copy_selection.AnySelection.needs_copy)

            @staticmethod
            def copy(wait=None):
                calls.append("copy")
                return copied

        return Adapter, calls

    def test_ctrl_c_waits_for_finish(self):
        adapter, calls = self.adapter(SelectionSnapshot(), copy_selection.CopiedSelection(text="found"))
        seen = press.look(lambda: adapter, front=lambda: WORD)
        self.assertEqual((calls, seen.text), (["look"], ""))
        with mock.patch.object(sys, "platform", "win32"):
            seen.finish(quick=True)
        self.assertEqual((calls, seen.text), (["look", "copy"], "found"))

    def test_no_ctrl_c_when_ui_automation_knows(self):
        adapter, calls = self.adapter(SelectionSnapshot(_final=True), None)
        press.look(lambda: adapter, front=lambda: WORD).finish()
        self.assertEqual(calls, ["look"])

    def test_the_panel_is_never_read(self):
        adapter, calls = self.adapter(SelectionSnapshot(text="draft"), None)
        seen = press.look(lambda: adapter, (PANEL,), front=lambda: PANEL)
        self.assertTrue(seen.own)
        self.assertEqual(calls, [])

    def test_the_desktop_is_nothing(self):
        with mock.patch.object(press, "_window_class", lambda window: "Progman"):
            self.assertEqual(press.look(lambda: None, front=lambda: 5).window, 0)

    def test_words(self):
        talk = AskConversation.start(SimpleNamespace(text="\u4f60\u597d" * 40, editable=True))
        self.assertEqual(press.context_words("", talk), "Selected text \u00b7 80 characters")
        self.assertEqual(press.context_words("", AskConversation.companion(0)), "")
        self.assertEqual(press.context_words("Paint", AskConversation.from_image(PNG)), "Screen area")


class Wording(unittest.TestCase):
    def setUp(self):
        self.addCleanup(controls.update, device=False, voice=False, typing=False)

    def test_names_only_what_is_there(self):
        controls.update(device=False, voice=False)
        self.assertEqual(controls.ask_hint(), "Esc to close")
        controls.update(voice=True, typing=True)
        self.assertEqual(controls.ask_hint(), "Hold Ctrl+Alt+Space to speak \u00b7 Esc to close")
        self.assertEqual(controls.dictate(), "Right Ctrl")
        controls.update(device=True)
        self.assertEqual((controls.dictate(), controls.speak()), ("\u25b2", "\u25bc"))


if __name__ == "__main__":
    unittest.main()
