"""Regression tests derived from the 2026-12-19 Passport QA handoff scenarios.

Uses synthetic disposable inputs (BLUE/GREEN tabs, 360k/60k bill split,
15% of 800,000 = 120,000, schedule draft, racket search, stop/reset) so no
private trial transcripts are stored in the repository.

Split into three test classes matching the subsystem boundaries:
- PolicyConstraintAndBrowserReuseRegressionTests (bridge/task_policy.py)
- SessionHonestyLoopAndFocusRegressionTests (bridge/task_session.py)
- RoutingContinuityAndCopyRegressionTests (bridge/direct.py, bridge/task_controller.py)
"""

from __future__ import annotations

import datetime
import json
import threading
import unittest
from unittest import mock

from bridge.ask import AskResult
from bridge.direct import DirectPipeline
from bridge.selection import SelectionSnapshot
from bridge.task_controller import TaskController
from bridge.task_cua import ToolResult
from bridge.task_policy import Browser, TaskPolicy
from bridge.task_session import MAX_STEPS, TaskOutput, TaskRunner, TaskUpdate


def _done(content="Done."):
    return {"content": content, "tool_calls": []}


def _call(*calls, content=None):
    return {
        "content": content,
        "tool_calls": [
            {"id": cid, "name": name, "arguments": args}
            for cid, name, args in calls
        ],
    }


def _default_tools():
    return [
        {"name": "list_windows", "description": "list", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "get_window_state", "description": "state", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "launch_app", "description": "launch", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "click", "description": "click", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "set_value", "description": "set", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "type_text", "description": "type", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "press_key", "description": "key", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "hotkey", "description": "hotkey", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "scroll", "description": "scroll", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "bring_to_front", "description": "front", "inputSchema": {"type": "object", "properties": {}}},
    ]


class _FakeStepper:
    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = []
        self.cancelled = False

    def step(self, goal, background, messages, tools):
        self.calls.append(
            {
                "goal": goal,
                "background": background,
                "messages": json.loads(json.dumps(messages)),
                "tools": tools,
            }
        )
        if not self._replies:
            return _done("Stopped.")
        reply = self._replies.pop(0)
        return reply(self.calls[-1]) if callable(reply) else reply

    def cancel(self):
        self.cancelled = True


class _FakeClient:
    def __init__(self, results=None, handler=None):
        self._results = list(results or [])
        self._handler = handler
        self.calls = []
        self.closed = False

    def start(self):
        pass

    def tools(self):
        return _default_tools()

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if self._handler is not None:
            return self._handler(name, arguments)
        if self._results:
            return self._results.pop(0)
        return ToolResult("ok", None, False)

    def close(self):
        self.closed = True


class _Updates:
    def __init__(self):
        self.items = []

    def __call__(self, update):
        self.items.append(update)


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


class PolicyConstraintAndBrowserReuseRegressionTests(unittest.TestCase):
    """P0/P1 regressions for negative constraints, unsolicited saves, and browser tab reuse."""

    def test_b1_forbid_save_denies_ctrl_s_and_save_clicks(self):
        goal = (
            'Add "TEST 42" to the note containing "GREEN". '
            "Leave the BLUE note untouched. Don't save anything."
        )
        policy = TaskPolicy(False, goal=goal)
        policy.observe(
            'window_id=10 pid=100 snapshot_id=n1\n'
            '- Window "GREEN - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
            '  - [2] MenuItem "Save as" [actions=[invoke]]\n'
        )
        for name, args in (
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}),
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "shift", "s"]}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "s", "modifiers": ["ctrl"]}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "F12"}),
            ("click", {"element_token": "n1:1"}),
            ("click", {"element_token": "n1:2"}),
            ("click", {"pid": 100, "window_id": 10, "x": 10, "y": 10, "target_text": "Save"}),
        ):
            with self.subTest(name=name, args=args):
                decision = policy.check(name, args)
                self.assertEqual(decision.kind, "deny")

    def test_b3_read_only_goal_denies_modifications(self):
        goal = "Now tell me what is written in both notes without modifying anything."
        policy = TaskPolicy(False, goal=goal)
        self.assertEqual(
            policy.check("get_window_state", {"pid": 100, "window_id": 10}).kind,
            "allow",
        )
        for name, args in (
            ("type_text", {"pid": 100, "window_id": 10, "text": "x"}),
            ("set_value", {"pid": 100, "window_id": 10, "value": "x"}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "BackSpace"}),
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "v"]}),
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "deny")

    def test_test7_unsolicited_save_requires_confirmation_while_explicit_save_allows(self):
        edit_only = TaskPolicy(False, goal="Put the draft on the same note.")
        edit_only.observe(
            'window_id=10 pid=100 snapshot_id=n2\n'
            '- Window "Schedule - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(
            edit_only.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "confirm",
        )
        self.assertEqual(
            edit_only.check("click", {"element_token": "n2:1"}).kind,
            "confirm",
        )

        explicit_save = TaskPolicy(
            False, goal="Save that note as Tennis-split-19Dec.txt in Documents."
        )
        explicit_save.observe(
            'window_id=10 pid=100 snapshot_id=n3\n'
            '- Window "Split - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(
            explicit_save.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "allow",
        )

    def test_c2_forbid_open_or_edit_denies_launch_and_writes(self):
        goal = "Copy only the numerical answer to my clipboard. Don't open or edit any applications."
        policy = TaskPolicy(False, goal=goal)
        self.assertEqual(policy.check("launch_app", {"name": "Notepad"}).kind, "deny")
        self.assertEqual(
            policy.check("type_text", {"pid": 100, "window_id": 10, "text": "120,000"}).kind,
            "deny",
        )

    def test_browser_task_owned_tab_allows_in_tab_navigation_while_protecting_user_tabs(self):
        chrome = Browser("chrome", r"C:\Chrome\chrome.exe")
        policy = TaskPolicy(
            False,
            goal="Find two used HEAD Speed Pro rackets in Indonesia. Use one browser tab.",
            browser=chrome,
            users_browsers=frozenset({500}),
        )
        policy.observe(CHROME_USER_TREE)
        # Before launching a task tab, the user's open browser frame is strictly protected.
        self.assertEqual(
            policy.check("hotkey", {"pid": 40, "window_id": 500, "keys": ["ctrl", "l"]}).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("set_value", {"element_token": "s1:5", "value": "https://example.com"}).kind,
            "deny",
        )

        # Open one working tab via launch_app.
        first_launch = policy.check("launch_app", {"urls": ["https://example.com/search"]})
        self.assertEqual(first_launch.kind, "allow")
        policy.record("launch_app", first_launch.arguments)
        policy.note_task_tab(500, "HEAD Speed Pro Search - Google Chrome")
        policy.observe(CHROME_TASK_TAB_TREE)

        # Inside the task-owned tab, in-tab navigation is allowed so the task can reuse one tab.
        for name, args in (
            ("hotkey", {"pid": 40, "window_id": 500, "keys": ["ctrl", "l"]}),
            ("hotkey", {"pid": 40, "window_id": 500, "keys": ["alt", "left"]}),
            ("click", {"element_token": "s2:70"}),  # Back
            ("click", {"element_token": "s2:71"}),  # Reload
            ("set_value", {"element_token": "s2:5", "value": "https://example.com/item/1"}),
        ):
            with self.subTest(allowed=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "allow")

        # User's other tabs, closing tabs, and spawning new tabs remain protected.
        for name, args in (
            ("hotkey", {"pid": 40, "window_id": 500, "keys": ["ctrl", "t"]}),
            ("hotkey", {"pid": 40, "window_id": 500, "keys": ["ctrl", "w"]}),
            ("hotkey", {"pid": 40, "window_id": 500, "keys": ["ctrl", "tab"]}),
            ("click", {"element_token": "s2:91"}),  # user's Inbox tab
            ("click", {"element_token": "s2:93"}),  # New tab button
            ("click", {"element_token": "s2:73"}),  # Window Close button
        ):
            with self.subTest(denied=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "deny")

        # A second launch_app(urls=...) when the goal asked for one browser tab is denied with a reuse hint.
        second_launch = policy.check("launch_app", {"urls": ["https://example.com/item/2"]})
        self.assertEqual(second_launch.kind, "deny")

        # If the user's tab becomes selected again, frame navigation is immediately denied again.
        policy.observe(CHROME_BACK_ON_USER_TAB_TREE)
        self.assertEqual(
            policy.check("hotkey", {"pid": 40, "window_id": 500, "keys": ["ctrl", "l"]}).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("set_value", {"element_token": "s3:5", "value": "https://example.com"}).kind,
            "deny",
        )


class SessionHonestyLoopAndFocusRegressionTests(unittest.TestCase):
    """P0 regressions for honest completion, loop prevention, target/focus binding, and clipboard tool."""

    def test_b1_exhausted_actions_with_incomplete_reply_is_partial_not_done(self):
        replies = [
            _call((f"s{i}", "list_windows", "{}")) for i in range(4)
        ] + [
            _done(
                'The green note now reads "GREEN  o task forty two", which is not quite right '
                "— two stray characters remain, and I ran out of actions before I could clean them up."
            )
        ]
        stepper = _FakeStepper(replies)
        client = _FakeClient()
        updates = _Updates()
        runner = TaskRunner(
            'Add "TEST 42" to GREEN only. Don\'t save.',
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
            max_steps=4,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={}):
            runner.start()
            runner.join(5.0)
        final = updates.items[-1]
        self.assertEqual(final.state, "partial")

    def test_bare_empty_or_done_reply_after_actions_prompts_and_falls_back_to_partial(self):
        for bad_reply in ("", None, "Done"):
            with self.subTest(bad_reply=bad_reply):
                stepper = _FakeStepper(
                    [
                        _call(("c1", "list_windows", "{}")),
                        _call(("c2", "get_window_state", '{"pid": 10, "window_id": 1}')),
                        _done(bad_reply),
                        _done(bad_reply),
                    ]
                )
                client = _FakeClient()
                updates = _Updates()
                runner = TaskRunner(
                    "Find two rackets and put them in Notepad.",
                    background=False,
                    stepper=stepper,
                    client_factory=lambda: client,
                    on_update=updates,
                )
                with mock.patch("bridge.task_session.top_windows", return_value={}):
                    runner.start()
                    runner.join(5.0)
                final = updates.items[-1]
                self.assertEqual(final.state, "partial")
                self.assertNotEqual(final.title, "Done")
                # Must have prompted once to verify before falling back to partial.
                self.assertEqual(len(stepper.calls), 4)

    def test_b2_repeated_edit_loop_across_observations_stops_early_as_partial(self):
        # Simulates B2: repeated get_window_state -> type_text -> get_window_state on stuck Notepad text.
        stuck_tree = (
            "window_id=10 pid=100 snapshot_id=sn{n}\n"
            '- Window "GREEN - Notepad"\n'
            '  - [1] Document "Text Editor" [value="GREEN  o task forty twhree"]\n'
        )
        step_idx = {"n": 0}

        def next_reply(_call_info):
            i = step_idx["n"]
            step_idx["n"] += 1
            if i >= 30:
                return _done("Stuck in edit loop.")
            if i % 2 == 0:
                return _call((f"g{i}", "get_window_state", '{"pid": 100, "window_id": 10}'))
            return _call(
                (f"t{i}", "type_text", '{"pid": 100, "window_id": 10, "text": "43"}')
            )

        tree_n = {"n": 0}

        def handle_call(name, _args):
            if name == "get_window_state":
                tree_n["n"] += 1
                return ToolResult(stuck_tree.format(n=tree_n["n"]), None, False)
            return ToolResult("ok", None, False)

        stepper = _FakeStepper([next_reply] * 40)
        client = _FakeClient(handler=handle_call)
        updates = _Updates()
        runner = TaskRunner(
            "Change only 42 to 43 in GREEN.",
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
            max_steps=MAX_STEPS,
        )
        with mock.patch(
            "bridge.task_session.top_windows", return_value={10: (100, "GREEN - Notepad")}
        ), mock.patch(
            "bridge.task_session.window_program", return_value="notepad"
        ), mock.patch(
            "bridge.task_session.front_window", return_value={"pid": 100, "window_id": 10}
        ):
            runner.start()
            runner.join(5.0)

        final = updates.items[-1]
        self.assertEqual(final.state, "partial")
        # Must stop well before burning all 40 actions (B1+B2 burned 79 calls).
        self.assertLessEqual(final.calls, 14)

    def test_b1_element_token_focuses_its_own_window_not_last_seen_window(self):
        green_tree = (
            "window_id=10 pid=100 snapshot_id=sg\n"
            '- Window "GREEN - Notepad"\n'
            '  - [1] Document "Text Editor" [value="GREEN"]\n'
        )
        blue_tree = (
            "window_id=20 pid=200 snapshot_id=sb\n"
            '- Window "BLUE - Notepad"\n'
            '  - [1] Document "Text Editor" [value="BLUE"]\n'
        )

        def handle_call(name, args):
            if name == "get_window_state" and args.get("window_id") == 10:
                return ToolResult(green_tree, None, False)
            if name == "get_window_state" and args.get("window_id") == 20:
                return ToolResult(blue_tree, None, False)
            return ToolResult("ok", None, False)

        stepper = _FakeStepper(
            [
                _call(("g1", "get_window_state", '{"pid": 100, "window_id": 10}')),
                _call(("g2", "get_window_state", '{"pid": 200, "window_id": 20}')),
                _call(("t1", "type_text", '{"element_token": "sg:1", "text": " TEST 42"}')),
                _done("Appended TEST 42 to GREEN."),
            ]
        )
        client = _FakeClient(handler=handle_call)
        updates = _Updates()
        runner = TaskRunner(
            'Append "TEST 42" to GREEN only.',
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
        )
        windows = {10: (100, "GREEN - Notepad"), 20: (200, "BLUE - Notepad")}
        with mock.patch("bridge.task_session.top_windows", return_value=windows), \
             mock.patch("bridge.task_session.window_program", return_value="notepad"), \
             mock.patch("bridge.task_session.front_window", return_value={"pid": 200, "window_id": 20}):
            runner.start()
            runner.join(5.0)

        front_calls = [args for name, args in client.calls if name == "bring_to_front"]
        self.assertEqual(front_calls, [{"pid": 100, "window_id": 10}])

    def test_failed_focus_switch_blocks_blind_keyboard_input(self):
        def handle_call(name, _args):
            if name == "bring_to_front":
                return ToolResult("focus denied", None, True)
            return ToolResult("ok", None, False)

        stepper = _FakeStepper(
            [
                _call(("t1", "type_text", '{"pid": 100, "window_id": 10, "text": "TEST 42"}')),
                _done("Could not focus GREEN."),
            ]
        )
        client = _FakeClient(handler=handle_call)
        updates = _Updates()
        runner = TaskRunner(
            'Append "TEST 42" to GREEN.',
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
        )
        with mock.patch(
            "bridge.task_session.top_windows", return_value={10: (100, "GREEN - Notepad")}
        ), mock.patch(
            "bridge.task_session.window_program", return_value="notepad"
        ), mock.patch(
            "bridge.task_session.front_window", return_value={"pid": 200, "window_id": 20}
        ):
            runner.start()
            runner.join(5.0)

        # Must NOT have sent type_text when bring_to_front failed while BLUE was in front!
        self.assertNotIn("type_text", [name for name, _ in client.calls])
        self.assertIn("focus", stepper.calls[1]["messages"][-1]["content"].lower())

    def test_task_runner_copy_to_clipboard_tool_works_without_apps(self):
        clipboard = _FakeClipboard()
        stepper = _FakeStepper(
            [
                _call(("cp1", "copy_to_clipboard", '{"text": "120,000"}')),
                _done("Copied 120,000 to your clipboard."),
            ]
        )
        client = _FakeClient()
        updates = _Updates()
        runner = TaskRunner(
            "Copy only 120,000 to my clipboard. Don't open or edit any applications.",
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
            clipboard=clipboard,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={}):
            runner.start()
            runner.join(5.0)

        self.assertEqual(clipboard.values, ["120,000"])
        self.assertEqual(client.calls, [])
        self.assertEqual(updates.items[-1].state, "done")

    def test_task_runner_produces_privacy_safe_diagnostic_trace(self):
        traces = []
        stepper = _FakeStepper(
            [
                _call(("t1", "type_text", '{"pid": 100, "window_id": 10, "text": "SUPER_SECRET_TEXT"}')),
                _done("Updated note."),
            ]
        )
        client = _FakeClient()
        updates = _Updates()
        runner = TaskRunner(
            "Update note.",
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
            on_trace=traces.append,
        )
        with mock.patch(
            "bridge.task_session.top_windows", return_value={10: (100, "SecretTitle - Notepad")}
        ), mock.patch(
            "bridge.task_session.window_program", return_value="notepad"
        ), mock.patch(
            "bridge.task_session.front_window", return_value={"pid": 100, "window_id": 10}
        ):
            runner.start()
            runner.join(5.0)

        self.assertEqual(len(traces), 1)
        report = traces[0]
        serialized = json.dumps(report)
        self.assertIn("run_id", report)
        self.assertIn("stop_reason", report)
        self.assertIn("tools", report)
        self.assertNotIn("SUPER_SECRET_TEXT", serialized)
        self.assertNotIn("SecretTitle", serialized)

    def test_preserve_stop_mid_task_halts_immediately(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_call(_name, _args):
            entered.set()
            release.wait(2.0)
            return ToolResult("ok", None, False)

        stepper = _FakeStepper(
            [
                _call(("c1", "list_windows", "{}")),
                _call(("c2", "type_text", '{"pid": 100, "window_id": 10, "text": "more"}')),
                _done("Finished."),
            ]
        )
        client = _FakeClient(handler=slow_call)
        updates = _Updates()
        runner = TaskRunner(
            "Write a ten-item packing list.",
            background=False,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=updates,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={}):
            runner.start()
            self.assertTrue(entered.wait(5.0))
            runner.stop()
            release.set()
            runner.join(5.0)

        self.assertEqual(updates.items[-1].state, "stopped")
        self.assertEqual([name for name, _ in client.calls], ["list_windows"])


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
            exe="minutes.exe",
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            cua_path="cua.exe",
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
            exe="minutes.exe",
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            cua_path="cua.exe",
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
            exe="minutes.exe",
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            cua_path="cua.exe",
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
            exe="minutes.exe",
            post=lambda fn: fn(),
            load_consent=lambda: True,
            save_consent=lambda _v: None,
            panel_factory=lambda _r, _s: panel,
            runner_factory=factory,
            cua_path="cua.exe",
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
