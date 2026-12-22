import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import time
import unittest
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest import mock

from bridge.ask import AskConversation, AskImage, AskResult, AskSource, AskTurn
from bridge.ask_panel import (
    ACTIVITY_TEXT,
    ERROR_TEXT,
    NOTICE_TEXT,
    QUEUED_TEXT,
    WAITING_TEXT,
    REPLACE_ERROR_TEXT,
    REPLACE_NOT_COPIED_TEXT,
    STARTING_TEXT,
    AskPanel,
    PanelView,
    _demo_image,
    table_widths,
    _demo_states,
    ease_settle,
    next_frame_delay_ms,
    _new_thread,
    place_anchored,
    place_compact,
    place_expanded,
    reduce,
    selection_quote,
    source_sites,
    sources_text,
    thumbnail_size,
    wave_delay_ms,
    wave_heights,
)


def make_conversation(text="hello", editable=True, turns=()):
    conversation = AskConversation.start(SimpleNamespace(text=text, editable=editable))
    for turn in turns:
        conversation = conversation.after(turn.question, AskResult(turn.mode, turn.answer))
    return conversation


def labels(widget):
    """Every text under a window."""
    own = [str(widget.cget("text"))] if "text" in widget.keys() else []
    return own + [text for child in widget.winfo_children() for text in labels(child)]


class AskTurnFieldTests(unittest.TestCase):
    def test_turn_defaults_and_after_records_mode_and_typed(self):
        self.assertEqual(AskTurn("q", "a").mode, "answer")
        self.assertFalse(AskTurn("q", "a").typed)
        conversation = make_conversation()
        answer = conversation.after("what?", AskResult("answer", "this"))
        self.assertEqual(answer.turns[-1].mode, "answer")
        self.assertFalse(answer.turns[-1].typed)
        replaced = conversation.after("fix", AskResult("replace", "fixed"), typed=True)
        self.assertEqual(replaced.turns[-1].mode, "replace")
        self.assertTrue(replaced.turns[-1].typed)
        with self.assertRaises(ValueError):
            AskTurn("q", "a", mode="edit")
        with self.assertRaises(ValueError):
            AskTurn("q", "a", typed="yes")


class PanelViewTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        view = PanelView()
        self.assertEqual(view.mode, "closed")
        self.assertIsNone(view.conversation)
        self.assertIsNone(view.pending)
        self.assertFalse(view.busy)
        self.assertIsNone(view.error)
        self.assertFalse(view.copied)
        self.assertFalse(view.listening)
        with self.assertRaises(ValueError):
            PanelView(mode="other")
        with self.assertRaises(FrozenInstanceError):
            view.mode = "compact"

    def test_properties(self):
        conversation = make_conversation(editable=True)
        view = PanelView(mode="compact", conversation=conversation)
        self.assertIsNone(view.latest_turn)
        self.assertFalse(view.can_replace)
        self.assertEqual(view.placeholder, "Ask about the selection\u2026")
        answer = PanelView(
            mode="compact",
            conversation=conversation.after("q", AskResult("answer", "a")),
        )
        self.assertEqual(answer.latest_turn, AskTurn("q", "a"))
        self.assertTrue(answer.can_replace)
        self.assertEqual(answer.placeholder, "Ask a follow-up\u2026")
        read_only = PanelView(
            mode="compact",
            conversation=make_conversation(editable=False).after(
                "q", AskResult("answer", "a")
            ),
        )
        self.assertFalse(read_only.can_replace)
        replaced = PanelView(
            mode="compact",
            conversation=make_conversation().after("q", AskResult("replace", "b")),
        )
        self.assertFalse(replaced.can_replace)
        self.assertEqual(replaced.latest_turn.mode, "replace")

    def test_image_conversation_placeholder_and_read_only(self):
        image = AskImage("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 8)
        conversation = AskConversation.from_image(image)
        view = PanelView(mode="compact", conversation=conversation)
        self.assertIs(view.conversation.image, image)
        self.assertFalse(view.conversation.editable)
        self.assertEqual(view.placeholder, "Ask about this area\u2026")
        self.assertFalse(view.can_replace)
        answered = PanelView(
            mode="compact",
            conversation=conversation.after("what?", AskResult("answer", "this")),
        )
        self.assertEqual(answered.placeholder, "Ask a follow-up\u2026")
        self.assertFalse(answered.can_replace)
        self.assertEqual(answered.latest_turn, AskTurn("what?", "this"))
        self.assertEqual(reduce(answered, "replace_started"), answered)


class FailedQuestionTests(unittest.TestCase):
    def test_a_failed_question_keeps_its_words_and_partial_answer(self):
        view = PanelView(mode="compact", conversation=make_conversation())
        view = reduce(view, ("typed_submit", "Why?"))
        view = reduce(view, ("stream", "Because"))
        view = reduce(view, ("failed", "Hermes couldn't finish."))
        self.assertEqual((view.pending, view.partial, view.busy), ("Why?", "Because", False))
        self.assertEqual(reduce(view, ("typed_submit", "Why?")).partial, "")

    def test_the_placeholder_only_mentions_a_selection_that_exists(self):
        with_text = PanelView(mode="compact", conversation=make_conversation("hello"))
        without = PanelView(mode="compact", conversation=AskConversation.companion(0))
        self.assertIn("selection", with_text.placeholder)
        self.assertNotIn("selection", without.placeholder)


class SourceSitesTests(unittest.TestCase):
    def test_source_sites_hosts_order_and_limit(self):
        sources = (
            AskSource("Python", "https://www.python.org/doc/"),
            AskSource("Example", "https://example.com/guide"),
            AskSource("MDN", "https://developer.mozilla.org/en-US/docs/Web"),
            AskSource("Extra", "https://extra.example/other"),
        )
        self.assertEqual(
            source_sites(sources),
            [
                ("python.org", "https://www.python.org/doc/"),
                ("example.com", "https://example.com/guide"),
                (
                    "developer.mozilla.org",
                    "https://developer.mozilla.org/en-US/docs/Web",
                ),
            ],
        )
        self.assertEqual(
            source_sites(sources, limit=1),
            [("python.org", "https://www.python.org/doc/")],
        )
        self.assertEqual(source_sites(sources, limit="2")[1][0], "example.com")
        self.assertEqual(
            source_sites(sources[:1], limit=5),
            [("python.org", "https://www.python.org/doc/")],
        )

    def test_source_sites_empty_and_invalid_input(self):
        self.assertEqual(source_sites(()), [])
        self.assertEqual(source_sites(None), [])
        self.assertEqual(source_sites("not sources"), [])
        self.assertEqual(source_sites(42), [])
        one = (AskSource("Python", "https://www.python.org/doc/"),)
        for limit in (0, -1, "x", None):
            with self.subTest(limit=limit):
                self.assertEqual(source_sites(one, limit=limit), [])

    def test_source_sites_bad_entries_are_skipped(self):
        sources = (
            SimpleNamespace(title="Broken", url=None),
            SimpleNamespace(title="Number", url=42),
            SimpleNamespace(title="Empty", url=""),
            SimpleNamespace(title="Empty title", url="https://Example.com/x"),
            SimpleNamespace(title="", url="https://[bad"),
        )
        self.assertEqual(
            source_sites(sources),
            [
                ("example.com", "https://Example.com/x"),
                ("https://[bad", "https://[bad"),
            ],
        )

    def test_sources_text(self):
        self.assertEqual(sources_text([]), "")
        self.assertEqual(
            sources_text([("Python", "https://www.python.org/doc/")]),
            "Sources: Python",
        )
        self.assertEqual(
            sources_text(
                [("python.org", "a"), ("example.com", "b"), ("MDN", "c")]
            ),
            "Sources: python.org \u00b7 example.com \u00b7 MDN",
        )
        self.assertEqual(
            sources_text([("", "a"), ("Python", "b"), (None, "c")]),
            "Sources: Python",
        )


class ThumbnailSizeTests(unittest.TestCase):
    def test_thumbnail_size_keeps_aspect_and_never_upscales(self):
        self.assertEqual(thumbnail_size((36, 22), 348), (36, 22))
        self.assertEqual(thumbnail_size((1000, 100), 300), (300, 30))
        self.assertEqual(thumbnail_size((1000, 400), 300), (240, 96))
        self.assertEqual(thumbnail_size((100, 1000), 300), (10, 96))
        self.assertEqual(thumbnail_size((1000, 1), 300), (300, 1))
        self.assertEqual(thumbnail_size((360, 220), 348, 96), (157, 96))
        self.assertEqual(thumbnail_size((1000, 100), 300, max_height=40), (300, 30))

    def test_thumbnail_size_invalid_inputs_return_none(self):
        cases = (
            (None, 300, 96),
            ("abc", 300, 96),
            ((10,), 300, 96),
            ((0, 10), 300, 96),
            ((10, 0), 300, 96),
            ((-5, 10), 300, 96),
            ((10, 10), 0, 96),
            ((10, 10), 300, 0),
            ((10, 10), None, 96),
        )
        for size, max_width, max_height in cases:
            with self.subTest(size=size, max_width=max_width, max_height=max_height):
                self.assertIsNone(thumbnail_size(size, max_width, max_height))


class DemoStateTests(unittest.TestCase):
    def test_demo_image_is_png(self):
        image = _demo_image()
        self.assertIsInstance(image, AskImage)
        self.assertEqual(image.mime, "image/png")
        self.assertTrue(image.data.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_demo_states_cover_screen_area_and_sources(self):
        states = {name: (view, activate) for name, view, activate in _demo_states()}
        self.assertEqual(len(states), 11)
        area, area_activate = states["10-screen-area"]
        self.assertFalse(area_activate)
        self.assertEqual(area.mode, "compact")
        self.assertIsNotNone(area.conversation.image)
        self.assertEqual(area.placeholder, "Ask a follow-up\u2026")
        self.assertFalse(area.can_replace)
        sources, sources_activate = states["11-sources"]
        self.assertFalse(sources_activate)
        last = sources.conversation.turns[-1]
        self.assertEqual(
            source_sites(last.sources),
            [
                ("python.org", "https://www.python.org/doc/"),
                ("example.com", "https://example.com/guide"),
                (
                    "developer.mozilla.org",
                    "https://developer.mozilla.org/en-US/docs/Web",
                ),
            ],
        )


class ReduceTests(unittest.TestCase):
    def test_open_with_conversation_and_without(self):
        conversation = make_conversation()
        opened = reduce(PanelView(), ("open", conversation))
        self.assertEqual(opened.mode, "compact")
        self.assertIs(opened.conversation, conversation)
        self.assertFalse(opened.busy)
        empty = reduce(PanelView(mode="expanded"), "open")
        self.assertEqual(empty.mode, "compact")
        self.assertIsNone(empty.conversation)
        invalid = reduce(PanelView(), ("open", "not a conversation"))
        self.assertIsNone(invalid.conversation)

    def test_typed_submit_sets_pending_and_busy(self):
        view = PanelView(mode="compact", conversation=make_conversation())
        submitted = reduce(view, ("typed_submit", "  why?  "))
        self.assertEqual(submitted.pending, "why?")
        self.assertTrue(submitted.busy)
        self.assertFalse(submitted.listening)
        self.assertIsNone(submitted.error)
        self.assertFalse(submitted.copied)
        self.assertEqual(reduce(submitted, ("typed_submit", "again")), submitted)
        self.assertEqual(reduce(view, ("typed_submit", "   ")), view)
        self.assertEqual(reduce(view, ("typed_submit", 5)), view)
        self.assertEqual(reduce(PanelView(), ("typed_submit", "why?")), PanelView())

    def test_voice_started_and_thinking(self):
        conversation = make_conversation()
        view = PanelView(mode="compact", conversation=conversation)
        listening = reduce(view, "voice_started")
        self.assertTrue(listening.listening)
        self.assertTrue(listening.busy)
        self.assertIsNone(listening.pending)
        self.assertFalse(listening.copied)
        thinking = reduce(listening, ("thinking", "  compare? "))
        self.assertFalse(thinking.listening)
        self.assertTrue(thinking.busy)
        self.assertEqual(thinking.pending, "compare?")
        self.assertEqual(reduce(thinking, ("thinking", "")), thinking)
        self.assertEqual(reduce(thinking, ("thinking", 5)), thinking)
        self.assertEqual(
            reduce(PanelView(mode="compact"), "voice_started"),
            PanelView(mode="compact"),
        )
        self.assertEqual(reduce(PanelView(), "voice_started"), PanelView())

    def test_answered_updates_conversation_and_clears_progress(self):
        conversation = make_conversation()
        updated = conversation.after("why?", AskResult("answer", "because"))
        view = PanelView(
            mode="compact",
            conversation=conversation,
            pending="why?",
            busy=True,
            listening=True,
            error=ERROR_TEXT,
            copied=True,
        )
        done = reduce(view, ("answered", updated))
        self.assertIs(done.conversation, updated)
        self.assertIs(done.latest_turn, updated.turns[-1])
        self.assertIsNone(done.pending)
        self.assertFalse(done.busy)
        self.assertFalse(done.listening)
        self.assertIsNone(done.error)
        self.assertFalse(done.copied)
        cleared = reduce(view, "answered")
        self.assertIs(cleared.conversation, conversation)
        self.assertFalse(cleared.busy)
        closed = PanelView()
        self.assertEqual(reduce(closed, ("answered", updated)), closed)

    def test_failed_keeps_question_and_sets_error(self):
        conversation = make_conversation()
        view = PanelView(
            mode="compact",
            conversation=conversation,
            pending="why?",
            busy=True,
            listening=True,
            copied=True,
        )
        failed = reduce(view, "failed")
        self.assertFalse(failed.busy)
        self.assertFalse(failed.listening)
        self.assertEqual(failed.error, ERROR_TEXT)
        self.assertEqual(failed.pending, "why?")
        self.assertFalse(failed.copied)
        custom = reduce(view, ("failed", "  offline  "))
        self.assertEqual(custom.error, "offline")
        blank = reduce(view, ("failed", "   "))
        self.assertEqual(blank.error, ERROR_TEXT)
        self.assertEqual(reduce(PanelView(), "failed"), PanelView())

    def test_expand_and_compact(self):
        conversation = make_conversation()
        compact = PanelView(mode="compact", conversation=conversation)
        expanded = reduce(compact, "expand")
        self.assertEqual(expanded.mode, "expanded")
        self.assertEqual(reduce(expanded, "expand"), expanded)
        self.assertEqual(reduce(expanded, "compact").mode, "compact")
        self.assertEqual(reduce(compact, "compact"), compact)
        self.assertEqual(reduce(PanelView(mode="compact"), "expand"), PanelView(mode="compact"))
        self.assertEqual(reduce(PanelView(), "expand"), PanelView())
        self.assertEqual(reduce(PanelView(), "compact"), PanelView())

    def test_copy_done_flag_and_reset(self):
        conversation = make_conversation().after("q", AskResult("answer", "a"))
        view = PanelView(mode="compact", conversation=conversation)
        copied = reduce(view, "copy_done")
        self.assertTrue(copied.copied)
        self.assertFalse(reduce(copied, ("copy_done", False)).copied)
        empty = PanelView(mode="compact", conversation=make_conversation())
        self.assertEqual(reduce(empty, "copy_done"), empty)
        self.assertEqual(reduce(PanelView(), "copy_done"), PanelView())

    def test_replace_started_and_failed(self):
        conversation = make_conversation().after("q", AskResult("answer", "a"))
        view = PanelView(
            mode="compact",
            conversation=conversation,
            error=ERROR_TEXT,
            copied=True,
            listening=True,
        )
        started = reduce(view, "replace_started")
        self.assertTrue(started.busy)
        self.assertTrue(started.replacing)
        self.assertFalse(started.listening)
        self.assertIsNone(started.error)
        self.assertFalse(started.copied)
        self.assertEqual(reduce(started, "replace_started"), started)
        self.assertEqual(reduce(PanelView(), "replace_started"), PanelView())

        read_only = PanelView(
            mode="compact",
            conversation=make_conversation(editable=False).after(
                "q", AskResult("answer", "a")
            ),
        )
        self.assertEqual(reduce(read_only, "replace_started"), read_only)
        no_answer = PanelView(mode="compact", conversation=make_conversation())
        self.assertEqual(reduce(no_answer, "replace_started"), no_answer)
        busy = PanelView(
            mode="compact",
            conversation=conversation,
            busy=True,
            pending="q",
        )
        self.assertEqual(reduce(busy, "replace_started"), busy)

        failed = reduce(started, "replace_failed")
        self.assertEqual(failed.error, REPLACE_ERROR_TEXT)
        self.assertFalse(failed.busy)
        self.assertFalse(failed.replacing)
        self.assertFalse(failed.listening)
        self.assertFalse(failed.copied)
        self.assertTrue(failed.can_replace)
        self.assertEqual(reduce(PanelView(), "replace_failed"), PanelView())
        not_copied = reduce(started, ("replace_failed", False))
        self.assertEqual(not_copied.error, REPLACE_NOT_COPIED_TEXT)

    def test_replace_flag_clears_on_new_activity(self):
        conversation = make_conversation().after("q", AskResult("answer", "a"))
        started = reduce(
            PanelView(mode="compact", conversation=conversation),
            "replace_started",
        )
        self.assertTrue(reduce(started, "expand").replacing)
        self.assertTrue(reduce(started, "compact").replacing)
        self.assertFalse(reduce(started, "voice_started").replacing)
        self.assertFalse(reduce(started, ("thinking", "next")).replacing)
        self.assertEqual(reduce(started, ("typed_submit", "next")), started)
        self.assertFalse(reduce(started, "answered").replacing)
        self.assertFalse(reduce(started, "failed").replacing)
        self.assertFalse(reduce(started, "close").replacing)

    def test_close_and_unknown_events(self):
        conversation = make_conversation()
        view = PanelView(
            mode="expanded",
            conversation=conversation,
            pending="q",
            busy=True,
            error=ERROR_TEXT,
            copied=True,
            listening=True,
        )
        self.assertEqual(reduce(view, "close"), PanelView())
        for event in ("unknown", None, 42, ("unknown", "x"), ("open",), () ):
            with self.subTest(event=event):
                self.assertEqual(reduce(view, event), view)


class AnswerFadeTests(unittest.TestCase):
    def test_answer_is_new_for_fresh_answer_and_changed_text(self):
        panel = AskPanel.__new__(AskPanel)
        panel._docked = False
        conversation = make_conversation().after("q", AskResult("answer", "a"))
        answered = PanelView(mode="compact", conversation=conversation)
        self.assertTrue(panel._answer_is_new(PanelView(), answered))
        self.assertTrue(
            panel._answer_is_new(PanelView(mode="compact"), answered)
        )
        self.assertFalse(panel._answer_is_new(answered, answered))
        changed = PanelView(
            mode="compact",
            conversation=conversation.after("q2", AskResult("answer", "b")),
        )
        self.assertTrue(panel._answer_is_new(answered, changed))
        busy = PanelView(
            mode="compact", conversation=make_conversation(), busy=True
        )
        self.assertTrue(panel._answer_is_new(busy, answered))
        self.assertFalse(
            panel._answer_is_new(answered, PanelView(mode="compact"))
        )

    def test_notice_and_replace_error_text(self):
        self.assertEqual(
            REPLACE_ERROR_TEXT,
            "Couldn't replace the selection. Answer copied.",
        )
        self.assertEqual(STARTING_TEXT, "Passport is still starting.")


class PlacementTests(unittest.TestCase):
    WORK = (0, 0, 1920, 1080)
    SIZE = (440, 300)

    def test_open_panel_keeps_its_top_edge_when_it_grows(self):
        self.assertEqual(
            place_anchored((512, 412, 440, 300), (440, 380), self.WORK, 12, False),
            (512, 412, 440, 380),
        )

    def test_panel_opened_above_pointer_keeps_its_bottom_edge(self):
        self.assertEqual(
            place_anchored((512, 767, 440, 300), (440, 250), self.WORK, 12, True),
            (512, 817, 440, 250),
        )

    def test_anchored_panel_moves_only_to_stay_on_screen(self):
        self.assertEqual(
            place_anchored((512, 700, 440, 300), (440, 500), self.WORK, 12, False),
            (512, 568, 440, 500),
        )
        self.assertEqual(
            place_anchored((512, 100, 440, 200), (440, 400), self.WORK, 12, True),
            (512, 12, 440, 400),
        )

    def test_follow_up_keeps_the_thread_and_a_new_selection_starts_one(self):
        first = make_conversation("hello")
        later = first.after("why", AskResult("answer", "because"))
        other = make_conversation("other text")
        open_view = PanelView(mode="compact", conversation=first)
        self.assertFalse(_new_thread(open_view, PanelView(mode="compact", conversation=later)))
        self.assertTrue(_new_thread(open_view, PanelView(mode="compact", conversation=other)))
        self.assertTrue(_new_thread(PanelView(mode="compact", notice="x"), open_view))
        self.assertFalse(_new_thread(open_view, PanelView(mode="compact", notice="x")))

    def test_compact_below_right_of_pointer(self):
        self.assertEqual(
            place_compact((500, 400), self.SIZE, self.WORK, 12),
            (512, 412, 440, 300),
        )

    def test_compact_flips_above_when_bottom_has_no_room(self):
        x, y, width, height = place_compact((500, 1079), self.SIZE, self.WORK, 12)
        self.assertEqual((x, y, width, height), (512, 767, 440, 300))

    def test_compact_clamps_at_each_screen_edge(self):
        cases = (
            ((0, 0), (12, 12)),
            ((1919, 400), (1468, 412)),
            ((500, 0), (512, 12)),
            ((1919, 1079), (1468, 767)),
            ((0, 1079), (12, 767)),
        )
        for pointer, expected in cases:
            with self.subTest(pointer=pointer):
                result = place_compact(pointer, self.SIZE, self.WORK, 12)
                self.assertEqual(result, (expected[0], expected[1], 440, 300))

    def test_compact_multi_monitor_negative_coordinates(self):
        work = (-1920, 0, 0, 1080)
        self.assertEqual(
            place_compact((-1500, 200), self.SIZE, work, 12),
            (-1488, 212, 440, 300),
        )
        at_left = place_compact((-1920, 0), self.SIZE, work, 12)
        self.assertEqual(at_left, (-1908, 12, 440, 300))
        at_right = place_compact((-10, 100), self.SIZE, work, 12)
        self.assertEqual(at_right, (-452, 112, 440, 300))
        work_above = (-1920, -1080, 0, 0)
        placed = place_compact((-1000, -10), self.SIZE, work_above, 12)
        self.assertEqual(placed, (-988, -322, 440, 300))

    def test_compact_tiny_work_area_stays_at_origin(self):
        self.assertEqual(
            place_compact((100, 100), self.SIZE, (0, 0, 300, 200), 12),
            (0, 0, 440, 300),
        )

    def test_expanded_docks_right_full_height(self):
        self.assertEqual(
            place_expanded((420, 600), self.WORK),
            (1488, 12, 420, 1056),
        )
        self.assertEqual(
            place_expanded((420, 600), self.WORK, margin=20),
            (1480, 20, 420, 1040),
        )

    def test_expanded_multi_monitor_and_narrow_work_area(self):
        self.assertEqual(
            place_expanded((420, 600), (-1920, 0, 0, 1080)),
            (-432, 12, 420, 1056),
        )
        self.assertEqual(
            place_expanded((500, 600), (0, 0, 340, 200)),
            (12, 12, 316, 176),
        )


class MotionHelperTests(unittest.TestCase):
    def test_motion_starts_from_rest_and_lands(self):
        self.assertEqual(ease_settle(-1.0), 0.0)
        self.assertEqual(ease_settle(0.0), 0.0)
        self.assertEqual(ease_settle(1.0), 1.0)
        self.assertEqual(ease_settle(2.0), 1.0)
        self.assertLess(ease_settle(0.05), 0.1)
        self.assertGreater(ease_settle(0.6), 0.94)

    def test_next_frame_delay_reaches_deadline(self):
        delay = next_frame_delay_ms(1.0, 1.0, 140, 60)
        self.assertGreaterEqual(delay, 1)
        self.assertLessEqual(delay, 17)
        late = next_frame_delay_ms(1.0, 1.2, 140, 60)
        self.assertEqual(late, 1)
        final = next_frame_delay_ms(1.0, 1.0 + 130.0 / 1000.0, 140, 60)
        self.assertAlmostEqual(final, 10, delta=1)

    def test_wave_delay_stays_positive(self):
        delay = wave_delay_ms(2.0, 2.0, 30)
        self.assertGreaterEqual(delay, 1)
        self.assertLessEqual(delay, 34)
        self.assertEqual(wave_delay_ms(2.0, 5.0, 30) >= 1, True)

    def test_wave_heights_bounded_and_move(self):
        first = wave_heights(0.0)
        self.assertEqual(len(first), 5)
        for value in first:
            self.assertGreaterEqual(value, 0.22)
            self.assertLessEqual(value, 1.0)
        later = wave_heights(0.2)
        self.assertNotEqual(first, later)
        self.assertEqual(len(wave_heights(0.0, bars=3)), 3)

    def test_selection_quote_collapses_and_truncates(self):
        self.assertEqual(selection_quote("  hello\n  world  "), "hello world")
        long_text = "a" * 120
        quote = selection_quote(long_text)
        self.assertEqual(quote, "a" * 90 + "\u2026")
        self.assertEqual(len(selection_quote("short", limit=10)), 5)

    def test_notice_event_opens_small_view(self):
        view = reduce(PanelView(), ("notice", "  Pick some text.  "))
        self.assertEqual(view.mode, "compact")
        self.assertEqual(view.notice, "Pick some text.")
        self.assertIsNone(view.conversation)
        blank = reduce(PanelView(), ("notice", "   "))
        self.assertEqual(blank.notice, NOTICE_TEXT)
        closed = reduce(view, "close")
        self.assertEqual(closed.mode, "closed")
        self.assertIsNone(closed.notice)


class DisplayHeightTests(unittest.TestCase):
    class FakeText:
        def __init__(self, count=None, index="1.0"):
            self._count = count
            self._index = index

        def count(self, *args):
            return self._count

        def index(self, *args):
            return self._index

    def test_three_line_answer_counts_display_breaks_plus_one(self):
        panel = AskPanel.__new__(AskPanel)
        panel._docked = False
        widget = self.FakeText((2,), "3.0")
        self.assertEqual(panel._display_lines(widget, "one\ntwo\nthree"), 3)
        self.assertEqual(panel._display_lines(self.FakeText((0,), "1.5"), "one"), 1)
        self.assertEqual(panel._display_lines(self.FakeText((4,), "5.0"), "x"), 5)

    def test_display_lines_fallbacks(self):
        panel = AskPanel.__new__(AskPanel)
        panel._docked = False
        self.assertEqual(
            panel._display_lines(self.FakeText(None, "3.4"), "a\nb\nc"), 3
        )
        self.assertEqual(
            panel._display_lines(self.FakeText(None, ""), "a\nb\nc"), 3
        )



class ClickOutsideTests(unittest.TestCase):
    class FakeRoot:
        def __init__(self):
            self.scheduled = []

        def after(self, _ms, callback):
            self.scheduled.append(callback)
            return "after#1"

        def after_cancel(self, _id):
            pass

    def panel(self, held):
        from unittest import mock
        import bridge.ask_panel as ask_panel

        actions = []
        panel = AskPanel.__new__(AskPanel)
        panel._docked = False
        panel._root = self.FakeRoot()
        panel._on_action = lambda name, payload: actions.append(name)
        panel._visible = True
        panel._view = PanelView(mode="compact")
        panel._entry = None
        panel._rect = (100, 100, 400, 300)
        panel._click_id = None
        state = {"down": held, "pos": (0, 0)}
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

    def test_new_press_outside_closes(self):
        panel, state, actions = self.panel(held=False)
        state.update(down=True, pos=(50, 50))
        panel._tick_click_watch()
        self.assertEqual(actions, ["close"])

    def press_outside(self, panel, state):
        state.update(down=False)
        panel._tick_click_watch()
        state.update(down=True, pos=(50, 50))
        panel._tick_click_watch()

    def test_press_outside_keeps_an_answer_that_is_on_its_way(self):
        panel, state, actions = self.panel(held=False)
        panel._view = PanelView(mode="compact", busy=True, pending="Why?")
        self.press_outside(panel, state)
        self.assertEqual(actions, [])
        panel._view = PanelView(mode="compact")
        self.press_outside(panel, state)
        self.assertEqual(actions, ["close"])

    def test_press_outside_keeps_a_draft(self):
        panel, state, actions = self.panel(held=False)
        panel._entry = SimpleNamespace(value="half a quest")
        self.press_outside(panel, state)
        self.assertEqual(actions, [])
        panel._entry.value = " \n"
        self.press_outside(panel, state)
        self.assertEqual(actions, ["close"])

    def test_press_inside_keeps_panel_open(self):
        panel, state, actions = self.panel(held=False)
        state.update(down=True, pos=(250, 200))
        panel._tick_click_watch()
        self.assertEqual(actions, [])
        self.assertIsNotNone(panel._click_id)

    def test_button_held_when_panel_opened_does_not_close(self):
        panel, state, actions = self.panel(held=True)
        state.update(down=True, pos=(50, 50))
        panel._tick_click_watch()
        self.assertEqual(actions, [])
        state.update(down=False)
        panel._tick_click_watch()
        state.update(down=True)
        panel._tick_click_watch()
        self.assertEqual(actions, ["close"])


class PrepareTests(unittest.TestCase):
    def test_a_window_made_ahead_stays_hidden_and_is_the_one_that_opens(self):
        try:
            import tkinter as tk

            root = tk.Tk()
        except Exception:
            self.skipTest("no display for tkinter")
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = AskPanel(root, lambda *_: None)
        self.addCleanup(panel.close)
        panel.prepare()
        root.update()
        top = panel._top
        self.assertFalse(top.winfo_viewable())
        self.assertIsNone(panel.bounds())
        panel.show(reduce(PanelView(), ("open", AskConversation.companion(0, web=False))))
        root.update()
        self.assertIs(panel._top, top)
        self.assertTrue(top.winfo_viewable())


class FineTimerTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_it_runs_only_while_something_moves(self):
        try:
            import tkinter as tk

            root = tk.Tk()
        except Exception:
            self.skipTest("no display for tkinter")
        root.withdraw()
        self.addCleanup(root.destroy)
        calls = []
        with mock.patch("bridge.ask_panel._fine_timer", calls.append), \
                mock.patch("bridge.ask_panel._mouse_buttons_down", return_value=False):
            panel = AskPanel(root, lambda *_: None)
            self.addCleanup(panel.close)
            panel.show(reduce(PanelView(), ("open", AskConversation.companion(0, web=False))))
            self.assertEqual(calls, [True])
            end = time.monotonic() + 3
            while len(calls) < 2 and time.monotonic() < end:
                root.update()
                time.sleep(0.005)
            self.assertEqual(calls, [True, False])
            self.assertTrue(panel._visible)
            panel.close()
            self.assertEqual(calls, [True, False])


class NextQuestionTests(unittest.TestCase):
    """Enter while Hermes is answering sends the question once the answer is in."""

    def setUp(self):
        try:
            import tkinter as tk

            self.root = tk.Tk()
        except Exception:
            self.skipTest("no display for tkinter")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.actions = []
        self.panel = AskPanel(self.root, lambda name, payload: self.actions.append((name, payload)))
        self.addCleanup(self.panel.close)
        self.view = reduce(
            PanelView(), ("open", AskConversation.companion(0, web=False))
        )
        self.panel.show(self.view)
        self.step(("typed_submit", "First?"))

    def step(self, event):
        self.view = reduce(self.view, event)
        self.panel.show(self.view)
        self.root.update()

    def enter(self, text):
        self.panel._entry.insert("end", text)
        self.panel._on_entry_return()
        self.root.update()

    def sent(self):
        return [payload for name, payload in self.actions if name == "typed_submit"]

    def answered(self):
        talk = self.view.conversation.after("First?", AskResult("answer", "Yes."), typed=True)
        self.step(("answered", talk))

    def test_waits_for_the_answer(self):
        self.enter("Second?")
        self.step(("stream", "Ye"))
        self.assertEqual(self.sent(), [])
        self.answered()
        self.assertEqual(self.sent(), ["Second?"])
        self.assertEqual(self.panel._entry.shown, "")

    def settle(self):
        end = time.monotonic() + 3
        while self.panel._anim is not None and time.monotonic() < end:
            self.root.update()
            time.sleep(0.005)

    def test_growing_back_at_once_wins_over_shrinking(self):
        self.panel._animations = True
        self.step(("stream", "I'll look it up."))
        self.step(("activity", ("working", "Searching the web")))
        self.settle()
        tall = self.panel._rect[3]
        self.view = reduce(self.view, ("stream", "I'll look it up. Found"))
        self.panel._cancel_anim()
        self.panel.show(self.view)
        self.panel._rect = (*self.panel._rect[:3], tall)  # its first frame has not moved it yet
        self.panel.show(reduce(self.view, ("activity", ("working", "Reading"))))
        self.settle()
        self.assertEqual(self.panel._rect, self.panel._target_rect)
        self.assertEqual(self.panel._rect[3], tall)

    def test_a_change_while_it_fades_in_leaves_it_solid(self):
        self.panel._animations = True
        rect = self.panel._rect
        self.panel._alpha = 0.2
        self.panel._start_anim("open", rect, rect, 200)
        self.step(("stream", "Some words"))
        self.settle()
        self.assertEqual(self.panel._rect, self.panel._target_rect)
        self.assertEqual(self.panel._alpha, 1.0)

    def test_an_empty_line_between_steps_changes_nothing(self):
        view = reduce(self.view, ("stream", "I'll look it up."))
        view = reduce(view, ("activity", ("working", "Reading")))
        self.assertIs(reduce(view, ("stream", "I'll look it up.\n\n")), view)

    def test_an_edit_waits_for_enter_again(self):
        self.enter("Second")
        self.panel._entry.insert("end", " thought")
        self.root.update()
        self.answered()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.panel._entry.shown, "Second thought")

    def test_an_error_keeps_the_draft(self):
        self.enter("Second?")
        self.step(("failed", "Hermes is offline."))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.panel._entry.shown, "Second?")

    def test_new_words_leave_the_finished_answers_alone(self):
        self.answered()
        for mode in ("compact", "expand"):
            with self.subTest(mode=mode):
                self.step((mode, None))
                self.step(("typed_submit", "Next?"))
                before, answers = self.panel._texts[0][0], len(self.view.conversation.turns)
                answers = answers if mode == "expand" else 1
                self.step(("stream", "Some"))
                self.step(("stream", "Some words"))
                self.assertIs(self.panel._texts[0][0], before)
                self.assertEqual(len(self.panel._texts), answers + 1)
                self.assertEqual(self.panel._texts[-1][0].get("1.0", "end-1c"), "Some words")
                self.answered()
                self.assertFalse(before.winfo_exists())

    def test_a_long_answer_on_its_way_draws_only_what_shows(self):
        words = "word " * 5000
        self.step(("stream", words))
        drawn = self.panel._texts[-1][0]
        self.assertLess(len(drawn.get("1.0", "end")), 5000)
        self.assertGreater(self.panel._display_lines(drawn, ""), self.panel._compact_max_lines())
        self.step(("expand", None))
        self.assertGreater(len(self.panel._texts[-1][0].get("1.0", "end")), 20000)

    LONG = (
        "Here is **one** thing.\n\n- a point\n- " + "words " * 150 + "\n\n```\npip install\nrun\n```\n\n"
        "| Name | Cost |\n|---|---|\n| Rent | 1,200 |\n| Food | some |\n\nMore **bold\nwords** here.\n\n"
        "| Region | " + " | ".join(f"Quarter{n}" for n in range(9)) + " |\n" + "|---" * 10 + "|\n"
        + "| Riyadh |" + " 1,200,000 |" * 9 + "\n| Jeddah |" + " 800,000 |" * 9 + "\n\nThe end."
    )

    @staticmethod
    def drawn(box):
        """The words, looks and blocks of an answer, and how tall it is."""
        def looks(widget):
            keys = ("text", "font", "wraplength", "anchor") if widget.winfo_class() == "Label" else ("bg",)
            place = widget.grid_info() if widget.winfo_manager() == "grid" else {}
            return [
                [str(widget.cget(key)) for key in keys], [str(place.get(key)) for key in ("row", "column")],
                sorted(looks(child) for child in widget.winfo_children()),
            ]

        parts = [(box.get("1.0", "end"), [(tag, *map(str, box.tag_ranges(tag))) for tag in ("strong", "wrap")])]
        return parts, [looks(box.nametowidget(name)) for name in box.window_names()], box.master.winfo_height()

    def test_words_that_come_bit_by_bit_look_like_an_answer_drawn_at_once(self):
        self.answered()
        for mode in ("compact", "expand"):
            with self.subTest(mode=mode):
                self.step((mode, None))
                self.step(("typed_submit", "Next?"))
                self.step(("stream", self.LONG[:10]))
                box = self.panel._texts[-1][0]
                for end in range(40, len(self.LONG) + 40, 40):
                    self.step(("stream", self.LONG[:end]))
                self.assertIs(self.panel._texts[-1][0], box)
                talk = self.view.conversation.after("Next?", AskResult("answer", self.LONG), typed=True)
                self.step(("answered", talk))
                self.assertIs(self.panel._latest_answer_widget, box)
                kept = self.drawn(box)
                other = "expand" if mode == "compact" else "compact"
                self.step((other, None))
                self.step((mode, None))
                self.assertIsNot(self.panel._latest_answer_widget, box)
                self.assertEqual(self.drawn(self.panel._latest_answer_widget), kept)

    def test_an_answer_that_ends_differently_is_corrected(self):
        self.answered()
        self.step(("expand", None))
        for before, after in (
            ("One\n\nTwo\n\nThree", "One"), ("Wrong", "Right\n\nand more"), ("One\n\nTwo", "One\n\n2"),
            ("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |", "| a | b |\n|---|---|\n| 1 | 2 |"),
        ):
            with self.subTest(after=after):
                self.step(("typed_submit", "Next?"))
                self.step(("stream", before))
                self.step(("answered", self.view.conversation.after("Next?", AskResult("answer", after), typed=True)))
                kept = self.drawn(self.panel._latest_answer_widget)
                self.step(("compact", None))
                self.step(("expand", None))
                self.assertEqual(self.drawn(self.panel._latest_answer_widget), kept)

    def test_the_new_question_stays_in_view_while_its_answer_comes(self):
        self.step(("expand", None))
        talk = self.view.conversation.after("First?", AskResult("answer", self.LONG * 4), typed=True)
        self.step(("answered", talk))
        self.step(("typed_submit", "Next?"))
        canvas = self.panel._turn_canvas
        self.step(("stream", self.LONG * 2))
        top = canvas.canvasy(0)
        self.assertGreater(top, 1000)
        self.step(("answered", talk.after("Next?", AskResult("answer", self.LONG * 2), typed=True)))
        self.assertAlmostEqual(self.panel._turn_canvas.canvasy(0), top, delta=2)

    def test_it_goes_after_a_spoken_question(self):
        in_line = [True]
        self.panel.may_ask = lambda: not in_line[0]
        self.enter("Third?")
        self.answered()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.panel._entry.shown, "Third?")
        self.step(("thinking", "Second?"))
        self.answered()
        self.assertEqual(self.sent(), [])
        in_line[0] = False
        self.panel._send_waiting()
        self.assertEqual(self.sent(), ["Third?"])

    def test_only_a_typed_question_has_the_keyboard_sign_while_it_is_answered(self):
        self.step(("thinking", "First?"))  # the same question, now under way
        self.assertTrue(self.view.pending_typed)
        self.answered()
        self.step(("voice_started", None))
        self.step(("thinking", "First?"))
        self.assertFalse(self.view.pending_typed)
        self.step(("stream", "Some words"))
        signs = self.words(self.panel._turns_host).count(self.panel._glyphs["typed"])
        self.assertEqual(signs, 1)  # the first question's

    def words(self, widget):
        found = [widget.cget("text")] if widget.winfo_class() == "Label" else []
        for child in widget.winfo_children():
            found += self.words(child)
        return found

    def test_each_question_stays_with_the_text_it_is_about(self):
        def talk(text):
            return AskConversation.start(SimpleNamespace(text=text, editable=True))

        tides = talk("Tides").after("Explain.", AskResult("answer", "The moon."))
        rent = talk("Rent")
        self.step(("open", tides))
        self.step(("thinking", "And this?"))
        self.step(("about", rent))
        shown = self.words(self.panel._content)
        self.assertEqual(self.panel._quote_label.cget("text"), "Tides")
        self.assertLess(shown.index("Rent"), shown.index("And this?"))
        self.step(("failed", "Hermes is offline."))
        self.step(("typed_submit", "And this?"))  # Retry
        self.assertIs(self.view.about, rent)

        self.step(("answered", rent.after("And this?", AskResult("answer", "Money."))))
        self.assertIsNone(self.view.about)
        self.assertEqual(self.panel._quote_label.cget("text"), "Rent")
        self.step(("expand", None))
        self.assertFalse(self.panel._quote_label.winfo_manager())
        shown = self.words(self.panel._turns_host)
        self.assertEqual([w for w in shown if w in ("Tides", "Rent")], ["Tides", "Rent"])
        self.assertEqual(
            [t[0].get("1.0", "end-1c") for t in self.panel._texts], ["The moon.", "Money."]
        )
        self.step(("open", rent))
        self.assertEqual(self.view.earlier, ())

    def test_a_spoken_question_in_line_shows(self):
        import tkinter as tk

        def hint():
            return [w.cget("text") for w in self.panel._footer.winfo_children()
                    if isinstance(w, tk.Label) and w.cget("text")][-1]

        self.assertEqual(hint(), WAITING_TEXT)
        self.panel.voice_waits = lambda: True
        self.panel.refresh_footer()
        self.assertEqual(hint(), QUEUED_TEXT)
        self.panel.voice_waits = lambda: False
        self.step(("thinking", "Second?"))
        self.assertEqual(hint(), WAITING_TEXT)

    def test_it_waits_until_a_table_is_drawn(self):
        # Drawing a table lets idle work run, which must not redraw the panel under it.
        def send(name, payload):
            self.actions.append((name, payload))
            if name == "typed_submit":
                self.view = reduce(self.view, (name, payload))
                self.panel.show(self.view)

        self.panel._on_action = send
        self.enter("Second?")
        self.step(("expand", None))
        table = "| a | b |\n|---|---|\n| 1 | 2 |"
        talk = self.view.conversation.after("First?", AskResult("answer", table), typed=True)
        self.step(("answered", talk))
        self.root.after(50, self.root.quit)
        self.root.mainloop()
        self.assertEqual(self.sent(), ["Second?"])

    def test_closing_forgets_it(self):
        self.enter("Second?")
        self.step(("close", None))
        self.assertIsNone(self.panel._send_next)


class ScreenChipTests(unittest.TestCase):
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

    def _chip_labels(self, panel, turn):
        import tkinter as tk

        panel._ensure_window()
        parent = tk.Frame(self.root)
        panel._add_turn(parent, turn, 300, None)
        texts = []

        def walk(widget):
            for child in widget.winfo_children():
                try:
                    if child.winfo_class() == "Label":
                        texts.append(child.cget("text"))
                except Exception:
                    pass
                walk(child)

        walk(parent)
        parent.destroy()
        return texts

    def test_chip_shown_for_used_screen_turn(self):
        panel = AskPanel(self.root, lambda name, payload: None, scale=1.0)
        turn = AskTurn("what is this?", "an answer", used_screen=True)
        texts = self._chip_labels(panel, turn)
        self.assertIn("Looked at your screen", texts)

    def test_chip_absent_for_normal_turn(self):
        panel = AskPanel(self.root, lambda name, payload: None, scale=1.0)
        turn = AskTurn("what is this?", "an answer", used_screen=False)
        texts = self._chip_labels(panel, turn)
        self.assertNotIn("Looked at your screen", texts)


class PanelGuardCaptureTests(unittest.TestCase):
    def test_attach_excludes_wrapper_from_capture(self):
        from unittest import mock
        from bridge import ask_panel

        calls = []

        class User32:
            def GetParent(self, hwnd):
                return 500

            def SetWindowDisplayAffinity(self, hwnd, affinity):
                calls.append((hwnd, affinity))
                return 1

            def GetWindowLongPtrW(self, hwnd, index):
                return 0

            def SetWindowLongPtrW(self, hwnd, index, value):
                return 0

        top = SimpleNamespace(winfo_id=lambda: 400)
        with mock.patch.object(ask_panel, "_IS_WINDOWS", True), mock.patch.object(
            ask_panel, "_user32", User32()
        ):
            guard = ask_panel._PanelGuard()
            guard.attach(top)
        self.assertEqual(calls, [(500, 0x11)])
        self.assertEqual(guard.wrapper, 500)


class TableWidthTests(unittest.TestCase):
    def test_many_columns_fit_a_narrow_panel(self):
        cells = [[80] * 7, [120] * 7]
        widths = table_widths(cells, 300, 48)
        self.assertLessEqual(sum(widths), 300)
        self.assertEqual(table_widths([[10, 200], [10, 40]], 400, 48), [11, 389])


class ScopeLabelTests(unittest.TestCase):
    def test_default_scope_label_is_none(self):
        self.assertIsNone(PanelView().scope_label)

    def test_scope_sets_and_preserves_label(self):
        view = reduce(PanelView(), ("scope", "Acme Cloud"))
        self.assertEqual(view.scope_label, "Acme Cloud")
        for event in (
            "open",
            "thinking",
            "answered",
            "expand",
            "compact",
        ):
            view = reduce(view, event)
            self.assertEqual(view.scope_label, "Acme Cloud", event)
        cleared = reduce(view, "close")
        self.assertIsNone(cleared.scope_label)

    def test_scope_strips_and_clears_empty(self):
        view = reduce(PanelView(), ("scope", "  Acme Cloud  "))
        self.assertEqual(view.scope_label, "Acme Cloud")
        blank = reduce(view, ("scope", "   "))
        self.assertIsNone(blank.scope_label)
        none_value = reduce(view, ("scope", None))
        self.assertIsNone(none_value.scope_label)

    def test_scope_does_not_change_mode(self):
        view = PanelView(mode="expanded")
        updated = reduce(view, ("scope", "Acme Cloud"))
        self.assertEqual(updated.mode, "expanded")


class ScopeRenderTests(unittest.TestCase):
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

    def _render(self, view):
        panel = AskPanel(self.root, lambda name, payload: None, scale=1.0)
        panel._ensure_window()
        panel._build(view)
        return panel

    def test_renders_with_scope_label(self):
        conversation = make_conversation()
        view = PanelView(
            mode="compact", conversation=conversation, scope_label="Acme Cloud"
        )
        panel = self._render(view)
        self.assertIsNotNone(panel._scope_label)
        self.assertEqual(panel._scope_label.cget("text"), "Acme Cloud")

    def test_renders_without_scope_label(self):
        conversation = make_conversation()
        view = PanelView(mode="compact", conversation=conversation)
        panel = self._render(view)
        self.assertIsNotNone(panel._scope_label)
        self.assertEqual(panel._scope_label.cget("text"), "")

    def test_corner_pictures_are_drawn_once(self):
        panel = self._render(PanelView(mode="compact", conversation=make_conversation()))
        first = panel._rounded_photo(20, 20, 4, "#ffffff")
        count = len(panel._photos)
        self.assertIs(panel._rounded_photo(20, 20, 4, "#ffffff"), first)
        self.assertEqual(len(panel._photos), count)

    def test_says_when_hermes_waits_for_an_ok(self):
        view = reduce(PanelView(mode="compact", conversation=make_conversation()), ("thinking", "go"))
        self.assertEqual(reduce(view, ("activity", "waiting")).activity, "waiting")
        for state, text in ACTIVITY_TEXT.items():
            with self.subTest(state):
                panel = self._render(reduce(view, ("activity", state)))
                self.assertIn(text, labels(panel._top))

    def test_names_the_step_on_one_line_and_says_how_long(self):
        view = reduce(PanelView(mode="compact", conversation=make_conversation()), ("thinking", "go"))
        view = reduce(view, ("activity", ("working", "Searching the web: night train")))
        self.assertIs(reduce(view, ("activity", "working")), view)  # between two steps
        panel = self._render(view)
        self.assertIn("Searching the web: night train", labels(panel._top))
        height = panel._top.winfo_reqheight()
        panel.show(reduce(view, ("activity", ("working", "Searching the web: " + "very long " * 30))))
        shown = panel._step_label[0]
        self.assertTrue(shown.cget("text").endswith("\u2026"))
        panel._top.update_idletasks()
        self.assertEqual(panel._top.winfo_reqheight(), height)
        panel._busy_since -= 130
        panel._show_step()
        self.assertTrue(shown.cget("text").endswith("\u2026 \u00b7 2 min"))
        self.assertEqual(reduce(view, ("stream", "The")).activity, None)
        panel.show(reduce(view, ("answered", make_conversation())))
        self.assertIsNone(panel._busy_since)

    def test_long_scope_label_is_truncated(self):
        conversation = make_conversation()
        long_label = "A" * 40
        view = PanelView(
            mode="compact", conversation=conversation, scope_label=long_label
        )
        panel = self._render(view)
        shown = panel._scope_label.cget("text")
        self.assertLessEqual(len(shown), 24)
        self.assertTrue(shown.endswith("\u2026"))


if __name__ == "__main__":
    unittest.main()
