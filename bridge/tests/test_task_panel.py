import unittest

from PIL import Image

from bridge.silk import SilkVoice, WaveOrigin
from bridge.task_panel import (
    BLOCK_GAP,
    BUTTON_HEIGHT,
    COMPACT_HEIGHT,
    COMPACT_WIDTH,
    CONSENT_DETAIL,
    PANEL_WIDTH,
    QUOTE_LINE_H,
    QUOTE_MAX_LINES,
    QUOTE_PAD_Y,
    SHADOW_MARGIN,
    STATES,
    RESULT_HIDE_MS,
    STOPPED_HIDE_MS,
    TITLE_GAP,
    TITLE_LINE_H,
    TITLE_MAX_LINES,
    TaskPanel,
    TaskPanelView,
    _text,
    panel_picture,
    render_panel,
)

EXPECTED_BUTTONS = {
    "consent": {"allow", "deny"},
    "working": {"stop", "collapse"},
    "confirm": {"allow", "stop"},
    "waiting": {"continue", "stop", "collapse"},
    "done": {"close"},
    "partial": {"close"},
    "failed": {"close"},
    "stopped": {"close"},
}

SAMPLE_GOAL = "Open Notepad and write a shopping list: eggs, milk and bread"
SAMPLE_STEPS = (
    ("Opening Notepad", True),
    ("Looking at the window", True),
    ("Typing", False),
)


def _view(state, **kwargs):
    values = {
        "title": "Open Notepad",
        "goal": SAMPLE_GOAL,
        "steps": SAMPLE_STEPS,
    }
    values.update(kwargs)
    return TaskPanelView(state=state, **values)


class TaskPanelRenderTests(unittest.TestCase):
    def test_every_state_renders_with_expected_buttons(self):
        for state in STATES:
            with self.subTest(state=state):
                image, hits = render_panel(_view(state))
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(set(hits), EXPECTED_BUTTONS[state])
                self.assertEqual(
                    image.width, PANEL_WIDTH + 2 * SHADOW_MARGIN
                )
                self.assertGreater(image.height, 2 * SHADOW_MARGIN)

    def test_every_state_accepts_minimal_view(self):
        for state in STATES:
            with self.subTest(state=state):
                image, hits = render_panel(TaskPanelView(state=state))
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(set(hits), EXPECTED_BUTTONS[state])

    def test_transparent_margins(self):
        image, hits = render_panel(_view("working"))
        self.assertEqual(image.getpixel((0, 0))[3], 0)
        self.assertEqual(image.getpixel((image.width - 1, 0))[3], 0)
        self.assertEqual(image.getpixel((0, image.height - 1))[3], 0)
        self.assertEqual(image.getpixel((image.width - 1, image.height - 1))[3], 0)
        for x0, y0, x1, y1 in hits.values():
            self.assertEqual(image.getpixel(((x0 + x1) // 2, (y0 + y1) // 2))[3], 255)

    def test_hit_rects_inside_image_and_disjoint(self):
        for state in STATES:
            with self.subTest(state=state):
                image, hits = render_panel(_view(state))
                for name, (x0, y0, x1, y1) in hits.items():
                    self.assertLess(x0, x1, name)
                    self.assertLess(y0, y1, name)
                    self.assertGreaterEqual(x0, 0, name)
                    self.assertGreaterEqual(y0, 0, name)
                    self.assertLessEqual(x1, image.width, name)
                    self.assertLessEqual(y1, image.height, name)
                    if name != "collapse":
                        self.assertEqual(y1 - y0, BUTTON_HEIGHT, name)
                names = list(hits)
                for i in range(len(names)):
                    for j in range(i + 1, len(names)):
                        a = hits[names[i]]
                        b = hits[names[j]]
                        overlap = (
                            a[0] < b[2]
                            and b[0] < a[2]
                            and a[1] < b[3]
                            and b[1] < a[3]
                        )
                        self.assertFalse(
                            overlap, f"{names[i]} overlaps {names[j]}"
                        )

    def test_buttons_span_content_width(self):
        for state in STATES:
            with self.subTest(state=state):
                image, hits = render_panel(_view(state))
                hits.pop("collapse", None)
                left = min(rect[0] for rect in hits.values())
                right = max(rect[2] for rect in hits.values())
                self.assertEqual(right - left, PANEL_WIDTH - 2 * 19)

    def test_only_the_first_paragraph_of_the_goal_is_shown(self):
        short, noted = (
            render_panel(TaskPanelView("working", goal=goal, title="Drawing"))[0].tobytes()
            for goal in ("Draw this.", "Draw this.\n\nThe text I have selected is in a file.")
        )
        self.assertEqual(short, noted)

    def test_long_title_and_goal_stay_inside_panel(self):
        bare, _ = render_panel(TaskPanelView(state="working"))
        title_only, _ = render_panel(
            TaskPanelView(state="working", title="word " * 400)
        )
        goal_only, _ = render_panel(
            TaskPanelView(state="working", goal="goal " * 400)
        )
        self.assertEqual(title_only.width, PANEL_WIDTH + 2 * SHADOW_MARGIN)
        self.assertEqual(goal_only.width, PANEL_WIDTH + 2 * SHADOW_MARGIN)
        title_growth = title_only.height - bare.height
        self.assertLessEqual(
            title_growth, TITLE_GAP + TITLE_MAX_LINES * TITLE_LINE_H
        )
        self.assertGreater(title_growth, TITLE_LINE_H)
        goal_growth = goal_only.height - bare.height
        self.assertLessEqual(
            goal_growth,
            BLOCK_GAP
            + 2 * QUOTE_PAD_Y
            + QUOTE_MAX_LINES * QUOTE_LINE_H,
        )
        self.assertGreater(goal_growth, QUOTE_LINE_H)

    def test_long_unbroken_text_does_not_expand_panel(self):
        image, hits = render_panel(
            TaskPanelView(
                state="confirm",
                title="A" * 300,
                goal="B" * 300,
                detail="C" * 300,
                steps=(("D" * 300, False),),
            )
        )
        self.assertEqual(image.width, PANEL_WIDTH + 2 * SHADOW_MARGIN)
        for x0, y0, x1, y1 in hits.values():
            self.assertLessEqual(x1, image.width)
            self.assertLessEqual(y1, image.height)

    def test_steps_track_shows_last_four(self):
        few, _ = render_panel(
            TaskPanelView(state="working", steps=(("One", True), ("Two", False)))
        )
        many_steps = tuple((f"Step {i}", i % 2 == 0) for i in range(12))
        many, _ = render_panel(TaskPanelView(state="working", steps=many_steps))
        self.assertEqual(few.width, many.width)
        self.assertGreater(many.height, few.height)

    def test_compact_form_for_background_working(self):
        compact, hits = render_panel(
            TaskPanelView(
                state="working",
                title="Writing the shopping list",
                background=True,
            )
        )
        full, _ = render_panel(
            TaskPanelView(state="working", title="Writing the shopping list")
        )
        self.assertEqual(set(hits), {"stop", "expand"})
        self.assertEqual(compact.width, COMPACT_WIDTH + 2 * SHADOW_MARGIN)
        self.assertEqual(compact.height, COMPACT_HEIGHT + 2 * SHADOW_MARGIN)
        self.assertLess(compact.height, full.height)
        x0, y0, x1, y1 = hits["stop"]
        self.assertEqual(x1 - x0, 30)
        self.assertEqual(y1 - y0, 30)
        self.assertLessEqual(x1, compact.width)
        self.assertLessEqual(y1, compact.height)

    def test_silkin_compact_shows_without_title(self):
        compact, hits = render_panel(
            TaskPanelView(state="working", background=True)
        )
        self.assertEqual(compact.size, (
            COMPACT_WIDTH + 2 * SHADOW_MARGIN,
            COMPACT_HEIGHT + 2 * SHADOW_MARGIN,
        ))
        self.assertEqual(set(hits), {"stop", "expand"})

    def test_background_non_working_is_full_panel(self):
        plain, plain_hits = render_panel(
            TaskPanelView(state="done", title="All done")
        )
        background, background_hits = render_panel(
            TaskPanelView(state="done", title="All done", background=True)
        )
        self.assertEqual(plain.size, background.size)
        self.assertEqual(plain_hits, background_hits)

    def test_a_request_for_help_always_says_how_to_carry_on(self):
        def lines(detail):
            view = _view("waiting", title="Sign in to the shop.", detail=detail)
            return [e.key[1] for e in _picture(view).elements if e.key[0] == "detail"]

        self.assertIn("Continue", " ".join(lines("")))
        both = " ".join(lines("The page wants a code from your phone."))
        self.assertIn("a code from your phone", both)
        self.assertIn("Continue", both)

    def test_the_first_question_says_what_a_task_can_do(self):
        for words in ("click and type", "change your files", "run commands", "stop a task anytime"):
            self.assertIn(words, CONSENT_DETAIL)

    def test_consent_uses_default_detail(self):
        default, _ = render_panel(
            TaskPanelView(state="consent", title="Use your computer?")
        )
        explicit, _ = render_panel(
            TaskPanelView(
                state="consent",
                title="Use your computer?",
                detail=CONSENT_DETAIL,
            )
        )
        self.assertEqual(default.tobytes(), explicit.tobytes())

    def test_identical_input_gives_identical_output(self):
        view = _view("confirm", title="Click \u201cSend\u201d?")
        first, first_hits = render_panel(view, 1.0, 0.5)
        second, second_hits = render_panel(view, 1.0, 0.5)
        self.assertEqual(first.tobytes(), second.tobytes())
        self.assertEqual(first_hits, second_hits)
        working = _view("working")
        third, third_hits = render_panel(working, 1.0, 0.75)
        fourth, fourth_hits = render_panel(working, 1.0, 0.75)
        self.assertEqual(third.tobytes(), fourth.tobytes())
        self.assertEqual(third_hits, fourth_hits)

    def test_scale_doubles_layout(self):
        small, small_hits = render_panel(_view("confirm"), 1.0)
        large, large_hits = render_panel(_view("confirm"), 2.0)
        self.assertEqual(large.width, small.width * 2)
        self.assertEqual(set(large_hits), set(small_hits))
        for name, rect in small_hits.items():
            doubled = tuple(value * 2 for value in rect)
            for expected, actual in zip(doubled, large_hits[name]):
                self.assertLessEqual(abs(expected - actual), 2)
        self.assertEqual(
            large_hits["allow"][3] - large_hits["allow"][1],
            BUTTON_HEIGHT * 2,
        )

    def test_invalid_values_fall_back(self):
        image, hits = render_panel(_view("working"), scale=float("nan"), t=float("inf"))
        self.assertEqual(image.width, PANEL_WIDTH + 2 * SHADOW_MARGIN)
        self.assertEqual(set(hits), {"stop", "collapse"})

    def test_invalid_state_rejected(self):
        with self.assertRaises(ValueError):
            TaskPanelView(state="unknown")

    def test_step_normalization(self):
        view = TaskPanelView(state="working", steps=[("A", 1), ["B", 0]])
        self.assertEqual(view.steps, (("A", True), ("B", False)))


class FinalTextTests(unittest.TestCase):
    def test_final_text_gets_more_lines_than_a_step(self):
        long_title = " ".join(["Notepad is open with the packing list and it is unsaved."] * 4)
        working, _ = render_panel(TaskPanelView("working", goal="g", title=long_title))
        done, _ = render_panel(TaskPanelView("done", goal="g", title=long_title))
        working_short, _ = render_panel(TaskPanelView("working", goal="g", title="Typing"))
        done_short, _ = render_panel(TaskPanelView("done", goal="g", title="Typing"))
        self.assertGreater(done.height - done_short.height, working.height - working_short.height)


RESULT = "\n".join(["The first source says one thing and the second source says another."] * 6)


class ResultCardTests(unittest.TestCase):
    """A task that found something out shows it on the card."""

    def test_every_paragraph_of_the_result_is_on_the_card(self):
        short, _ = render_panel(TaskPanelView("done", title="Done", detail="One line."))
        long, hits = render_panel(TaskPanelView("done", title="Done", detail=RESULT))
        self.assertGreater(long.height, short.height + 6 * 19)
        self.assertEqual(set(hits), {"copy", "close"})

    def test_a_huge_result_never_leaves_the_screen(self):
        for area in ((0, 0, 1280, 680), (-1920, -200, 0, 840)):
            for background in (False, True):
                view = TaskPanelView(
                    "done", title="Done " * 60, goal="g " * 90, detail=RESULT * 20, background=background
                )
                picture = panel_picture(view, 1.0, area, lambda w, h: Image.new("RGBA", (w, h)))
                left, top, right, bottom = picture.plates[0].rect
                self.assertGreaterEqual(top, area[1])
                self.assertLessEqual(bottom, area[3])


AREA = (0, 0, 1920, 1040)


def _picture(view, hover=None, pressed=None, collapsed=None):
    return panel_picture(
        view, 1.0, AREA, lambda width, height: Image.new("RGBA", (width, height)), hover, pressed,
        collapsed=view.background if collapsed is None else collapsed,
    )


def _keys(view):
    return {element.key for element in _picture(view).elements}


class PanelMotionTests(unittest.TestCase):
    """Equal keys glide, so the keys are the motion."""

    def test_background_pill_and_its_result_share_the_corner(self):
        pill = _picture(_view("working", background=True)).plates[0].rect
        card = _picture(_view("done", background=True)).plates[0].rect
        self.assertEqual(pill[2:], card[2:])
        self.assertLess(card[1], pill[1])

    def test_goal_and_finished_steps_stay_through_the_flow(self):
        working, confirm = _keys(_view("working")), _keys(_view("confirm"))
        kept = working & confirm
        self.assertIn(("step", 0, "Opening Notepad"), kept)
        self.assertIn("separator", kept)
        self.assertTrue(any(key[0] == "quote" for key in kept))

    def test_a_fifth_step_scrolls_the_others(self):
        steps = tuple((f"Step {index}", True) for index in range(5))
        four, five = _keys(_view("working", steps=steps[:4])), _keys(_view("working", steps=steps))
        for index in (1, 2, 3):
            self.assertIn(("step", index, f"Step {index}"), four & five)
        self.assertNotIn(("step", 0, "Step 0"), five)

    def test_hover_and_press_only_light_the_button(self):
        view = _view("working")
        rest, hover, pressed = (
            {element.key: element for element in _picture(view, *state).elements}
            for state in ((None, None), ("stop", None), ("stop", "stop"))
        )
        self.assertEqual(rest.keys(), hover.keys())
        tint = next(key for key in rest if key[:2] == ("tint", "stop"))
        self.assertEqual(rest[tint].alpha, 0.0)
        self.assertLess(hover[tint].alpha, pressed[tint].alpha)
        self.assertEqual(
            {key for key in rest if rest[key].alpha != hover[key].alpha}, {tint}
        )

    def test_marks_finish_drawing(self):
        for state in ("consent", "confirm", "done", "failed", "stopped"):
            mark = next(e for e in _picture(_view(state)).elements if e.key[0] == "mark")
            early, late, later = (mark.picture(age) for age in (0.05, mark.life, mark.life + 5))
            self.assertNotEqual(early.tobytes(), late.tobytes(), state)
            self.assertEqual(late.tobytes(), later.tobytes(), state)

    def test_chinese_text_is_drawn(self):
        boxes, real = (_text(text, 17, True, 23).tobytes() for text in ("\ue000\ue000", "\u8bb0\u4e8b"))
        self.assertNotEqual(boxes, real)
        self.assertNotEqual(_text("\u8bb0", 17, True, 23).tobytes(), _text("\u4e8b", 17, True, 23).tobytes())


class FakeWindow:
    def __init__(self, root, scale, on_pointer, clock):
        self.point, self.log, self.visible = on_pointer, [], False
        self.cursor = ""

    def prepare(self):
        pass

    def present(self, plates, elements, starts=None):
        self.visible = True
        self.log.append(("present", starts, {element.key for element in elements}))

    def dismiss(self):
        self.visible = False
        self.log.append(("dismiss",))

    def set_cursor(self, name):
        self.cursor = name

    def close(self):
        self.log.append(("close",))


class FakeRoot:
    def __init__(self):
        self.jobs = {}

    def after(self, delay, work):
        self.jobs[len(self.jobs) + 1] = (delay, work)
        return len(self.jobs)

    def after_cancel(self, job):
        self.jobs[job] = None

    def clipboard_clear(self):
        self.clipboard = ""

    def clipboard_append(self, text):
        self.clipboard += text

    def pending(self):
        return [job for job in self.jobs.values() if job]

    def fire(self):
        (number, job), = [(n, job) for n, job in self.jobs.items() if job]
        self.jobs[number] = None
        job[1]()


class PanelWindowTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.root = FakeRoot()
        self.panel = TaskPanel(self.root, 1.0, FakeWindow, lambda: self.now)
        self.window = self.panel._window
        self.fired = []
        for name in ("allow", "deny", "stop", "close", "continue", "open"):
            setattr(self.panel, f"on_{name}", lambda name=name: self.fired.append(name))

    def show(self, state, **extra):
        view = _view(state, **extra)
        self.panel.show(view, AREA)
        return _picture(view).hits

    def click(self, rect, *kinds):
        for kind in kinds or ("move", "press", "release"):
            self.window.point(kind, (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)

    def test_every_button_fires_on_release(self):
        for state, names in EXPECTED_BUTTONS.items():
            for name in names - {"collapse"}:
                hits = self.show(state)
                self.now += 1.0
                self.click(hits[name], "move", "press")
                self.assertEqual(self.fired, [])
                self.click(hits[name], "release")
                self.assertEqual(self.fired, [name], state)
                self.fired.clear()

    def shown(self):
        return self.panel._picture.hits

    def test_the_card_shrinks_to_a_pill_and_back(self):
        hits = self.show("waiting")
        self.now += 1.0
        self.click(hits["collapse"])
        self.assertEqual(set(self.shown()), {"continue", "expand"})
        self.now += 1.0
        self.click(self.shown()["continue"])
        self.assertEqual(self.fired, ["continue"])
        self.click(self.shown()["expand"])
        self.assertIn("collapse", self.shown())
        self.assertEqual(self.fired, ["continue"])

    def test_a_new_question_or_result_opens_the_pill(self):
        hits = self.show("working")
        self.now += 1.0
        self.click(hits["collapse"])
        self.panel.update(_view("working", title="Typing"))
        self.assertIn("expand", self.shown())
        self.panel.update(_view("waiting", title="Accept the notice?"))
        self.assertIn("collapse", self.shown())

    def test_a_background_task_starts_as_a_pill(self):
        self.panel.show(_view("working", background=True), AREA)
        self.assertEqual(set(self.shown()), {"stop", "expand"})

    def test_a_result_fades_when_follow_ups_end_but_not_under_the_pointer(self):
        hits = self.show("done", detail="Sunny, 31 degrees.")
        self.assertEqual([delay for delay, _ in self.root.pending()], [RESULT_HIDE_MS])
        self.click(hits["close"], "move")
        self.root.fire()
        self.assertTrue(self.window.visible)
        self.window.point("leave", 0, 0)
        self.root.fire()
        self.assertFalse(self.window.visible)

    def test_a_stopped_card_leaves_soon(self):
        self.show("stopped")
        self.assertEqual([delay for delay, _ in self.root.pending()], [STOPPED_HIDE_MS])
        self.root.fire()
        self.assertEqual(self.window.log[-1], ("dismiss",))

    def test_release_elsewhere_fires_nothing(self):
        hits = self.show("confirm")
        self.now += 1.0
        self.click(hits["allow"], "press")
        self.click(hits["stop"], "release")
        self.click(hits["stop"], "release")
        self.assertEqual(self.fired, [])

    def test_allow_ignores_a_click_aimed_at_the_card_before(self):
        self.show("working")
        self.now += 5.0
        self.panel.update(_view("confirm", title="Click Send?"))
        hits = _picture(_view("confirm", title="Click Send?")).hits
        self.now += 0.1
        self.click(hits["allow"])
        self.assertEqual(self.fired, [])
        self.click(hits["stop"])
        self.assertEqual(self.fired, ["stop"])
        self.now += 0.3
        self.click(hits["allow"])
        self.assertEqual(self.fired, ["stop", "allow"])

    def test_continue_ignores_a_click_aimed_at_stop_before(self):
        self.show("working")
        self.now += 5.0
        self.panel.update(_view("waiting", title="Accept the notice, then continue."))
        hits = _picture(_view("waiting", title="Accept the notice, then continue.")).hits
        self.now += 0.1
        self.click(hits["continue"])
        self.assertEqual(self.fired, [])
        self.now += 0.3
        self.click(hits["continue"])
        self.assertEqual(self.fired, ["continue"])

    def test_a_second_question_guards_allow_again(self):
        hits = self.show("confirm", title="Click Send?")
        self.now += 5.0
        self.panel.update(_view("confirm", title="Click Delete?"))
        self.click(hits["allow"])
        self.assertEqual(self.fired, [])

    def test_a_new_request_cancels_a_press_on_allow(self):
        title = {"title": "Let Passport use your computer?"}
        hits = self.show("consent", goal="open notepad", **title)
        self.now += 5.0
        self.click(hits["allow"], "press")
        self.panel.update(_view("consent", goal="delete downloads", **title))
        self.click(hits["allow"], "release", "press", "release")
        self.assertEqual(self.fired, [])

    def test_double_click_on_allow_does_not_stop_the_task(self):
        allow = self.show("consent")["allow"]
        self.now += 1.0
        self.panel.on_allow = lambda: self.panel.update(_view("working"))
        self.click(allow)
        self.now += 0.16
        stop = _picture(_view("working")).hits["stop"]
        self.click(stop)
        self.assertEqual(self.fired, [])
        self.now += 0.4
        self.click(stop)
        self.assertEqual(self.fired, ["stop"])

    def test_pointer_lights_the_button_and_the_cursor(self):
        hits = self.show("working")
        before = len(self.window.log)
        self.click(hits["stop"], "move", "move")
        self.assertEqual((self.window.cursor, len(self.window.log)), ("hand2", before + 1))
        self.window.point("leave", 0, 0)
        self.assertEqual((self.window.cursor, len(self.window.log)), ("", before + 2))

    def test_card_grows_out_of_the_wave_then_releases_it(self):
        rect = (870, 800, 1050, 882)
        for state, background, taken in (
            ("working", False, True), ("working", True, False), ("consent", False, False),
        ):
            order = []
            origin = WaveOrigin(rect, SilkVoice(lambda: self.now), lambda: order.append(len(self.window.log)))
            self.window.log.clear()
            self.panel.show(_view(state, background=background), AREA, origin)
            starts = self.window.log[-1][1]
            self.assertEqual(starts, {"wave": rect, "card": rect} if taken else None, state)
            self.assertEqual(order, [1] if taken else [])

    def test_a_wave_on_another_screen_is_left_alone(self):
        gone = []
        origin = WaveOrigin((-900, 800, -720, 882), SilkVoice(lambda: self.now), lambda: gone.append(1))
        self.panel.show(_view("working"), AREA, origin)
        self.assertEqual((self.window.log[-1][1], gone), (None, []))

    def test_done_card_leaves_by_itself_but_waits_for_the_pointer(self):
        hits = self.show("done")
        self.click(hits["close"], "move")
        self.root.fire()
        self.assertTrue(self.window.visible)
        self.window.point("leave", 0, 0)
        self.assertEqual([delay for delay, _ in self.root.pending()], [2500])
        self.root.fire()
        self.assertFalse(self.window.visible)
        self.assertEqual(self.fired, ["close"])

    def test_a_result_waits_for_the_reader_and_can_be_copied(self):
        result = {"title": "I compared both.", "detail": "A wins.\nB is cheaper."}
        self.show("working")
        self.now += 5
        self.panel.update(_view("done", **result))
        hits = _picture(_view("done", **result)).hits
        self.root.clipboard = "mine"
        for name in ("copy", "close"):
            self.click(hits[name])
        self.assertEqual((self.root.clipboard, self.fired), ("mine", []))
        self.now += 1
        self.assertEqual([delay for delay, _ in self.root.pending()], [RESULT_HIDE_MS])
        self.click(hits["copy"])
        self.assertEqual(self.root.clipboard, "I compared both.\n\nA wins.\nB is cheaper.")
        self.assertEqual([delay for delay, _ in self.root.pending()], [RESULT_HIDE_MS])
        self.assertTrue(self.window.visible)
        self.click(hits["close"])
        self.assertEqual(self.fired, ["close"])

    def test_something_to_open_comes_first_and_the_card_waits(self):
        view = _view("done", title="The list is in Notepad.", open_label="Show Notepad")
        hits = _picture(view).hits
        self.assertEqual(list(hits), ["open", "close"])
        self.panel.show(view, AREA)
        self.window.point("leave", 0, 0)
        self.assertEqual([delay for delay, _ in self.root.pending()], [RESULT_HIDE_MS])
        self.now += 1.0
        self.click(hits["open"])
        self.assertEqual(self.fired, ["open"])

    def test_a_result_with_a_file_offers_open_copy_and_close(self):
        view = _view("done", title="Report saved.", detail="Two models compared.", open_label="Open report.docx")
        self.assertEqual(list(_picture(view).hits), ["open", "copy", "close"])

    def test_hidden_panel_ignores_updates_and_clicks(self):
        hits = self.show("done")
        self.panel.hide()
        self.window.log.clear()
        self.panel.update(_view("working"))
        self.click(hits["close"])
        self.assertEqual((self.window.log, self.fired, self.root.pending()), ([], [], []))


if __name__ == "__main__":
    unittest.main()
