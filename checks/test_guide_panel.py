"""Guide panel continuity, placement, actions and passive-cue regression tests."""

from __future__ import annotations

import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge.ask_panel as ask_panel
from bridge.ask import AskConversation, AskTurn
from bridge.ask_panel import (
    CHECK_STEP_TEXT,
    NEXT_STEP_TEXT,
    AskPanel,
    PanelView,
    _overlap_area,
    place_guide,
)
from bridge.guide import GuideStep
from bridge.guide_ink import layout_guide
from bridge.guide_presenter import GuidePresenter


def guide(label="View", style="ring", more=True, number=2):
    return SimpleNamespace(label=label, style=style, more=more, number=number)


def conversation(
    answer="Click the View tab.",
    *,
    guide_step=None,
    editable=True,
    question="Where is the View tab?",
    extra_turns=(),
):
    base = AskConversation.start(SimpleNamespace(text="Selected text", editable=editable))
    if guide_step is None:
        guide_step = GuideStep("View", "ring", True, 2)
    turn = AskTurn(
        question,
        answer,
        typed=True,
        used_screen=True,
        guide=guide_step,
    )
    return replace(base, turns=(turn,) + tuple(extra_turns))


def pump(root, seconds=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            root.update()
        except Exception:
            return
        time.sleep(0.005)


class ClickWatchContinuityTests(unittest.TestCase):
    class FakeRoot:
        def __init__(self):
            self.scheduled = []

        def after(self, _ms, callback):
            self.scheduled.append(callback)
            return "after#1"

        def after_cancel(self, _id):
            pass

    def _panel(self, view):
        actions = []
        panel = AskPanel.__new__(AskPanel)
        panel._docked = False
        panel._root = self.FakeRoot()
        panel._on_action = lambda name, payload: actions.append((name, payload))
        panel._visible = True
        panel._rect = (100, 100, 400, 300)
        panel._click_id = None
        panel._view = view
        panel._entry = None
        state = {"down": False, "pos": (10, 10)}
        for name, value in (
            ("_IS_WINDOWS", True),
            ("_mouse_buttons_down", lambda: state["down"]),
            ("_cursor_pos", lambda: state["pos"]),
        ):
            patcher = mock.patch.object(ask_panel, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        panel._start_click_watch()
        return panel, state, actions

    def test_guide_click_through_keeps_panel_open_until_escape_or_close(self):
        conv = conversation()
        for view in (
            PanelView(mode="compact", conversation=conv),
            PanelView(mode="compact", conversation=conv, busy=True, pending=NEXT_STEP_TEXT),
        ):
            with self.subTest(busy=view.busy):
                panel, state, actions = self._panel(view)
                state["down"] = True
                panel._tick_click_watch()
                self.assertEqual(actions, [])
                self.assertIsNotNone(panel._click_id)
                panel._on_escape()
                self.assertEqual(actions, [("close", None)])

    def test_non_guide_click_away_and_non_guide_follow_up_still_close(self):
        plain = AskTurn("Where?", "Answer.")
        conv = AskConversation.start(SimpleNamespace(text="Selected", editable=True))
        conv = replace(conv, turns=(plain,))
        panel, state, actions = self._panel(
            PanelView(mode="compact", conversation=conv)
        )
        state["down"] = True
        panel._tick_click_watch()
        self.assertEqual(actions, [("close", None)])

        earlier_guide = AskTurn(
            "Where?", "Click View.", guide=GuideStep("View", "ring", False, 1)
        )
        latest_plain = AskTurn("Next?", "All done.")
        conv2 = replace(conv, turns=(earlier_guide, latest_plain))
        panel2, state2, actions2 = self._panel(
            PanelView(mode="compact", conversation=conv2)
        )
        state2["down"] = True
        panel2._tick_click_watch()
        self.assertEqual(actions2, [("close", None)])


class GuidePlacementTests(unittest.TestCase):
    WORK = (0, 0, 1920, 1080)
    SIZE = (440, 300)

    def test_guide_defaults_bottom_right_and_moves_only_when_obscuring(self):
        default = place_guide(self.SIZE, self.WORK, 12)
        self.assertEqual(default, (1468, 768, 440, 300))
        self.assertEqual(
            place_guide(self.SIZE, self.WORK, 12, target=(100, 100, 260, 160)),
            default,
        )
        moved = place_guide(
            self.SIZE, self.WORK, 12, target=(1500, 800, 1600, 850)
        )
        self.assertEqual(moved, (12, 768, 440, 300))
        moved_caption = place_guide(
            self.SIZE,
            self.WORK,
            12,
            target=(1500, 650, 1560, 680),
            caption=(1400, 700, 1800, 780),
        )
        self.assertEqual(moved_caption, (12, 768, 440, 300))
        moved_negative = place_guide(
            self.SIZE, (-1920, 0, 0, 1080), 12, target=(-400, 800, -300, 850)
        )
        self.assertEqual(moved_negative, (-1908, 768, 440, 300))


class TkPanelTestCase(unittest.TestCase):
    WORK = (0, 0, 1366, 768)

    def setUp(self):
        try:
            import tkinter as tk
        except Exception:
            self.skipTest("tkinter unavailable")
        try:
            self.root = tk.Tk()
        except Exception:
            self.skipTest("no display for tkinter")
        self.root.withdraw()
        self.addCleanup(self._destroy_root)
        for name, value in (
            ("_work_area", lambda _top: self.WORK),
            ("_animations_enabled", lambda: False),
            ("_fine_timer", lambda _on: None),
        ):
            patcher = mock.patch.object(ask_panel, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _destroy_root(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _panel(self, scale=1.0, actions=None):
        received = actions if actions is not None else []
        panel = AskPanel(
            self.root,
            lambda name, payload: received.append((name, payload)),
            scale=scale,
        )
        self.addCleanup(panel.close)
        return panel, received

    def _show(self, panel, view):
        panel.show(view, activate=False)
        self.root.update()

    def _edge(self, panel):
        x, y, width, height = panel.bounds()
        return x, y, x + width, y + height

    def _buttons(self, panel):
        buttons = []
        for child in panel._actions.winfo_children():
            if child.winfo_class() != "Canvas":
                continue
            text = ""
            for item in child.find_all():
                if child.type(item) == "text":
                    text = child.itemcget(item, "text")
                    break
            buttons.append((text, child))
        return buttons

    def test_actual_tk_guide_anchors_bottom_right_and_avoids_target_or_caption(self):
        for scale in (1.0, 1.5):
            with self.subTest(scale=scale):
                panel, _actions = self._panel(scale=scale)
                view = PanelView(
                    mode="compact",
                    conversation=conversation(guide_step=GuideStep("View", "ring", True, 2)),
                )
                self._show(panel, view)
                self.assertTrue(panel._top.winfo_ismapped())
                margin = panel.px(ask_panel.PANEL_MARGIN)
                default = self._edge(panel)
                self.assertEqual(default[2], self.WORK[2] - margin)
                self.assertEqual(default[3], self.WORK[3] - margin)

                target = (
                    default[0] + 30,
                    default[1] + 30,
                    default[0] + 130,
                    default[1] + 80,
                )
                panel.avoid_target(target)
                self.root.update()
                moved = self._edge(panel)
                self.assertNotEqual(moved, default)
                self.assertEqual(_overlap_area(moved, target), 0)
                self.assertEqual(moved[0], margin)

                far = (10, 10, 60, 40)
                panel.avoid_target(far)
                self.root.update()
                self.assertEqual(self._edge(panel), default)

                caption_text = "Click the View tab."
                target2 = (
                    default[0] + (default[2] - default[0] - 60) // 2,
                    default[1] - 70,
                    default[0] + (default[2] - default[0] - 60) // 2 + 60,
                    default[1] - 40,
                )
                layout = layout_guide(
                    target2,
                    caption_text,
                    self.WORK,
                    style="ring",
                    step=2,
                    scale=scale,
                )
                self.assertEqual(_overlap_area(default, target2), 0)
                self.assertGreater(_overlap_area(default, layout.caption_rect), 0)
                panel.avoid_target(target2)
                self.root.update()
                avoided = self._edge(panel)
                self.assertNotEqual(avoided, default)
                self.assertEqual(_overlap_area(avoided, target2), 0)
                self.assertEqual(_overlap_area(avoided, layout.caption_rect), 0)

    def test_non_guide_placement_is_unchanged_and_ignores_avoid_target(self):
        panel, _actions = self._panel()
        conv = AskConversation.start(SimpleNamespace(text="Selected", editable=True))
        conv = replace(conv, turns=(AskTurn("What?", "Plain answer."),))
        with mock.patch.object(self.root, "winfo_pointerxy", lambda: (500, 400)):
            self._show(panel, PanelView(mode="compact", conversation=conv))
        before = panel.bounds()
        self.assertEqual(before[:2], (512, 412))
        x, y, width, height = before
        panel.avoid_target((x + 10, y + 10, x + 80, y + 50))
        self.root.update()
        self.assertEqual(panel.bounds(), before)

    def test_next_step_and_check_step_dispatch_explicit_verification(self):
        panel, actions = self._panel()
        conv = conversation(guide_step=GuideStep("View", "ring", False, 2))
        self._show(panel, PanelView(mode="compact", conversation=conv))
        self.assertEqual(actions, [])
        buttons = dict(self._buttons(panel))
        self.assertIn(CHECK_STEP_TEXT, buttons)
        self.assertNotIn(NEXT_STEP_TEXT, buttons)
        self.assertEqual(buttons[CHECK_STEP_TEXT].button_kind, "secondary")
        self.assertNotIn("Copy", buttons)
        buttons[CHECK_STEP_TEXT].event_generate("<Button-1>", x=5, y=5, when="now")
        self.root.update()
        self.assertEqual(actions, [("typed_submit", CHECK_STEP_TEXT)])

        panel2, actions2 = self._panel()
        conv2 = conversation(guide_step=GuideStep("View", "ring", True, 2))
        self._show(panel2, PanelView(mode="compact", conversation=conv2))
        self.assertEqual(actions2, [])
        buttons2 = dict(self._buttons(panel2))
        self.assertIn(NEXT_STEP_TEXT, buttons2)
        self.assertNotIn(CHECK_STEP_TEXT, buttons2)
        self.assertEqual(buttons2[NEXT_STEP_TEXT].button_kind, "primary")
        buttons2[NEXT_STEP_TEXT].event_generate("<Button-1>", x=5, y=5, when="now")
        self.root.update()
        self.assertEqual(actions2, [("typed_submit", NEXT_STEP_TEXT)])

    def test_guide_header_shows_step_and_keeps_other_headers(self):
        panel, _actions = self._panel()
        conv = conversation(guide_step=GuideStep("View", "ring", True, 2))
        self._show(panel, PanelView(mode="compact", conversation=conv))
        self.assertIn("Guide \u00b7 Step 2", panel._source_label.cget("text"))
        plain = AskConversation.start(SimpleNamespace(text="Selected", editable=False))
        plain = replace(plain, turns=(AskTurn("What?", "Answer."),))
        self._show(panel, PanelView(mode="compact", conversation=plain))
        self.assertIn("Read-only page", panel._source_label.cget("text"))

    def test_compact_guide_advance_shows_goal_without_changing_history(self):
        goal = "Where is the View tab?"
        first = AskTurn(goal, "Click View.", guide=GuideStep("View", "ring", True, 1, goal=goal))
        advance = AskTurn(NEXT_STEP_TEXT, "Next.", typed=True,
                          guide=GuideStep("View", "ring", True, 2, goal=goal))
        self.assertEqual(
            AskPanel._compact_guide_question((first, advance), advance), (goal, True)
        )
        self.assertEqual(advance.question, NEXT_STEP_TEXT)

    def test_actual_tk_long_text_fits_at_100_and_150_percent(self):
        long_answer = " ".join(
            [
                "Follow the highlighted control on the right side and then check the next setting carefully."
            ]
            * 32
        )
        long_question = (
            "Where do I click to open the View tab, find the advanced setting, "
            "and then confirm the change without losing my selection?"
        )
        for scale in (1.0, 1.5):
            with self.subTest(scale=scale):
                panel, _actions = self._panel(scale=scale)
                conv = conversation(
                    long_answer,
                    guide_step=GuideStep("View", "ring", True, 2),
                    question=long_question,
                )
                self._show(panel, PanelView(mode="compact", conversation=conv))
                self.assertTrue(panel._top.winfo_ismapped())
                left, top, right, bottom = self._edge(panel)
                self.assertGreaterEqual(left, self.WORK[0])
                self.assertGreaterEqual(top, self.WORK[1])
                self.assertLessEqual(right, self.WORK[2])
                self.assertLessEqual(bottom, self.WORK[3])
                self.assertLessEqual(
                    panel._content.winfo_reqheight(),
                    panel._body.winfo_height(),
                )
                self.assertLessEqual(
                    panel._footer.winfo_y() + panel._footer.winfo_height(),
                    panel._content.winfo_height(),
                )
                self.assertLessEqual(
                    panel._input_frame.winfo_y() + panel._input_frame.winfo_height(),
                    panel._content.winfo_height(),
                )
                actions_frame = panel._actions
                mapped = [
                    child
                    for child in actions_frame.winfo_children()
                    if child.winfo_class() == "Canvas" and child.winfo_ismapped()
                ]
                self.assertTrue(mapped)
                for child in mapped:
                    self.assertGreaterEqual(child.winfo_x(), 0)
                    self.assertLessEqual(
                        child.winfo_x() + child.winfo_width(),
                        actions_frame.winfo_width(),
                    )
                texts = [text for text, _button in self._buttons(panel)]
                self.assertIn("Show all", texts)


class FakeUi:
    def __init__(self):
        self.jobs = []
        self.timers = {}
        self.next_id = 1

    def post(self, work):
        self.jobs.append(work)

    def drain(self):
        while self.jobs:
            self.jobs.pop(0)()

    def after(self, delay, work):
        ident = self.next_id
        self.next_id += 1
        self.timers[ident] = work
        return ident

    def cancel(self, ident):
        self.timers.pop(ident, None)


class FakeWatcher:
    def __init__(self):
        self.events = []
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1
        self.events.clear()

    def drain(self):
        events, self.events = self.events, []
        return events


class FakeWorker:
    def __init__(self):
        self.jobs = []

    def __call__(self, work):
        self.jobs.append(work)

    def run(self):
        jobs, self.jobs = self.jobs, []
        for work in jobs:
            work()


class FakeInk:
    def __init__(self):
        self.shows = []
        self.clears = 0

    def show(self, target, caption, work, style="ring", step=0):
        self.shows.append((target, caption, work, style, step))

    def clear(self):
        self.clears += 1

    def close(self):
        pass


class PresenterTargetTests(unittest.TestCase):
    HWND = 100
    BOUNDS = (0, 0, 1000, 800)
    TARGET = (100, 120, 260, 160)

    def _presenter(self, targets=None, locate_rect="default"):
        ui = FakeUi()
        worker = FakeWorker()
        watcher = FakeWatcher()
        ink = FakeInk()
        state = {
            "fg": self.HWND,
            "rect": self.BOUNDS,
            "locate": self.TARGET if locate_rect == "default" else locate_rect,
        }

        def locate(_hwnd, _label, _bounds, _image):
            if callable(state["locate"]):
                return state["locate"]()
            return state["locate"]

        presenter = GuidePresenter(
            object(),
            1.0,
            schedule=ui.post,
            after=ui.after,
            cancel=ui.cancel,
            ink_factory=lambda _root, _scale: ink,
            locate=locate,
            foreground=lambda: state["fg"],
            window_rect=lambda _hwnd: state["rect"],
            work_area=lambda _bounds: self.BOUNDS,
            watcher_factory=lambda: watcher,
            spawn=worker,
            on_target=None if targets is None else targets.append,
            timeout_ms=12000,
            poll_ms=150,
        )
        self.addCleanup(presenter.close)
        return presenter, ui, worker, watcher, ink, state

    def _result(self, frame=(HWND, BOUNDS, b"png")):
        return SimpleNamespace(
            mode="answer",
            text="Click the View tab.",
            guide=guide(),
            guide_frame=frame,
        )

    def _conversation(self):
        base = AskConversation.companion(self.HWND)
        return replace(
            base,
            turns=(
                SimpleNamespace(
                    question="Where?",
                    answer="Click the View tab.",
                    mode="answer",
                    guide=guide(),
                ),
            ),
        )

    def test_on_target_is_called_only_when_confirmed_and_errors_are_ignored(self):
        targets = []
        presenter, ui, worker, _watcher, ink, state = self._presenter(targets)
        conv = self._conversation()
        self.assertTrue(presenter.present(self._result(), conv, "caption"))
        worker.run()
        self.assertEqual(targets, [])
        ui.drain()
        self.assertEqual(targets, [self.TARGET])
        self.assertEqual(len(ink.shows), 1)

        targets.clear()
        state["locate"] = None
        presenter.present(self._result(), conv, "caption")
        worker.run()
        ui.drain()
        self.assertEqual(targets, [])

        state["locate"] = self.TARGET
        state["fg"] = 999
        presenter.present(self._result(), conv, "caption")
        worker.run()
        ui.drain()
        self.assertEqual(targets, [])

        def broken(_rect):
            raise RuntimeError("callback failed")

        presenter._on_target = broken
        state["fg"] = self.HWND
        self.assertTrue(presenter.present(self._result(), conv, "caption"))
        worker.run()
        ui.drain()
        self.assertEqual(len(ink.shows), 2)
        self.assertTrue(ui.timers)

    def test_scroll_or_press_during_inflight_locate_never_shows_stale_cue(self):
        for event in (("scroll",), ("click", 10, 10), ("press", 10, 10)):
            with self.subTest(event=event):
                presenter, ui, worker, watcher, ink, _state = self._presenter()
                conv = self._conversation()
                presenter.present(self._result(), conv, "caption")
                watcher.events.append(event)
                worker.run()
                ui.drain()
                self.assertEqual(ink.shows, [])

    def test_a_late_press_does_not_reach_the_next_pointer(self):
        presenter, ui, worker, watcher, ink, _state = self._presenter()
        pressed = []
        presenter._on_press = lambda: pressed.append(1)
        presenter.present(self._result(), self._conversation(), "caption")
        watcher.events.append(("click", 110, 130))
        worker.run()
        presenter.present(self._result(), self._conversation(), "next")
        ui.drain()
        worker.run()
        ui.drain()
        self.assertEqual(pressed, [])
        self.assertEqual(len(ink.shows), 1)

    def test_press_on_the_control_is_reported_once(self):
        def press_while_pointing(presenter, ui, worker, watcher, state):
            worker.run()
            ui.drain()
            watcher.events.append(("click", 110, 130))
            state["fg"] = 999  # the press opened a dialog
            list(ui.timers.values())[-1]()

        def press_during_lookup(presenter, ui, worker, watcher, state):
            watcher.events.append(("click", 110, 130))
            worker.run()
            ui.drain()

        def press_elsewhere(presenter, ui, worker, watcher, state):
            worker.run()
            ui.drain()
            watcher.events.append(("click", 10, 10))
            list(ui.timers.values())[-1]()

        for act, expected in ((press_while_pointing, 1), (press_during_lookup, 1), (press_elsewhere, 0)):
            with self.subTest(act=act.__name__):
                presenter, ui, worker, watcher, _ink, state = self._presenter()
                presses = []
                presenter._on_press = lambda: presses.append(1)
                presenter.present(self._result(), self._conversation(), "caption")
                act(presenter, ui, worker, watcher, state)
                self.assertEqual(len(presses), expected)
                self.assertEqual(presenter._active is None, bool(expected))

    def test_press_inside_locate_callback_and_before_ui_show_are_dropped(self):
        presenter, ui, worker, watcher, ink, state = self._presenter()
        conv = self._conversation()

        def locate_then_press():
            watcher.events.append(("click", 5, 5))
            return self.TARGET

        state["locate"] = locate_then_press
        presenter.present(self._result(), conv, "caption")
        worker.run()
        self.assertEqual(ink.shows, [])
        ui.drain()
        self.assertEqual(ink.shows, [])

        state["locate"] = self.TARGET
        presenter.present(self._result(), conv, "caption")
        worker.run()
        watcher.events.append(("scroll",))
        ui.drain()
        self.assertEqual(ink.shows, [])


class WatcherBufferingTests(unittest.TestCase):
    def test_watcher_drain_and_stop_do_not_persist_clicks(self):
        from bridge.guide_presenter import _MouseInputWatcher

        watcher = _MouseInputWatcher()
        watcher._events.append(("click", 1, 2))
        self.assertEqual(watcher.drain(), [("click", 1, 2)])
        self.assertEqual(watcher.drain(), [])
        watcher._events.append(("click", 3, 4))
        watcher.stop()
        self.assertEqual(watcher.drain(), [])
        self.assertIsNone(watcher._thread)


if __name__ == "__main__":
    unittest.main()
