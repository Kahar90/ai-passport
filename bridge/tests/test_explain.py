"""Drawings on the screen: the rules sent to Hermes, its program, and the stage that plays it."""

import io
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import explain, explain_stage
from bridge.explain import make_canvas, read_reply
from bridge.explain_stage import DrawingStage, save_picture
from bridge.line_voice import LineVoice
from bridge.webview import HOST, page_file

SCREEN = (0, 0, 1920, 1032)
PROGRAM = 'step(1)\nsay("It starts.")\ncircle(1, 2, 3)\n'


class CanvasTests(unittest.TestCase):
    def test_drawing_goes_beside_the_panel(self):
        canvas = make_canvas(SCREEN, 1.25, (1358, 0, 1920, 1032))
        self.assertEqual((canvas.width, canvas.height), (1280, 688))
        x0, y0, x1, y1 = canvas.free
        self.assertEqual((x0, y0), (24, 24))
        self.assertLessEqual(x1 * canvas.unit, 1358)
        self.assertLessEqual(y1, int(688 * explain.CAPTION_FROM))

    def test_other_shapes_and_places(self):
        for rect, panel in (
            ((0, 0, 1366, 728), (900, 0, 1366, 728)),
            ((-1080, 0, 0, 1920), (-600, 1200, 0, 1920)),
            ((1920, -200, 5760, 1960), (1930, 0, 2600, 1900)),
        ):
            canvas = make_canvas(rect, 1.0, panel)
            x0, y0, x1, y1 = canvas.free
            self.assertGreaterEqual(x1 - x0, 320, rect)
            self.assertGreaterEqual(y1 - y0, 260, rect)
            left, top = rect[0] + x0 * canvas.unit, rect[1] + y0 * canvas.unit
            right, bottom = rect[0] + x1 * canvas.unit, rect[1] + y1 * canvas.unit
            apart = right <= panel[0] or left >= panel[2] or bottom <= panel[1] or top >= panel[3]
            self.assertTrue(apart, (rect, canvas.free))

    def test_a_panel_over_the_whole_screen_or_on_another_one_changes_nothing(self):
        whole = make_canvas(SCREEN).free
        self.assertEqual(make_canvas(SCREEN, 1.0, SCREEN).free, whole)
        self.assertEqual(make_canvas(SCREEN, 1.0, (3000, 0, 3500, 900)).free, whole)


class GuideTests(unittest.TestCase):
    def test_every_blank_is_filled_and_hermes_gets_all_of_it(self):
        canvas = make_canvas(SCREEN)
        for picture in (None, ((0, 0, 1920, 1032), (1280, 688))):
            text = explain.guide(canvas, picture)
            self.assertIsNone(re.search(r"\{\{|\}\}", text))
            self.assertIn("1280", text)
            # Hermes cuts a tool's answer at 50,000 characters.
            self.assertLess(len(text), 50000)

    def test_a_point_in_the_picture_maps_onto_the_canvas(self):
        text = explain.guide(make_canvas(SCREEN), ((300, 150, 1260, 690), (640, 360)))
        self.assertIn("x = 200 + px * 1.0000", text)
        self.assertIn("y = 100 + py * 1.0000", text)

    def test_it_never_offers_what_needs_the_network(self):
        text = explain.guide(make_canvas(SCREEN))
        self.assertNotRegex(text, r"\bphoto\(|\.piece\(|https?://")


class WantsDrawingTests(unittest.TestCase):
    def test_asks_for_a_picture(self):
        for text in (
            "Draw me how a jet engine works",
            "Can you sketch the water cycle?",
            "Show me a heart in 3D",
            "Visualise how DNS works",
            "gambarkan cara mesin bekerja",
            "Draw a chart of these numbers and mark the highest",
            "Now draw a diagram that compares it with a quartz watch",
            "Draw a word cloud of the main ideas",
            "Explain with a drawing how the kidney cleans blood, step by step",
            "Make me a flowchart of the hiring process",
            "Show me an animation of a piston",
            "use a whiteboard to explain",
        ):
            self.assertTrue(explain.wants_drawing(text), text)

    def test_asks_for_something_else(self):
        for text in (
            "Show me how to draw a circle in Paint",
            "Where do I draw a line in Word?",
            "How do I animate a slide?",
            "How does a jet engine work?",
            "withdraw the offer",
            "Draw a chart of the sales in Excel",
            "Draw a rocket on my second slide",
            "Sketch a plan and save it to a file",
            "Draw up a contract for a freelancer",
            "What conclusion can we draw? Draw a conclusion from this",
            "What does this flow diagram mean?",
            "What is wrong in this drawing?",
            "Put it in the picture frame",
            "Write a story with a picture-perfect ending",
            "Create a mind map of my notes in Word",
            "",
            None,
        ):
            self.assertFalse(explain.wants_drawing(text), text)


    def test_a_drawing_that_forgot_its_first_step(self):
        program = "// a rocket\nconst c = {x: 24, y: 24, w: 940, h: 560}\ncard(c.x, c.y, c.w, c.h, {title: 'Saturn V'})\nconst f = figure(c.x + 20, c.y + 60, c.w - 40, c.h - 130)"
        reply = explain.read_reply("```js\n" + program + "\n```", done=True)
        self.assertEqual(("", program), (reply.words, reply.program.strip()))
        # While it streams, nothing of it is shown as an answer.
        for end in range(8, len(program), 7):
            part = explain.read_reply("```js\n" + program[:end])
            self.assertEqual("", part.words, program[:end])
        # Code the user asked for stays an answer.
        for code in (
            "const total = items.reduce((a, b) => a + b, 0);\nconsole.log(total);",
            "const chart = new Chart(canvas, {type: 'bar'});\nchart.render();",
            "function card(name, price) {\n  return name + price;\n}",
        ):
            text = "Here you go:\n```js\n" + code + "\n```"
            self.assertEqual(text, explain.read_reply(text, done=True).words)
            self.assertFalse(explain.read_reply(text, done=True).program)

    def test_a_closed_drawing_is_asked_for_again(self):
        for text in (
            "Go back to the tree and shorten every label to three words or less.",
            "Bring that drawing back", "Make the bars red", "show me the chart again",
        ):
            self.assertTrue(explain.wants_back(text), text)
        for text in (
            "What is a tide?", "Open Excel", "Make a chart in Excel", "Add this to my notes",
            "Go back to Paris in March?", "How tall do trees get?", None,
        ):
            self.assertFalse(explain.wants_back(text), text)

    def test_changes_to_the_drawing_that_is_up(self):
        for text in (
            "Zoom in on the escapement and show me, step by step, why it ticks.",
            "Now make the piston red",
            "Now sort them from cheapest to most expensive",
            "Double the orders. What changes?",
            "ok, hide the casing",
            "Can you label the parts?",
            "What happens in there? Take a closer look",
            "quiz me on this",
            "Next",
            "Take the third stage apart and show where the lunar module sat",
            "What happens when the valve sticks?",
        ):
            self.assertTrue(explain.wants_change(text), text)
        for text in (
            "Why does it need oil?",
            "How much does a watch like this cost?",
            "What did you make?",
            "Add this to my notes",
            "Make a slide of this in PowerPoint",
            "thanks",
            None,
        ):
            self.assertFalse(explain.wants_change(text), text)


class ReadReplyTests(unittest.TestCase):
    def test_a_fenced_program(self):
        reply = read_reply(f"Here it is.\n```js\n{PROGRAM}```\nAnything else?", done=True)
        self.assertEqual(reply.program, PROGRAM)
        self.assertEqual(reply.words, "Here it is.\n\nAnything else?")

    def test_a_program_without_its_fence(self):
        self.assertEqual(read_reply(PROGRAM).program, PROGRAM)
        self.assertEqual(read_reply("// plan\n" + PROGRAM).program, "// plan\n" + PROGRAM)

    def test_a_comment_written_the_python_way(self):
        text = "```js\n# the plan\nstep(1)\n  # more\ndot(1, 2, 3, {color: '#fff'})\n```"
        self.assertEqual(
            read_reply(text, done=True).program,
            "// the plan\nstep(1)\n  // more\ndot(1, 2, 3, {color: '#fff'})\n",
        )
        for end in range(1, len(text)):
            self.assertNotIn("plan", read_reply(text[:end]).words)

    def test_ordinary_code_stays_words(self):
        for text in (
            "```js\nconsole.log(1)\n```",
            "```python\nstep(1)\n```",
            "Use `step(1)` here.",
            "```\nnpm install\n```\n\n```js\nstep(1)\n```",
        ):
            reply = read_reply(text, done=True)
            self.assertEqual((reply.program, reply.words), ("", text))

    def test_no_code_shows_while_it_comes_in(self):
        whole = f"Look.\n```js\n// the engine\n{PROGRAM}```\n"
        for end in range(1, len(whole)):
            reply = read_reply(whole[:end])
            self.assertNotIn("step", reply.words, end)
            self.assertNotIn("engine", reply.words, end)

    def test_code_in_an_answer_shows_as_it_comes_in(self):
        text = "Use this:\n```js\nconst a = 1"
        self.assertEqual(read_reply(text).words, text)

    def test_follow_up_keeps_the_drawing(self):
        self.assertTrue(explain.goes_on("// more\nkeep()\nstep(1)", ""))
        self.assertFalse(explain.goes_on("step(1)\nkeep()", ""))

    WATCH = (
        "step(1); say('A watch.')\nconst c = {x: 1}\nconst f = figure(c.x, 2, 3, 4)\n"
        "const lever = f.box({r: 1})\nfor (let k = 0; k < 2; k++) f.box({w: k})\n"
    )

    def test_a_follow_up_that_forgot_keep_goes_on_with_what_it_uses(self):
        for program in (
            "// closer\n\nstep(7); say(\"Zoom in on the lever, please.\")\nf.only(lever)\n",
            "step(7); say('The lever.')\nconst red = f.box({w: 1})\n",
            "step(7)\nsay('Here.')\nlever.change({color: 'red'})\n",
            "step(7); say('Here.')\narrow([[c.x + 5, 2], [3, 4]])\n",
            "step(7); say('Here.')\ntext(10, 20, 'lever')\n",
        ):
            self.assertIs(explain.goes_on(program, self.WATCH), True, program)

    def test_a_new_drawing_does_not(self):
        for program in (
            "step(1); say('Side by side.')\nconst c = {x: 5}\ncard(c.x, 2, 3, 4)\n",
            "step(7); say('The lever, f.only(lever).')\nconst f = figure(1, 2, 3, 4)\nf.box({w: 1})\n",
            "step(1); say('A chart.')\nchart(1, 2, 3, 4)\n",
            "step(1); say('Hi.')\ntext(10, 20, 'lever')\n",
            "step(1); say('Hi.')\nconst lever = 4\nplot(lever => lever.x)\n",
        ):
            self.assertIs(explain.goes_on(program, self.WATCH), False, program)
            self.assertIs(explain.goes_on(program, ""), False, program)

    def test_it_waits_until_the_program_tells(self):
        for program in ("", "step(7); say('The le", "step(7); say('Hm.')\nf.on", "step(1)\nconst c = {x: 5}\n"):
            self.assertIsNone(explain.goes_on(program, self.WATCH), program)
        self.assertIs(explain.goes_on("step(7); say('Hm.')\nf.only()", self.WATCH, True), True)

    def test_spoken_lines(self):
        program = "say(\"It\\'s hot.\")\nsay('Two  words')\nsay(`At ${n} degrees`)\nsay(line)"
        self.assertEqual(
            explain.spoken_lines(program), ["It's hot.", "Two words", "At degrees"]
        )


class PageFileTests(unittest.TestCase):
    PAGE = explain.FOLDER / "page"

    def get(self, path, host=HOST):
        return page_file(self.PAGE, f"https://{host}/{path}", ("stage-worker.js",))

    def test_every_file_the_page_loads_is_there(self):
        page = (self.PAGE / "index.html").read_text(encoding="utf-8")
        names = re.findall(r'(?:src|href)="([^"#]+)"', page)
        self.assertTrue(names)
        for name in names:
            self.assertEqual(self.get(name.lstrip("./"))[0], 200, name)

    def test_nothing_outside_the_folder(self):
        for path in ("../guide.md", "..%2fguide.md", "%2e%2e/guide.md", "C:/Windows/win.ini", "", "no.js"):
            self.assertEqual(self.get(path)[0], 404, path)
        self.assertEqual(self.get("index.html", "example.com")[0], 404)

    def test_the_program_runs_without_the_network(self):
        self.assertIn("Content-Security-Policy", self.get("stage-worker.js")[1])
        page = (self.PAGE / "index.html").read_text(encoding="utf-8")
        self.assertIn("default-src 'none'", page)
        self.assertNotRegex(page, r"https?://(?!www\.w3\.org)")


class FakePage:
    def __init__(self, on_message, on_failure):
        self.on_message, self.on_failure = on_message, on_failure
        self.sent, self.shown, self.boxes, self.closed = [], [], None, threading.Event()

    def start(self):
        pass

    def show(self, rect, scale):
        self.shown.append((rect, scale))

    def hide(self):
        self.shown.append(None)

    def post(self, message):
        self.sent.append(message)

    def take_mouse(self, boxes):
        self.boxes = list(boxes)

    def picture(self):
        self.taken = Future()
        return self.taken

    def close(self):
        self.closed.set()

    def types(self):
        return [message["type"] for message in self.sent]


class FakeLines:
    def __init__(self):
        self.calls = []

    def prepare(self, number, text):
        self.calls.append(("prepare", number, text))

    def say(self, number, text, started, ended):
        self.calls.append(("say", number, text))
        started()
        self.ended = ended

    def stop(self):
        self.calls.append(("stop",))

    def close(self):
        self.calls.append(("close",))


class StageTests(unittest.TestCase):
    def setUp(self):
        self.pages, self.timers, self.events, self.asked, self.saves = [], {}, [], [], []
        self.voice, self.speaks, self.count = FakeLines(), False, 0
        self.closed = []

        def page(on_message, on_failure):
            self.pages.append(FakePage(on_message, on_failure))
            return self.pages[-1]

        def after(milliseconds, work):
            self.count += 1
            self.timers[self.count] = (milliseconds, work)
            return self.count

        self.stage = DrawingStage(
            lambda work: work(), after, lambda timer: self.timers.pop(timer, None),
            voice_enabled=lambda: self.speaks,
            on_event=lambda name, number: self.events.append((name, number)),
            on_part=self.asked.append, on_save=self.saves.append,
            on_close=lambda: self.closed.append(1),
            page_factory=page, voice_factory=lambda: self.voice,
        )
        self.canvas = make_canvas(SCREEN, 1.25)

    def run_timer(self, milliseconds):
        for number, (length, work) in list(self.timers.items()):
            if length == milliseconds:
                del self.timers[number]
                work()
                return
        self.fail(f"no timer of {milliseconds}")

    def draw(self, finish=True):
        self.stage.begin(self.canvas)
        self.stage.feed(PROGRAM, True)
        page = self.pages[-1]
        page.on_message({"type": "ready"})
        page.on_message({"type": "line", "k": 0, "text": "It starts."})
        page.on_message({"type": "programRan"})
        if finish:
            page.on_message({"type": "finished"})
        return page

    def test_what_comes_before_the_page_is_ready_waits_in_order(self):
        self.stage.begin(self.canvas)
        for end in (10, 20, len(PROGRAM)):
            self.stage.feed(PROGRAM[:end], end == len(PROGRAM))
        page = self.pages[0]
        self.assertEqual(page.sent, [])
        page.on_message({"type": "ready"})
        self.assertEqual(page.types(), ["beginStream", "feed"])
        self.assertEqual(page.sent[1]["code"], PROGRAM)
        self.assertEqual(page.shown, [(SCREEN, 1.25)])

    def test_a_whole_drawing(self):
        page = self.draw()
        self.assertTrue(self.stage.finished)
        self.assertEqual(self.stage.wait_for_lines(0), ["It starts."])
        self.assertIn(("drawing_done", 1), self.events)
        page.on_message({"type": "replay"})
        self.assertFalse(self.stage.finished)
        self.assertEqual(page.types()[-2:], ["beginStream", "feed"])

    def test_half_a_program(self):
        self.stage.begin(self.canvas)
        self.stage.feed("step(1)\n", False)
        self.assertTrue(self.stage.half)
        self.stage.feed(PROGRAM, True)
        self.assertFalse(self.stage.half)
        self.stage.clear()
        self.assertFalse(self.stage.half)

    def test_follow_up_adds_to_the_drawing(self):
        page = self.draw()
        self.stage.begin(self.canvas, keep=True)
        self.stage.feed("keep()\nstep(2)", True)
        self.assertEqual(page.types()[-2:], ["continueStream", "feed"])
        page.on_message({"type": "finished"})
        self.stage.replay()
        self.assertEqual(page.sent[-1]["code"], PROGRAM + "\n" + "keep()\nstep(2)")

    def test_keep_without_a_drawing_starts_a_new_one(self):
        self.stage.begin(self.canvas, keep=True)
        self.pages[0].on_message({"type": "ready"})
        self.assertEqual(self.pages[0].types(), ["beginStream"])

    def test_the_page_times_the_lines_without_the_voice(self):
        page = self.draw(finish=False)
        self.assertEqual(page.sent[0]["pace"], "estimate")
        page.on_message({"type": "say", "text": "a quiz question"})
        self.assertEqual(self.voice.calls, [])

    def test_lines_are_spoken_with_the_voice(self):
        self.speaks = True
        page = self.draw(finish=False)
        page.on_message({"type": "lineDue", "k": 0, "text": "It starts."})
        self.assertEqual(page.sent[0]["pace"], "speech")
        self.assertEqual(self.voice.calls, [("prepare", 0, "It starts."), ("say", 0, "It starts.")])
        self.assertEqual(page.types()[-1], "lineStarted")
        self.voice.ended()
        self.assertEqual(page.types()[-1], "lineEnded")
        self.stage.hush()
        self.assertEqual(self.voice.calls[-1], ("stop",))
        self.assertEqual(page.types()[-1], "finishNow")

    def test_hush_leaves_a_finished_drawing_alone(self):
        page = self.draw()
        before = page.types()
        self.stage.hush()
        self.assertEqual(page.types(), before)
        self.assertTrue(self.stage.finished)

    def test_clear_then_idle_ends_the_browser(self):
        page = self.draw()
        self.stage.clear()
        self.assertFalse(self.stage.showing)
        self.assertEqual((page.types()[-1], page.shown[-1]), ("clear", None))
        self.run_timer(explain_stage.IDLE_MS)
        self.assertTrue(page.closed.wait(2))
        self.stage.begin(self.canvas)
        self.assertEqual(len(self.pages), 2)

    def test_late_words_from_the_old_page_change_nothing(self):
        page = self.draw(finish=False)
        self.stage.clear()
        for message in ({"type": "finished"}, {"type": "figurePart", "text": "fan"}, {"type": "bounds"}):
            page.on_message(message)
        self.assertEqual((self.asked, self.saves), ([], []))
        self.assertFalse(self.stage.finished)

    def test_a_page_that_fails_twice_is_not_tried_again(self):
        for _ in range(explain_stage.MAX_FAILURES):
            self.assertTrue(self.stage.available)
            self.stage.begin(self.canvas)
            self.pages[-1].on_failure("gone")
            self.assertIsNone(self.stage.wait_for_lines(0))
            self.assertFalse(self.stage.showing)
        self.assertFalse(self.stage.available)
        self.stage.begin(self.canvas)
        self.assertEqual(len(self.pages), explain_stage.MAX_FAILURES)
        self.assertIsNone(self.stage.wait_for_lines(0))

    def test_a_page_that_never_answers_counts_as_failed(self):
        self.stage.begin(self.canvas)
        self.run_timer(explain_stage.READY_MS)
        self.assertIsNone(self.stage.wait_for_lines(0))
        self.assertIn(("drawing_failed", 1), self.events)

    def test_clicks_reach_only_the_drawings_own_places(self):
        page = self.draw()
        page.on_message({"type": "figures", "rects": [{"x": 1, "y": 2, "w": 3, "h": 4}, "bad"]})
        self.assertEqual(page.boxes, [(1, 2, 3, 4)])
        page.on_message({"type": "figurePart", "text": " fan "})
        self.assertEqual(self.asked, ["fan"])
        page.on_message({"type": "close"})
        self.assertEqual(self.closed, [1])

    def test_nothing_is_fetched_from_the_network(self):
        page = self.draw()
        page.on_message({"type": "photoWanted", "id": 7})
        self.assertEqual(page.sent[-1], {"type": "photo", "id": 7, "failed": True})

    def test_save_the_picture(self):
        page = self.draw()
        page.on_message({"type": "save"})
        self.assertEqual(page.types()[-2:], ["recording", "measure"])
        page.on_message({"type": "bounds", "x": 10, "y": 10, "w": 50, "h": 20, "pageWidth": 100})
        self.run_timer(explain_stage.PICTURE_MS)
        self.assertEqual(len(self.saves), 1)
        from PIL import Image

        data = io.BytesIO()
        Image.new("RGB", (200, 100), "white").save(data, "PNG")
        page.taken.set_result(data.getvalue())
        self.assertEqual(page.sent[-1], {"type": "recording", "on": False})
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch("bridge.office_com.results_dir", return_value=Path(folder) / "Passport"):
                path = save_picture(self.saves[0])
            with Image.open(path) as image:
                self.assertEqual(image.size, (100, 40))

    def test_a_picture_that_fails_says_so(self):
        future = Future()
        future.set_exception(RuntimeError("no"))
        self.assertIsNone(save_picture((future, {})))
        page = self.draw()
        self.stage.saved(None)
        self.assertEqual(page.sent[-1]["state"], "failed")

    def test_the_page_says_where_the_picture_is(self):
        page = self.draw()
        for folder, words in (
            (Path("C:/Somewhere/Documents"), "Saved in Documents, Passport"),
            (Path.home(), "Saved in your user folder, Passport"),
        ):
            self.stage.saved(folder / "Passport" / "Drawing.png")
            self.assertEqual(page.sent[-1]["text"], words)

    def test_close_ends_everything(self):
        page = self.draw()
        self.stage.close()
        self.assertTrue(page.closed.wait(2))
        self.assertFalse(self.stage.available)
        self.stage.begin(self.canvas)
        self.assertEqual(len(self.pages), 1)


class FakeSynth:
    def __init__(self, seconds=0.02, works=True):
        self.seconds, self.works, self.made = seconds, works, []

    def make(self, text, path):
        import wave

        self.made.append(text)
        if not self.works:
            return False
        with wave.open(path, "wb") as sound:
            sound.setnchannels(1)
            sound.setsampwidth(2)
            sound.setframerate(8000)
            sound.writeframes(b"\0\0" * int(8000 * self.seconds))
        return True

    def close(self):
        pass


class LineVoiceTests(unittest.TestCase):
    def make(self, synth):
        self.played = []
        voice = LineVoice(synth, self.played.append)
        self.addCleanup(voice.close)
        return voice

    def test_lines_play_in_order(self):
        voice, log, done = self.make(FakeSynth()), [], threading.Event()
        for number in range(3):
            voice.prepare(number, f"line {number}")
        for number in range(3):
            voice.say(
                number, f"line {number}", lambda n=number: log.append(("on", n)),
                lambda n=number: (log.append(("off", n)), done.set() if n == 2 else None),
            )
        self.assertTrue(done.wait(5))
        self.assertEqual(log, [(kind, n) for n in range(3) for kind in ("on", "off")])
        self.assertEqual(len(self.played), 3)

    def test_a_line_without_sound_takes_its_time(self):
        voice, done = self.make(FakeSynth(works=False)), threading.Event()
        voice.prepare(0, "hi")
        begin = time.monotonic()
        voice.say(0, "hi", lambda: None, done.set)
        self.assertTrue(done.wait(5))
        self.assertGreaterEqual(time.monotonic() - begin, 0.7)
        self.assertEqual(self.played, [])

    def test_stop_ends_the_line_and_its_callbacks(self):
        voice = self.make(FakeSynth(seconds=5))
        started, ended = threading.Event(), threading.Event()
        voice.prepare(0, "long")
        voice.say(0, "long", started.set, ended.set)
        self.assertTrue(started.wait(5))
        voice.stop()
        self.assertFalse(ended.wait(0.2))
        self.assertEqual(self.played[-1], None)
        voice.prepare(0, "next")
        voice.say(0, "next", lambda: None, lambda: None)
        begin = time.monotonic()
        voice.close()
        self.assertLess(time.monotonic() - begin, 3)


class DockedPanelTests(unittest.TestCase):
    def test_a_click_elsewhere_keeps_the_panel_beside_a_drawing(self):
        import tkinter as tk

        from bridge.ask_panel import AskPanel

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display for tkinter")
        self.addCleanup(root.destroy)
        root.withdraw()
        panel = AskPanel(root, lambda name, payload: None, scale=1.0)
        self.assertFalse(panel._stays_open())
        panel.dock(True)
        self.assertTrue(panel._stays_open())
        panel.dock(False)
        self.assertFalse(panel._stays_open())


if __name__ == "__main__":
    unittest.main()
