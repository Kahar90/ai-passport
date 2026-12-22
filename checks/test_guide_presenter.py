"""Guide presenter wiring tests with injected dependencies and no OS calls."""

from __future__ import annotations

import io
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from PIL import Image

from bridge.ask import AskConversation
from bridge.ask_panel import NEXT_STEP_TEXT, AskPanel, PanelView
from bridge.guide_presenter import GuidePresenter

BOUNDS = (0, 0, 1000, 800)
TARGET = (100, 120, 260, 160)
HWND = 100


class FakeUi:
    def __init__(self):
        self.jobs = []
        self.timers = {}
        self._next = 1

    def post(self, work):
        self.jobs.append(work)

    def drain(self):
        count = 0
        while self.jobs and count < 100:
            work = self.jobs.pop(0)
            work()
            count += 1

    def after(self, delay, work):
        ident = self._next
        self._next += 1
        self.timers[ident] = (delay, work)
        return ident

    def cancel(self, ident):
        self.timers.pop(ident, None)

    def fire_timers(self):
        items = list(self.timers.items())
        self.timers.clear()
        for _ident, (_delay, work) in items:
            work()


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
    def __init__(self, log):
        self.log = log
        self.shows = []
        self.clears = 0
        self.closed = False

    def show(self, target, caption, work, style="ring", step=0):
        self.log.append(("show", target, caption, work, style, step))
        self.shows.append((target, caption, work, style, step))

    def clear(self):
        self.clears += 1
        self.log.append(("clear",))

    def close(self):
        self.closed = True
        self.log.append(("close-ink",))


class FakeVoice:
    def __init__(self, log):
        self.log = log
        self.spoken = []
        self.stops = 0
        self.closed = False
        self.speaking = False

    def speak(self, text):
        self.spoken.append(text)
        self.speaking = True
        self.log.append(("speak", text))

    def stop(self):
        self.stops += 1
        self.speaking = False
        self.log.append(("stop",))

    def close(self):
        self.closed = True
        self.speaking = False
        self.log.append(("close-voice",))

    def is_speaking(self):
        return self.speaking


class FakeWatcher:
    def __init__(self):
        self.events = []
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def drain(self):
        events, self.events = self.events, []
        return events


def guide(label="View", style="ring", more=True, number=2):
    return SimpleNamespace(label=label, style=style, more=more, number=number)


def _picture(mark=(), *more):
    image = Image.new("RGB", (BOUNDS[2] - BOUNDS[0], BOUNDS[3] - BOUNDS[1]), "white")
    for box in (mark, *more):
        if box:
            image.paste("black", box)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def result(
    text="Click the View tab.",
    step=None,
    more=True,
    frame=(HWND, BOUNDS, b"png"),
    mode="answer",
):
    return SimpleNamespace(
        mode=mode,
        text=text,
        sources=(),
        used_screen=bool(frame),
        guide=guide(more=more) if step is None else step,
        guide_frame=frame,
    )


def conversation(turns=(), window=HWND):
    base = AskConversation.companion(window)
    return replace(base, turns=tuple(turns))


def turn(answer="Click the View tab.", step=None, mode="answer"):
    return SimpleNamespace(
        question="Where is View?",
        answer=answer,
        mode=mode,
        typed=False,
        sources=(),
        used_screen=True,
        guide=guide() if step is None else step,
    )


def presenter_parts():
    ui = FakeUi()
    worker = FakeWorker()
    log = []
    ink = FakeInk(log)
    voice = FakeVoice(log)
    watcher = FakeWatcher()
    state = {
        "fg": HWND,
        "rects": {HWND: BOUNDS},
        "voice": False,
        "now": 0.0,
        "locate_rect": TARGET,
    }
    calls = {"locate": [], "focus": []}

    def locate(hwnd, label, bounds, image):
        calls["locate"].append((hwnd, label, bounds, image))
        return state["locate_rect"]

    def spawn(work):
        worker(work)

    def factory():
        presenter = GuidePresenter(
            object(),
            1.0,
            schedule=ui.post,
            after=ui.after,
            cancel=ui.cancel,
            voice_enabled=lambda: state["voice"],
            ink_factory=lambda _root, _scale: ink,
            voice_factory=lambda: voice,
            locate=locate,
            foreground=lambda: state["fg"],
            window_rect=lambda hwnd: state["rects"].get(hwnd),
            work_area=lambda _bounds: BOUNDS,
            focus_window=lambda hwnd: calls["focus"].append(hwnd) or True,
            watcher_factory=lambda: watcher,
            spawn=spawn,
            clock=lambda: state["now"],
            committed=lambda hwnd: state.get("committed", False),
            timeout_ms=12000,
            poll_ms=150,
        )
        return presenter

    return factory(), ui, worker, ink, voice, watcher, state, calls, log


class FakeAskPanel:
    def __init__(self, on_action):
        self.on_action = on_action
        self.shows = []
        self.view = None
        self.closed = False
        self.released = 0
        self.own = False
        self._handles = (777,)

    def show(self, view, activate=False):
        self.view = view
        self.shows.append((view, activate))

    def close(self):
        self.closed = True

    def handles(self):
        return self._handles

    def owns_foreground(self):
        return self.own

    def release_focus(self):
        self.released += 1


class FakePipeline:
    def __init__(self):
        self.conversation = None
        self.submitted = []
        self.events = []

    def submit_typed(self, question):
        self.events.append(("submit", question))
        self.submitted.append(question)
        return True

    def apply_answer(self):
        return False

    def end_conversation(self):
        self.conversation = None

    def start_conversation(self, snapshot):
        return False

    def start_image_conversation(self, image):
        return False


def controller_parts():
    parts = presenter_parts()
    presenter_factory, ui, worker, ink, voice, watcher, state, calls, log = parts
    panels = []

    def panel_factory(on_action):
        panel = FakeAskPanel(on_action)
        panels.append(panel)
        return panel

    controller = passport.AskPanelController(
        object(),
        1.0,
        panel_factory=panel_factory,
        post=ui.post,
        voice_enabled=lambda: state["voice"],
        guide_presenter_factory=lambda _controller: presenter_factory,
    )
    pipeline = FakePipeline()
    controller.attach_pipeline(pipeline)
    return (
        controller,
        pipeline,
        ui,
        worker,
        ink,
        voice,
        watcher,
        state,
        calls,
        log,
        panels,
    )


class GuidePresenterCueTests(unittest.TestCase):
    def test_locate_runs_on_worker_and_ink_only_on_ui_when_still_current(self):
        presenter, ui, worker, ink, _voice, watcher, _state, calls, _log = (
            presenter_parts()
        )
        self.addCleanup(presenter.close)
        conv = conversation((turn(),))
        self.assertTrue(presenter.present(result(), conv, "Click the View tab."))
        self.assertEqual(calls["locate"], [])
        self.assertEqual(len(worker.jobs), 1)
        worker.run()
        self.assertEqual(
            calls["locate"],
            [(HWND, "View", BOUNDS, b"png")],
        )
        self.assertEqual(ink.shows, [])
        ui.drain()
        self.assertEqual(
            ink.shows,
            [(TARGET, "Click the View tab.", BOUNDS, "ring", 2)],
        )
        self.assertEqual(watcher.started, 1)
        self.assertTrue(ui.timers)

    def test_stale_generation_bad_result_and_target_change_never_show(self):
        presenter, ui, worker, ink, _voice, _watcher, state, _calls, _log = (
            presenter_parts()
        )
        self.addCleanup(presenter.close)
        conv = conversation((turn(),))
        presenter.present(result(text="first"), conv, "first")
        presenter.present(result(text="second", frame=(HWND, BOUNDS, b"png2")), conv, "second")
        worker.run()
        ui.drain()
        self.assertEqual([show[1] for show in ink.shows], ["second"])

        ink.shows.clear()
        state["locate_rect"] = None
        presenter.present(result(), conv, "none")
        worker.run()
        ui.drain()
        self.assertEqual(ink.shows, [])

        state["locate_rect"] = TARGET
        state["fg"] = 999
        presenter.present(result(), conv, "wrong foreground")
        worker.run()
        ui.drain()
        self.assertEqual(ink.shows, [])

        state["fg"] = HWND
        state["rects"][HWND] = (0, 0, 900, 800)
        presenter.present(result(), conv, "moved")
        worker.run()
        ui.drain()
        self.assertEqual(ink.shows, [])

        state["rects"][HWND] = BOUNDS
        state["locate_rect"] = (900, 700, 1100, 900)
        presenter.present(result(), conv, "outside")
        worker.run()
        ui.drain()
        self.assertEqual(ink.shows, [])

    def test_clear_on_target_change_move_timeout_scroll_and_target_click(self):
        presenter, ui, worker, ink, _voice, watcher, state, _calls, _log = (
            presenter_parts()
        )
        self.addCleanup(presenter.close)
        conv = conversation((turn(),))

        def show():
            presenter.present(result(), conv, "caption")
            worker.run()
            ui.drain()
            self.assertTrue(ink.shows)

        show()
        state["fg"] = 555
        ui.fire_timers()
        clears = ink.clears
        self.assertGreaterEqual(clears, 1)

        state["fg"] = HWND
        show()
        clears = ink.clears
        state["rects"][HWND] = (1, 0, 1000, 800)
        ui.fire_timers()
        self.assertGreater(ink.clears, clears)

        state["rects"][HWND] = BOUNDS
        show()
        watcher.events.append(("click", TARGET[0] + 10, TARGET[1] + 10))
        ui.fire_timers()
        self.assertGreater(ink.clears, clears)

        clears = ink.clears
        show()
        state["now"] = 12.0
        ui.fire_timers()
        self.assertGreater(ink.clears, clears)
        self.assertGreaterEqual(watcher.stopped, 1)

    def test_listed_control_is_shown_at_once_unless_it_changed(self):
        listed = (400, 60, 480, 100)
        for now, lookups, shown in ((True, 0, listed), (False, 1, TARGET)):
            with self.subTest(unchanged=now):
                presenter, ui, worker, ink, _voice, _watcher, _state, calls, _log = presenter_parts()
                self.addCleanup(presenter.close)
                old, new = _picture(), _picture(() if now else listed)
                presenter._capture = lambda _hwnd: new
                presenter._locate = lambda *args: calls["locate"].append(args) or TARGET
                step = guide()
                step.rect = listed
                presenter.present(result(step=step, frame=(HWND, BOUNDS, old)), None, "caption")
                worker.run()
                ui.drain()
                self.assertEqual([args[3] for args in calls["locate"]], [new] * lookups, "never the old picture")
                self.assertEqual([show[0] for show in ink.shows], [shown])

    def typing_step(self, early=()):
        """A step that asks to type into TARGET, with presses counted."""

        presenter, ui, worker, ink, _voice, watcher, state, _calls, _log = presenter_parts()
        self.addCleanup(presenter.close)
        self.state = state
        self.worker = worker
        self.presenter = presenter
        shown = {"now": _picture()}
        presenter._capture = lambda _hwnd: shown["now"]
        presses = []
        presenter._on_press = lambda: presses.append(1)
        step = guide(label="G1")
        step.rect, step.typing = TARGET, "=SUM(G2:G9)"
        presenter.present(result(step=step, frame=(HWND, BOUNDS, _picture())), None, "Type the formula in G1.")
        worker.run()
        watcher.events.extend(early)
        ui.drain()
        return ui, ink, watcher, shown, presses

    def test_a_typing_step_ends_only_once_the_field_shows_something_new(self):
        ui, ink, watcher, shown, presses = self.typing_step()
        inside, away = ("click", TARGET[0] + 10, TARGET[1] + 10), ("click", 700, 600)
        watcher.events.append(inside)
        ui.fire_timers()
        watcher.events.append(away)
        ui.fire_timers()
        self.assertEqual(presses, [], "two clicks and nothing typed")
        shown["now"] = _picture(TARGET)
        watcher.events.append(away)
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_a_click_into_the_field_before_the_pointer_shows_still_counts(self):
        ui, ink, watcher, shown, presses = self.typing_step(early=[("click", TARGET[0] + 10, TARGET[1] + 10)])
        self.assertEqual([show[0] for show in ink.shows], [TARGET])
        shown["now"] = _picture(TARGET)
        watcher.events.append(("click", 700, 600))
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_two_typed_digits_count_and_a_focus_border_does_not(self):
        digits = _picture((110, 130, 116, 141), (119, 130, 125, 141))
        left, top, right, bottom = TARGET
        border = _picture((left, top, right, top + 2), (left, bottom - 2, right, bottom), (left, top, left + 2, bottom), (right - 2, top, right, bottom))
        for now, typed in ((digits, True), (border, False)):
            with self.subTest(typed=typed):
                ui, ink, watcher, shown, presses = self.typing_step()
                watcher.events.append(("click", TARGET[0] + 10, TARGET[1] + 10))
                ui.fire_timers()
                shown["now"] = now
                watcher.events.append(("click", 700, 600))
                ui.fire_timers()
                self.assertEqual(presses, [1] if typed else [])

    def test_enter_after_typing_without_a_click_ends_the_step(self):
        ui, ink, watcher, shown, presses = self.typing_step()
        self.state["committed"] = True
        ui.fire_timers()
        self.assertEqual(presses, [], "Enter with nothing typed")
        shown["now"] = _picture((110, 130, 116, 141), (119, 130, 125, 141))
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_click_in_type_and_click_away_between_two_looks(self):
        ui, ink, watcher, shown, presses = self.typing_step()
        shown["now"] = _picture(TARGET)
        watcher.events.extend([("click", TARGET[0] + 10, TARGET[1] + 10), ("click", 700, 600)])
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_typed_text_counts_when_the_time_is_up_without_enter_or_a_click_away(self):
        for typed in (True, False):
            with self.subTest(typed=typed):
                ui, ink, watcher, shown, presses = self.typing_step()
                if typed:
                    shown["now"] = _picture((110, 130, 116, 141), (119, 130, 125, 141))
                self.state["now"] = 10_000.0
                ui.fire_timers()
                self.assertEqual(presses, [1] if typed else [])

    def test_text_typed_before_a_scroll_still_counts_when_the_field_stays_put(self):
        ui, ink, watcher, shown, presses = self.typing_step()
        self.presenter._locate = lambda *_args: TARGET
        shown["now"] = _picture((110, 130, 116, 141), (119, 130, 125, 141))
        watcher.events.append(("scroll",))
        ui.fire_timers()
        ui.fire_timers()
        self.worker.run()
        ui.drain()
        self.state["committed"] = True
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_typing_before_the_pointer_shows_ends_with_a_click_away(self):
        ui, ink, watcher, shown, presses = self.typing_step()
        shown["now"] = _picture((110, 130, 116, 141), (119, 130, 125, 141))
        watcher.events.append(("click", 700, 600))
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_a_click_into_the_field_counts_when_the_time_is_up(self):
        ui, ink, watcher, shown, presses = self.typing_step()
        watcher.events.append(("click", TARGET[0] + 10, TARGET[1] + 10))
        ui.fire_timers()
        self.state["now"] = 10_000.0
        ui.fire_timers()
        self.assertEqual(presses, [1])

    def test_a_field_found_again_elsewhere_is_compared_with_a_fresh_picture(self):
        moved = (300, 200, 380, 240)
        ui, ink, watcher, shown, presses = self.typing_step()
        self.presenter._locate = lambda *_args: moved
        shown["now"] = _picture(moved)
        watcher.events.append(("scroll",))
        ui.fire_timers()
        ui.fire_timers()
        worker = self.worker
        worker.run()
        ui.drain()
        self.assertEqual(ink.shows[-1][0], moved)
        watcher.events.extend([("click", moved[0] + 10, moved[1] + 10), ("click", 700, 600)])
        ui.fire_timers()
        self.assertEqual(presses, [], "the field already looked like this where it moved to")

    def test_scrolling_or_clicking_elsewhere_finds_the_control_again(self):
        moved = (300, 200, 380, 240)
        for event in (("scroll",), ("click", TARGET[0] - 5, TARGET[1])):
            for found in (moved, None):
                with self.subTest(event=event, found=found):
                    presenter, ui, worker, ink, _voice, watcher, state, calls, _log = presenter_parts()
                    self.addCleanup(presenter.close)
                    presenter._capture = lambda _hwnd: b"now"
                    presenter.present(result(), conversation((turn(),)), "caption")
                    worker.run()
                    ui.drain()
                    clears = ink.clears
                    watcher.events.append(event)
                    ui.fire_timers()
                    self.assertGreater(ink.clears, clears)
                    state["locate_rect"] = found
                    ui.fire_timers()
                    worker.run()
                    ui.drain()
                    self.assertEqual(calls["locate"][-1][3], b"now")
                    self.assertEqual([show[0] for show in ink.shows], [TARGET] + [found] * bool(found))

    def test_late_worker_after_clear_and_close_are_dropped(self):
        presenter, ui, worker, ink, voice, watcher, _state, calls, _log = (
            presenter_parts()
        )
        conv = conversation((turn(),))
        presenter.present(result(), conv, "caption")
        presenter.clear_cue()
        worker.run()
        ui.drain()
        self.assertEqual(calls["locate"], [])
        self.assertEqual(ink.shows, [])
        self.assertEqual(watcher.started, 0)

        self.assertTrue(presenter.present(result(), conv, "caption"))
        worker.run()
        ui.drain()
        self.assertEqual(len(ink.shows), 1)
        self.assertEqual(watcher.started, 1)
        _state["voice"] = True
        presenter.speak("goodbye")
        presenter.close()
        self.assertGreaterEqual(watcher.stopped, 1)
        self.assertTrue(ink.closed)
        self.assertTrue(voice.closed)
        self.assertIsNone(presenter._active)
        self.assertFalse(presenter.present(result(), conv, "after close"))
        self.assertEqual(len(ui.timers), 0)

    def test_voice_speaks_only_when_enabled_and_stops(self):
        presenter, _ui, _worker, _ink, voice, _watcher, state, _calls, _log = (
            presenter_parts()
        )
        self.addCleanup(presenter.close)
        presenter.speak("hidden")
        self.assertEqual(voice.spoken, [])
        state["voice"] = True
        presenter.speak("hello")
        self.assertEqual(voice.spoken, ["hello"])
        self.assertTrue(presenter.is_speaking())
        presenter.stop_voice()
        self.assertEqual(voice.stops, 1)
        self.assertFalse(presenter.is_speaking())


class ControllerGuideTests(unittest.TestCase):
    def test_answer_speaks_when_enabled_and_guide_shows_after_worker(self):
        (
            controller,
            pipeline,
            ui,
            worker,
            ink,
            voice,
            _watcher,
            state,
            _calls,
            _log,
            panels,
        ) = controller_parts()
        self.addCleanup(controller.close)
        state["voice"] = True
        conv = conversation((turn(),))
        pipeline.conversation = conv
        controller.on_conversation(conv, result())
        ui.drain()
        self.assertEqual(voice.spoken, ["Click the View tab."])
        self.assertEqual(len(panels), 1)
        self.assertEqual(panels[0].view.latest_turn.answer, "Click the View tab.")
        self.assertEqual(ink.shows, [])
        worker.run()
        ui.drain()
        self.assertEqual(len(ink.shows), 1)
        self.assertEqual(ink.shows[0][1], "Click the View tab.")

    def test_default_off_and_replace_or_task_text_is_never_spoken(self):
        (
            controller,
            pipeline,
            ui,
            _worker,
            _ink,
            voice,
            _watcher,
            state,
            _calls,
            _log,
            _panels,
        ) = controller_parts()
        self.addCleanup(controller.close)
        conv = conversation((turn(),))
        pipeline.conversation = conv
        controller.on_conversation(conv, result(frame=None, step=None))
        ui.drain()
        self.assertEqual(voice.spoken, [])

        state["voice"] = True
        replaced = conversation((turn(answer="secret edit", mode="replace"),))
        pipeline.conversation = replaced
        controller.on_conversation(
            replaced,
            SimpleNamespace(
                mode="replace",
                text="secret edit",
                sources=(),
                used_screen=False,
                guide=None,
                guide_frame=None,
            ),
        )
        ui.drain()
        task = SimpleNamespace(
            mode="task",
            text="secret task",
            sources=(),
            used_screen=False,
            guide=None,
            guide_frame=None,
        )
        controller.on_conversation(conversation((turn(answer="secret task"),)), task)
        ui.drain()
        self.assertEqual(voice.spoken, [])

    def test_record_buttons_press_live_partial_and_other_stops_interrupt(self):
        (
            controller,
            pipeline,
            ui,
            _worker,
            _ink,
            voice,
            _watcher,
            state,
            _calls,
            _log,
            _panels,
        ) = controller_parts()
        self.addCleanup(controller.close)
        state["voice"] = True
        conv = conversation((turn(),))
        pipeline.conversation = conv

        def speak():
            controller.on_conversation(conv, result(frame=None))
            ui.drain()

        speak()
        self.assertEqual(len(voice.spoken), 1)
        stops = voice.stops
        controller.on_companion_event("press", {"window": HWND})
        self.assertEqual(voice.stops, stops + 1)
        ui.drain()

        speak()
        stops = voice.stops
        controller.on_companion_event(
            "transcript", {"text": "partial words", "live": True}
        )
        self.assertEqual(voice.stops, stops + 1)
        ui.drain()

        launcher = passport.TrayLauncher(object(), ask_controller=controller)
        handler = launcher._make_dictation_event_handler(launcher._generation)
        speak()
        stops = voice.stops
        handler("recording", 0)
        self.assertEqual(voice.stops, stops + 1)
        speak()
        stops = voice.stops
        handler("recording_edit", 0)
        self.assertEqual(voice.stops, stops + 1)

        speak()
        stops = voice.stops
        controller.on_ask_state("thinking", "new question")
        self.assertEqual(voice.stops, stops + 1)
        ui.drain()

        speak()
        stops = voice.stops
        controller.on_ask_state("failed", None)
        self.assertEqual(voice.stops, stops + 1)
        ui.drain()

        speak()
        stops = voice.stops
        controller._on_action("close", None)
        self.assertGreaterEqual(voice.stops, stops + 1)
        ui.drain()

        speak()
        controller.close()
        self.assertTrue(voice.closed)

    def test_toggle_off_and_set_speak_false_stop_voice(self):
        controller, _pipeline, ui, _worker, _ink, voice, _w, state, _c, _l, _p = (
            controller_parts()
        )
        self.addCleanup(controller.close)
        state["voice"] = True
        conv = conversation((turn(),))
        _pipeline.conversation = conv
        controller.on_conversation(conv, result(frame=None))
        ui.drain()
        self.assertEqual(len(voice.spoken), 1)
        stops = voice.stops
        controller.set_speak_ask(False)
        self.assertGreaterEqual(voice.stops, stops + 1)

        state["voice"] = False
        controller.set_speak_ask(True)
        self.assertFalse(controller.speak_ask())

    def test_typed_next_step_and_follow_up_restore_focus_before_submit(self):
        (
            controller,
            pipeline,
            ui,
            _worker,
            _ink,
            voice,
            _watcher,
            state,
            calls,
            log,
            panels,
        ) = controller_parts()
        self.addCleanup(controller.close)
        order = []
        pipeline.events = order
        calls["focus"] = []

        def focus(hwnd):
            calls["focus"].append(hwnd)
            order.append(("focus", hwnd))
            return True

        presenter = controller._ensure_guide()
        presenter._focus_window = focus
        state["voice"] = True
        conv = conversation((turn(),))
        pipeline.conversation = conv
        controller.on_conversation(conv, result(frame=None))
        ui.drain()
        panel = panels[0]
        panel._handles = (777,)
        state["fg"] = 777

        controller._on_action("typed_submit", NEXT_STEP_TEXT)
        self.assertEqual(pipeline.submitted, ["Next step"])
        self.assertEqual(calls["focus"], [HWND])
        self.assertEqual(order[0], ("focus", HWND))
        self.assertEqual(order[1], ("submit", "Next step"))
        self.assertEqual(panel.released, 1)
        self.assertGreaterEqual(voice.stops, 1)
        ui.drain()

        controller._on_action("typed_submit", "I don't see it")
        self.assertEqual(pipeline.submitted, ["Next step", "I don't see it"])
        self.assertEqual(calls["focus"], [HWND, HWND])
        self.assertEqual(panel.released, 2)
        ui.drain()

        state["fg"] = 888
        controller._on_action("typed_submit", NEXT_STEP_TEXT)
        self.assertEqual(calls["focus"], [HWND, HWND])
        self.assertEqual(panel.released, 2)
        ui.drain()

    def test_typed_submit_without_guide_does_not_restore_focus(self):
        (
            controller,
            pipeline,
            ui,
            _worker,
            _ink,
            _voice,
            _watcher,
            state,
            calls,
            _log,
            panels,
        ) = controller_parts()
        self.addCleanup(controller.close)
        plain = replace(
            AskConversation.companion(HWND),
            turns=(
                SimpleNamespace(
                    question="q",
                    answer="a",
                    mode="answer",
                    typed=False,
                    sources=(),
                    used_screen=False,
                    guide=None,
                ),
            ),
        )
        pipeline.conversation = plain
        controller.on_conversation(
            plain,
            SimpleNamespace(
                mode="answer",
                text="a",
                sources=(),
                used_screen=False,
                guide=None,
                guide_frame=None,
            ),
        )
        ui.drain()
        panels[0]._handles = (777,)
        state["fg"] = 777
        controller._on_action("typed_submit", "again")
        self.assertEqual(calls["focus"], [])
        self.assertEqual(pipeline.submitted, ["again"])


class NextStepPanelTests(unittest.TestCase):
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

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _actions_panel(self, more):
        actions = []
        panel = AskPanel(self.root, lambda name, payload: actions.append((name, payload)), scale=1.0)
        self.addCleanup(panel.close)
        conv = conversation((turn(),))
        if more is None:
            conv.turns[0].guide = None
        else:
            conv.turns[0].guide = guide(more=more)
        view = PanelView(mode="compact", conversation=conv)
        panel.show(view, activate=False)
        self.root.update()
        return panel, actions

    def _button_texts(self, panel):
        texts = []
        for child in panel._actions.winfo_children():
            if child.winfo_class() != "Canvas":
                continue
            for item in child.find_all():
                if child.type(item) == "text":
                    texts.append(child.itemcget(item, "text"))
        return texts

    def _next_button(self, panel):
        for child in panel._actions.winfo_children():
            if child.winfo_class() != "Canvas":
                continue
            for item in child.find_all():
                if child.type(item) == "text" and child.itemcget(item, "text") == NEXT_STEP_TEXT:
                    return child, item
        return None, None

    def test_next_step_shown_only_when_guide_more_and_dispatches_literal(self):
        panel, actions = self._actions_panel(True)
        texts = self._button_texts(panel)
        self.assertIn(NEXT_STEP_TEXT, texts)
        self.assertNotIn("Copy", texts)
        button, _item = self._next_button(panel)
        self.assertIsNotNone(button)
        button.event_generate("<Button-1>", x=5, y=5, when="now")
        self.root.update()
        self.assertEqual(actions, [("typed_submit", NEXT_STEP_TEXT)])

        panel2, _actions2 = self._actions_panel(False)
        self.assertNotIn(NEXT_STEP_TEXT, self._button_texts(panel2))
        panel3, _actions3 = self._actions_panel(None)
        self.assertNotIn(NEXT_STEP_TEXT, self._button_texts(panel3))


class SpeakTrayTests(unittest.TestCase):
    def _run(self, **kwargs):
        from checks.test_launcher import FakeBridge, run_fake_tray

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            from checks.test_launcher import wait_until

            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find("Speak Ask answers")
            observed["visible"] = item.visible()
            observed["checked_initial"] = item.checked()
            item.action(icon, item)
            observed["checked_on"] = item.checked()
            observed["saved_on"] = list(observed["saved"])
            observed["live_on"] = observed["controller"].speak
            item.action(icon, item)
            observed["checked_off"] = item.checked()
            observed["saved_off"] = list(observed["saved"])
            observed["live_off"] = observed["controller"].speak
            observed["stops"] = observed["controller"].stops

        observed["saved"] = []
        observed["controller"] = kwargs.pop("controller")
        kwargs.setdefault("save_ask_speak", observed["saved"].append)
        kwargs.setdefault("load_ask_speak", lambda: False)
        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(passport.cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            ask_controller=observed["controller"],
            **kwargs,
        )
        self.assertEqual(code, 0)
        return observed

    def test_tray_item_default_off_toggles_on_off_and_stops_voice(self):
        class FakeController:
            def __init__(self):
                self.speak = None
                self.stops = 0
                self.closed = False

            def set_speak_ask(self, enabled):
                self.speak = enabled

            def stop_voice(self):
                self.stops += 1

            def close(self):
                self.closed = True

        controller = FakeController()
        observed = self._run(controller=controller)
        self.assertTrue(observed["visible"])
        self.assertFalse(observed["checked_initial"])
        self.assertTrue(observed["checked_on"])
        self.assertTrue(observed["saved_on"][-1])
        self.assertTrue(observed["live_on"])
        self.assertFalse(observed["checked_off"])
        self.assertFalse(observed["saved_off"][-1])
        self.assertFalse(observed["live_off"])
        self.assertGreaterEqual(observed["stops"], 1)

    def test_tray_item_loads_saved_true_and_save_failure_stays_off(self):
        from checks.test_launcher import FakeBridge, run_fake_tray, wait_until

        class FakeController:
            def __init__(self):
                self.speak = None
                self.stops = 0

            def set_speak_ask(self, enabled):
                self.speak = enabled

            def stop_voice(self):
                self.stops += 1

            def close(self):
                pass

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find("Speak Ask answers")
            observed["checked"] = item.checked()
            observed["speak"] = observed["controller"].speak
            item.action(icon, item)
            observed["checked_after"] = item.checked()
            observed["notifications"] = [m for m, _t in icon.notifications]

        observed["controller"] = FakeController()

        def fail_save(enabled):
            raise OSError("read only")

        code, _p, _u = run_fake_tray(
            passport.parse_tray_args(passport.cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            ask_controller=observed["controller"],
            load_ask_speak=lambda: True,
            save_ask_speak=fail_save,
        )
        self.assertEqual(code, 0)
        self.assertTrue(observed["checked"])
        self.assertTrue(observed["speak"])
        self.assertFalse(observed["checked_after"])
        self.assertIs(observed["controller"].speak, False)
        self.assertGreaterEqual(observed["controller"].stops, 1)
        self.assertIn("off for this session", observed["notifications"][0])

        # Default off when enabling cannot be saved.
        fake2 = FakeBridge()
        launcher2 = passport.TrayLauncher(fake2, stop_timeout=3.0)
        self.addCleanup(launcher2.stop)
        observed2 = {}

        def play2(icon, ui):
            self.assertTrue(wait_until(lambda: launcher2.status == "Ready"))
            item = icon.menu.find("Advanced").action.find("Speak Ask answers")
            observed2["initial"] = item.checked()
            item.action(icon, item)
            observed2["after"] = item.checked()
            observed2["notifications"] = [m for m, _t in icon.notifications]

        observed2["controller"] = FakeController()
        code2, _p2, _u2 = run_fake_tray(
            passport.parse_tray_args(passport.cli, []),
            play2,
            bridge_cli=fake2,
            launcher=launcher2,
            ask_controller=observed2["controller"],
            load_ask_speak=lambda: False,
            save_ask_speak=fail_save,
        )
        self.assertEqual(code2, 0)
        self.assertFalse(observed2["initial"])
        self.assertFalse(observed2["after"])
        self.assertIn("Could not save", observed2["notifications"][0])


class SpeakConfigTests(unittest.TestCase):
    def test_speak_defaults_off_and_round_trips_and_is_preserved(self):
        target = ROOT / "guide_speak_probe.json"
        temp = target.with_name(target.name + ".tmp")
        try:
            with patch.object(passport.config, "config_path", return_value=target):
                self.assertFalse(passport.load_ask_speak())
                passport.save_ask_speak(True)
                self.assertTrue(passport.load_ask_speak())
                self.assertIs(json.loads(target.read_text(encoding="utf-8"))["ask_speak"], True)
                passport.save_ask_speak(False)
                self.assertFalse(passport.load_ask_speak())

                target.write_text(
                    json.dumps(
                        {
                            "name": "Office",
                            "mode": "direct",
                            "polish": False,
                            "edit": False,
                            "ask_speak": True,
                        }
                    ),
                    encoding="utf-8",
                )
                passport.save_polish(True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["ask_speak"], True)
                self.assertIs(data["polish"], True)

                target.write_text(json.dumps({"ask_speak": "yes"}), encoding="utf-8")
                self.assertFalse(passport.load_ask_speak())
                passport.save_ask_speak(True)
                target.write_text("not json", encoding="utf-8")
                self.assertTrue(passport.load_ask_speak(), "the last good save counts")
        finally:
            for path in (target, temp, passport.config.backup_path(target)):
                try:
                    path.unlink()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
