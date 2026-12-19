"""Regression tests derived from the 2026-12-19 Passport QA handoff scenarios.

Uses synthetic disposable inputs (BLUE/GREEN tabs, 360k/60k bill split,
15% of 800,000 = 120,000, schedule draft, racket search, stop/reset) so no
private trial transcripts are stored in the repository.

They cover routing, copying and carrying on a task (bridge/direct.py and
bridge/task_controller.py).
"""

from __future__ import annotations

import datetime
import unittest

from bridge.ask import AskResult
from bridge.direct import DirectPipeline
from bridge.selection import SelectionSnapshot
from bridge.task_controller import TaskController
from bridge.task_session import TaskOutput, TaskUpdate


class _FakeClipboard:
    def __init__(self):
        self.values = []

    def set_text(self, text):
        self.values.append(text)


class _FakeDecoder:
    def reset(self):
        pass

    def decode(self, frame):
        return b"\x00\x00" * 160


class _FakeTranscriber:
    def __init__(self, texts):
        self._texts = list(texts)

    def transcribe(self, _path):
        return self._texts.pop(0)


class _FakePaster:
    def paste(self, _text):
        pass


class _FakeFocus:
    def current(self):
        return 1


class _FakeAsker:
    def __init__(self, replies):
        self._replies = list(replies)
        self.requests = []

    def ask(self, payload, on_progress=None):
        self.requests.append(payload)
        reply = self._replies.pop(0)
        return reply(payload) if callable(reply) else reply


class _FakePanel:
    def __init__(self):
        self.views = []
        self.shown = False
        self.on_allow = None
        self.on_deny = None
        self.on_stop = None
        self.on_close = None
        self.on_continue = None
        self.on_open = None

    def show(self, view, _work_area, origin=None):
        self.shown = True
        self.views.append(view)

    def update(self, view):
        self.views.append(view)

    def hide(self):
        self.shown = False


class _FakeRunner:
    def __init__(self, goal, *, background, on_update, **_kwargs):
        self.goal = goal
        self.background = background
        self.on_update = on_update
        self.started = False
        self.stopped = False
        self.notes = []
        self.accepts_notes = True

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        self.on_update(TaskUpdate("stopped", "Nothing else will run.", ()))

    def add_note(self, text):
        if not self.accepts_notes or self.stopped:
            return False
        self.notes.append(text)
        return True


CHROME_USER_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=s1 ui_tree_revision=1\n"
    'element_token for row [N] = s1:N (row [1] is "s1:1")\n'
    "\n"
    '- Window "Inbox - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '        - [71] Button "Reload" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="mail.example.com" actions=[set_value]]\n'
    '        - [10] Document "Inbox" [value="https://mail.example.com" actions=[set_value,scroll]]\n'
    '            - [51] Edit "Search" [actions=[set_value]]\n'
    '                - [91] TabItem "Inbox" [selected=true actions=[select]]\n'
    '                - [92] TabItem "Draft" [selected=false actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)

CHROME_TASK_TAB_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=s2 ui_tree_revision=2\n"
    'element_token for row [N] = s2:N (row [1] is "s2:1")\n'
    "\n"
    '- Window "HEAD Speed Pro Search - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '        - [71] Button "Reload" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="example.com/search" actions=[set_value]]\n'
    '        - [10] Document "HEAD Speed Pro Search" [value="https://example.com/search" actions=[set_value,scroll]]\n'
    '            - [51] Hyperlink "Used HEAD Speed Pro Listing 1" [actions=[invoke]]\n'
    '                - [91] TabItem "Inbox" [selected=false actions=[select]]\n'
    '                - [92] TabItem "Draft" [selected=false actions=[select]]\n'
    '                - [95] TabItem "HEAD Speed Pro Search" [selected=true actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)

CHROME_BACK_ON_USER_TAB_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=s3 ui_tree_revision=3\n"
    'element_token for row [N] = s3:N (row [1] is "s3:1")\n'
    "\n"
    '- Window "Inbox - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="mail.example.com" actions=[set_value]]\n'
    '        - [10] Document "Inbox" [value="https://mail.example.com" actions=[set_value,scroll]]\n'
    '                - [91] TabItem "Inbox" [selected=true actions=[select]]\n'
    '                - [92] TabItem "Draft" [selected=false actions=[select]]\n'
    '                - [95] TabItem "HEAD Speed Pro Search" [selected=false actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)


class RoutingContinuityAndCopyRegressionTests(unittest.TestCase):
    """P1 regressions for direct copy routing, Ask->Task context transfer, and multi-turn task continuity."""

    def _make_pipeline(self, asker, clipboard):
        events = []
        tasks = []

        class _ConvoHook:
            def __call__(self, _convo, _result=None):
                pass

            def on_task(self, goal, background):
                tasks.append((goal, background))

            def on_ask_state(self, _state, _question=None):
                pass

            def on_companion_event(self, _name, _data=None):
                pass

        pipeline = DirectPipeline(
            _FakeDecoder(),
            _FakeTranscriber([]),
            _FakePaster(),
            _FakeFocus(),
            on_status=lambda name, num: events.append((name, num)),
            asker=asker,
            on_conversation=_ConvoHook(),
            task_enabled=lambda: True,
            companion=True,
            screen_enabled=lambda: False,
            clipboard=clipboard,
        )
        return pipeline, events, tasks

    def test_c1_c2_c3_direct_copy_and_translation_preserve_conversation_without_task(self):
        clipboard = _FakeClipboard()
        asker = _FakeAsker(
            [
                AskResult("answer", "120,000. Fifteen percent of 800,000 is 0.15 × 800,000 = 120,000."),
                AskResult("answer", "seratus dua puluh ribu"),
            ]
        )
        pipeline, events, tasks = self._make_pipeline(asker, clipboard)
        try:
            # C1: Direct answer (no computer use).
            empty = SelectionSnapshot(text="", editable=False)
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",), 1, empty, None, typed_text="What is 15 percent of 800,000? Just answer me here."
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(tasks, [])
            self.assertIsNotNone(pipeline.conversation)

            # C2: Copy only the numerical answer — must copy directly, NOT start a desktop task!
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",),
                    2,
                    empty,
                    None,
                    typed_text="Copy only the numerical answer to my clipboard. Don't open or edit any applications.",
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(tasks, [])
            self.assertEqual(clipboard.values, ["120,000"])
            # Conversation must stay alive for C3!
            self.assertIsNotNone(pipeline.conversation)
            self.assertEqual(len(pipeline.conversation.turns), 2)

            # C3: Translate previous answer into Indonesian words and copy.
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",),
                    3,
                    empty,
                    None,
                    typed_text="Translate the previous answer into Indonesian words and copy.",
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(tasks, [])
            self.assertEqual(clipboard.values[-1], "seratus dua puluh ribu")
            # Asker must have received C1 in history.
            self.assertTrue(
                any("120,000" in turn["answer"] for turn in asker.requests[-1]["history"])
            )
        finally:
            pipeline.close()

    def test_copy_it_to_clipboard_copies_latest_answer_without_task(self):
        clipboard = _FakeClipboard()
        asker = _FakeAsker([AskResult("answer", "Fifteen percent of 800,000 is 120,000.")])
        pipeline, _events, tasks = self._make_pipeline(asker, clipboard)
        try:
            empty = SelectionSnapshot(text="", editable=False)
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",), 1, empty, None, typed_text="What is 15 percent of 800,000?"
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",), 2, empty, None, typed_text="Good. Copies it to my clipboard."
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(tasks, [])
            self.assertEqual(clipboard.values, ["Fifteen percent of 800,000 is 120,000."])
        finally:
            pipeline.close()

    def test_ask_to_task_handoff_carries_previous_ask_answer_context(self):
        clipboard = _FakeClipboard()
        asker = _FakeAsker(
            [
                AskResult("answer", "420,000 rupees ÷ 3 = **140,000 rupees each**."),
                AskResult("task", "Put that breakdown in a new Notepad tab.", background=False),
            ]
        )
        pipeline, _events, tasks = self._make_pipeline(asker, clipboard)
        try:
            empty = SelectionSnapshot(text="", editable=False)
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",), 1, empty, None, typed_text="Split 420,000 among 3 players."
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertTrue(
                pipeline.submit_edit(
                    (b"f",), 2, empty, None, typed_text="Put that in Notepad."
                )
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(tasks), 1)
            goal, _bg = tasks[0]
            self.assertIn("140,000", goal)
        finally:
            pipeline.close()

    def test_test8_three_turn_task_chain_preserves_original_goal_and_skips_bare_done(self):
        runners = []
        panel = _FakePanel()

        def factory(goal, **kwargs):
            runner = _FakeRunner(goal, **kwargs)
            runners.append(runner)
            return runner

        controller = TaskController(
            None,
            1.0,
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
        )
        controller.start(
            "Find two used HEAD Speed Pro rackets in Indonesia under 2 million rupiah and put links in Notepad.",
            False,
        )
        runners[0].on_update(TaskUpdate("partial", "Couldn't confirm the task finished", ()))

        controller.add_note("Okay. Put your findings in Notepad.")
        runners[1].on_update(TaskUpdate("done", "Done", ()))

        controller.add_note("Put it in Notepad. You didn't do it.")
        self.assertEqual(len(runners), 3)
        self.assertIn("HEAD Speed Pro", runners[2].goal)
        self.assertNotIn("It ended with: Done\n", runners[2].goal + "\n")

    def test_task_controller_carries_target_output_identity_into_followup(self):
        runners = []
        panel = _FakePanel()

        def factory(goal, **kwargs):
            runner = _FakeRunner(goal, **kwargs)
            runners.append(runner)
            return runner

        controller = TaskController(
            None,
            1.0,
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
        )
        controller.start("Put tennis and dinner in a new Notepad tab.", False)
        runners[0].on_update(
            TaskUpdate(
                "done",
                "Put both events in Notepad.",
                (),
                output=TaskOutput("file", r"C:\Users\Demo\Documents\schedule.txt", "Open file"),
            )
        )
        controller.add_note("Move dinner 45 minutes earlier in the same note.")
        self.assertIn(r"C:\Users\Demo\Documents\schedule.txt", runners[1].goal)

    def test_test10_11_explicit_stop_isolates_next_task_from_stopped_goal(self):
        runners = []
        panel = _FakePanel()

        def factory(goal, **kwargs):
            runner = _FakeRunner(goal, **kwargs)
            runners.append(runner)
            return runner

        controller = TaskController(
            None,
            1.0,
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
        )
        controller.start("Write a detailed ten-item packing list for a weekend tennis trip.", False)
        panel.on_stop()
        self.assertTrue(runners[0].stopped)

        controller.start("Open Calculator.", False)
        self.assertEqual(runners[1].goal, "Open Calculator.")
        self.assertNotIn("packing list", runners[1].goal)

    def test_kuyy_relative_date_goal_anchors_local_calendar_date(self):
        runners = []
        panel = _FakePanel()

        def factory(goal, **kwargs):
            runner = _FakeRunner(goal, **kwargs)
            runners.append(runner)
            return runner

        controller = TaskController(
            None,
            1.0,
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
            now=lambda: datetime.datetime(2026, 12, 19, 17, 8, 34),
        )
        controller.start(
            "Find me one game on the open page for tomorrow, 8 p.m. to 10 p.m.",
            False,
        )
        self.assertIn("2026", runners[0].goal)
        self.assertIn("December 20, 2026", runners[0].goal)
        self.assertIn("Sunday", runners[0].goal)


if __name__ == "__main__":
    unittest.main()
