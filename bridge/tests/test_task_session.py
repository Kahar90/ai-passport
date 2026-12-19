import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import base64
import copy
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import FrozenInstanceError
from unittest import mock

from PIL import Image

from bridge.direct import EditError
from bridge.task_cua import CuaError, ToolResult
from bridge.task_policy import DUPLICATE_REASON
from bridge.task_session import (
    ANSWER_TEXT,
    APPROVED_TEXT,
    ASK_USER,
    CONTINUE_TEXT,
    NOTE_SKIP_TEXT,
    NOTE_TEXT,
    DECLINED_TEXT,
    MAX_FALLBACK_IMAGE_BYTES,
    MAX_STEPS,
    MAX_TOOL_TEXT_CHARS,
    OLDER_SCREENSHOT_TEXT,
    TASK_STEP_TIMEOUT,
    TITLE_UNEXPECTED,
    MinutesTaskStepper,
    TaskOutput,
    TaskRunner,
    TaskUpdate,
    saved_file,
    written_window,
    _compact_tree,
    _prepare_image,
)


class FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False
        self.error = None

    def write(self, chunk):
        if self.error is not None:
            raise self.error
        self.data += chunk

    def close(self):
        self.closed = True


class FakeStdout:
    def __init__(self, data=b""):
        self._stream = io.BytesIO(data)

    def read(self, size=-1):
        return self._stream.read(size)


class FakeProcess:
    def __init__(self, stdout=b"", returncode=0, wait_exc=None, write_error=None):
        self.stdin = FakeStdin()
        if write_error is not None:
            self.stdin.error = write_error
        self.stdout = FakeStdout(stdout)
        self.returncode = returncode
        self.wait_exc = wait_exc
        self.killed = False
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_exc is not None:
            exc = self.wait_exc
            self.wait_exc = None
            raise exc
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePopen:
    def __init__(self, process=None, launch_exc=None):
        self.process = process
        self.launch_exc = launch_exc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.launch_exc is not None:
            raise self.launch_exc
        return self.process


def tool_def(name):
    return {
        "name": name,
        "description": name,
        "inputSchema": {"type": "object", "properties": {}},
    }


DEFAULT_TOOLS = [
    tool_def(name)
    for name in (
        "list_apps",
        "list_windows",
        "get_window_state",
        "launch_app",
        "click",
        "double_click",
        "right_click",
        "set_value",
        "type_text",
        "press_key",
        "hotkey",
        "scroll",
        "bring_to_front",
        "run_script",
    )
]


class MinutesTaskStepperTests(unittest.TestCase):
    def make(self, stdout=b"", **process_kwargs):
        process = FakeProcess(stdout=stdout, **process_kwargs)
        fake = FakePopen(process)
        stepper = MinutesTaskStepper("C:/Apps/Minutes.exe", popen=fake)
        return fake, process, stepper

    def test_step_sends_payload_and_returns_parsed_reply(self):
        reply = {
            "content": "Let me look.",
            "tool_calls": [
                {"id": "c1", "name": "list_windows", "arguments": "{}"},
                {
                    "id": "c2",
                    "name": "get_window_state",
                    "arguments": '{"window_id": 3}',
                },
            ],
        }
        fake, process, stepper = self.make(
            stdout=json.dumps(reply, ensure_ascii=False).encode("utf-8")
        )
        messages = [
            {"role": "assistant", "content": "Buka ✓"},
            {"role": "user", "content": "日本語"},
        ]
        tools = [tool_def("list_windows")]
        result = stepper.step("Open Notepad ✓", True, messages, tools)
        self.assertEqual(result, reply)
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv, ["C:/Apps/Minutes.exe", "--task-step", "--json"])
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["stdin"], subprocess.PIPE)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        sent = json.loads(process.stdin.data.decode("utf-8"))
        self.assertEqual(
            sent,
            {
                "goal": "Open Notepad ✓",
                "background": True,
                "messages": messages,
                "tools": tools,
            },
        )
        self.assertTrue(process.stdin.closed)
        self.assertEqual(process.waits[0], TASK_STEP_TIMEOUT)
        self.assertEqual(TASK_STEP_TIMEOUT, 90.0)

    def test_step_accepts_null_content_empty_calls_and_extra_fields(self):
        payload = {
            "content": None,
            "tool_calls": [],
            "usage": {"tokens": 5},
        }
        fake, process, stepper = self.make(
            stdout=json.dumps(payload).encode("utf-8")
        )
        result = stepper.step("", False, [], [])
        self.assertEqual(result, {"content": None, "tool_calls": []})
        sent = json.loads(process.stdin.data.decode("utf-8"))
        self.assertEqual(
            sent,
            {"goal": "", "background": False, "messages": [], "tools": []},
        )
        self.assertEqual(len(fake.calls), 1)

    def test_step_allows_empty_arguments_string(self):
        payload = {
            "content": None,
            "tool_calls": [{"id": "c1", "name": "click", "arguments": ""}],
        }
        _, _, stepper = self.make(stdout=json.dumps(payload).encode("utf-8"))
        result = stepper.step("goal", True, [], [])
        self.assertEqual(result, payload)

    def test_step_rejects_invalid_replies(self):
        bad_payloads = [
            b"not json",
            b"[]",
            b"null",
            b"{}",
            json.dumps({"tool_calls": []}).encode(),
            json.dumps({"content": 5, "tool_calls": []}).encode(),
            json.dumps({"content": None}).encode(),
            json.dumps({"content": None, "tool_calls": {}}).encode(),
            json.dumps({"content": None, "tool_calls": "x"}).encode(),
            json.dumps({"content": None, "tool_calls": ["call"]}).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"name": "x", "arguments": "{}"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": "", "name": "x", "arguments": "{}"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": 7, "name": "x", "arguments": "{}"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": "c", "arguments": "{}"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": "c", "name": "", "arguments": "{}"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": "c", "name": 5, "arguments": "{}"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": "c", "name": "x"}]}
            ).encode(),
            json.dumps(
                {"content": None, "tool_calls": [{"id": "c", "name": "x", "arguments": 5}]}
            ).encode(),
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw):
                _, _, stepper = self.make(stdout=raw)
                with self.assertRaises(EditError):
                    stepper.step("goal", True, [], [])

    def test_step_rejects_invalid_inputs_without_launching(self):
        base = {
            "goal": "goal",
            "background": True,
            "messages": [],
            "tools": [],
        }
        variants = [
            {"goal": 5},
            {"goal": None},
            {"goal": b"goal"},
            {"background": 1},
            {"background": 0},
            {"background": "true"},
            {"background": None},
            {"messages": {}},
            {"messages": None},
            {"messages": ()},
            {"messages": "x"},
            {"tools": {}},
            {"tools": None},
            {"tools": ()},
            {"messages": [{"bad": object()}]},
            {"tools": [object()]},
        ]
        for change in variants:
            with self.subTest(change=change):
                fake, _, stepper = self.make(
                    stdout=b'{"content": null, "tool_calls": []}'
                )
                kwargs = dict(base)
                kwargs.update(change)
                with self.assertRaises(EditError):
                    stepper.step(**kwargs)
                self.assertEqual(fake.calls, [])

    def test_step_failures_raise_edit_error(self):
        fake, _, stepper = self.make(
            stdout=b'{"content": null, "tool_calls": []}',
            returncode=1,
        )
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])

        fake, process, stepper = self.make(
            stdout=b'{"content": null, "tool_calls": []}',
            wait_exc=subprocess.TimeoutExpired("Minutes", 90),
        )
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])
        self.assertTrue(process.killed)

        fake = FakePopen(launch_exc=OSError("missing"))
        stepper = MinutesTaskStepper("C:/Apps/Minutes.exe", popen=fake)
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])
        self.assertEqual(len(fake.calls), 1)

        _, _, stepper = self.make(stdout=b"\xff\xfe")
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])

        _, _, stepper = self.make(stdout=b"")
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])

        _, _, stepper = self.make(
            stdout=b'{"content": null, "tool_calls": []}',
            write_error=OSError("pipe"),
        )
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])

    def test_cancelled_stepper_does_not_launch(self):
        fake, _, stepper = self.make(
            stdout=b'{"content": null, "tool_calls": []}'
        )
        stepper.cancel()
        with self.assertRaises(EditError):
            stepper.step("goal", True, [], [])
        self.assertEqual(fake.calls, [])


AT = {"pid": 4, "window_id": 9}


class FakeStepper:
    def __init__(self, replies=None, gates=None, error=None):
        self.replies = list(replies or [])
        self.gates = dict(gates or {})
        self.error = error
        self.calls = []
        self.cancelled = False
        self.cancel_event = threading.Event()

    def step(self, goal, background, messages, tools):
        index = len(self.calls)
        self.calls.append(
            {
                "goal": goal,
                "background": background,
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
            }
        )
        gate = self.gates.get(index)
        if gate is not None:
            entered, release = gate
            entered.set()
            release.wait(5.0)
        if self.cancelled:
            raise EditError("Minutes task step cancelled")
        if self.error is not None:
            raise self.error
        if not self.replies:
            raise EditError("no scripted replies left")
        return copy.deepcopy(self.replies.pop(0))

    def cancel(self):
        self.cancelled = True
        self.cancel_event.set()


class FakeClient:
    def __init__(
        self,
        tools=None,
        results=None,
        start_error=None,
        tools_error=None,
        call_hook=None,
    ):
        self.raw_tools = tools if tools is not None else DEFAULT_TOOLS
        self.results = list(results or [])
        self.start_error = start_error
        self.tools_error = tools_error
        self.call_hook = call_hook
        self.calls = []
        self.started = False
        self.close_count = 0
        self.close_event = threading.Event()
        self.tools_called = 0

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def tools(self):
        self.tools_called += 1
        if self.tools_error is not None:
            raise self.tools_error
        return copy.deepcopy(self.raw_tools)

    def call(self, name, arguments):
        self.calls.append((name, copy.deepcopy(arguments)))
        if self.call_hook is not None:
            result = self.call_hook(self, name, arguments)
            if result is not None:
                return result
        if self.results:
            return self.results.pop(0)
        return ToolResult("ok", None, False)

    def close(self):
        self.close_count += 1
        self.close_event.set()

    def kill(self):
        self.kill_count = getattr(self, "kill_count", 0) + 1
        self.close()


class Updates:
    def __init__(self):
        self.items = []
        self.condition = threading.Condition()

    def __call__(self, update):
        with self.condition:
            self.items.append(update)
            self.condition.notify_all()

    def wait_for(self, predicate, timeout=5.0):
        with self.condition:
            deadline = time.monotonic() + timeout
            while True:
                snapshot = list(self.items)
                if predicate(snapshot):
                    return snapshot
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"timed out; updates={self.items}")
                self.condition.wait(remaining)

    def snapshot(self):
        with self.condition:
            return list(self.items)


def call_reply(*calls, content=None):
    return {
        "content": content,
        "tool_calls": [
            {"id": call_id, "name": name, "arguments": arguments}
            for call_id, name, arguments in calls
        ],
    }


def done_reply(content="Done."):
    return {"content": content, "tool_calls": []}


class SeqClock:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    def __call__(self):
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        return value


def png_data(width, height, mode="RGB", color=(30, 90, 160)):
    image = Image.new(mode, (width, height), color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


_desktop = (
    mock.patch("bridge.task_session.front_window", return_value=None),
    mock.patch("bridge.task_session.top_windows", return_value={}),
    mock.patch("bridge.task_session.LAUNCH_SETTLE_SECONDS", 0.0),
)


def setUpModule():
    """The windows on this computer must not change a result."""
    for patch in _desktop:
        patch.start()


def tearDownModule():
    for patch in _desktop:
        patch.stop()


def make_runner(
    replies,
    *,
    background=True,
    client=None,
    goal="Open Notepad",
    max_steps=MAX_STEPS,
    max_seconds=300.0,
    clock=time.monotonic,
    gates=None,
    stepper=None,
    updates=None,
    client_factory=None,
):
    stepper = stepper if stepper is not None else FakeStepper(replies, gates=gates)
    updates = updates if updates is not None else Updates()
    client = client if client is not None else FakeClient()
    factory = client_factory
    if factory is None:
        factory = lambda: client
    runner = TaskRunner(
        goal,
        background=background,
        stepper=stepper,
        client_factory=factory,
        on_update=updates,
        max_steps=max_steps,
        max_seconds=max_seconds,
        clock=clock,
    )
    return runner, stepper, client, updates


class TaskRunnerHappyPathTests(unittest.TestCase):
    def test_happy_path_runs_tools_widgets_and_messages(self):
        client = FakeClient(
            results=[
                ToolResult("windows", None, False),
                ToolResult("tree", None, False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("c1", "list_windows", '{"limit": 5}'),
                    content="I will look.",
                ),
                call_reply(("c2", "get_window_state", '{"window_id": 1}')),
                done_reply("Notepad is open."),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["working", "working", "done"])
        self.assertEqual(received[0].title, "Finding the window")
        self.assertEqual(received[0].steps, (("Finding the window", False),))
        self.assertEqual(received[1].title, "Looking at the window")
        self.assertEqual(
            received[1].steps,
            (("Finding the window", True), ("Looking at the window", False)),
        )
        self.assertEqual(received[2].title, "Notepad is open.")
        self.assertEqual(
            received[2].steps,
            (("Finding the window", True), ("Looking at the window", True)),
        )
        self.assertEqual(
            client.calls,
            [("list_windows", {"limit": 5}), ("get_window_state", {"window_id": 1})],
        )
        self.assertEqual(client.close_count, 1)
        self.assertFalse(stepper.cancelled)

        first = stepper.calls[0]
        self.assertEqual(first["goal"], "Open Notepad")
        self.assertIs(first["background"], True)
        self.assertEqual(first["messages"], [])
        names = [item["function"]["name"] for item in first["tools"]]
        self.assertEqual(names, sorted(names))
        self.assertIn("list_windows", names)
        self.assertIn("click", names)
        self.assertNotIn("bring_to_front", names)
        self.assertNotIn("run_script", names)
        for item in first["tools"]:
            self.assertEqual(item["type"], "function")
            self.assertEqual(set(item["function"]), {"name", "description", "parameters"})

        second_messages = stepper.calls[1]["messages"]
        self.assertEqual(
            second_messages,
            [
                {
                    "role": "assistant",
                    "content": "I will look.",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "list_windows",
                                "arguments": '{"limit": 5}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "windows"},
            ],
        )
        third_messages = stepper.calls[2]["messages"]
        self.assertEqual(len(third_messages), 4)
        assistant_second = third_messages[2]
        self.assertEqual(assistant_second["role"], "assistant")
        self.assertNotIn("content", assistant_second)
        self.assertEqual(assistant_second["tool_calls"][0]["id"], "c2")
        self.assertEqual(third_messages[3], {"role": "tool", "tool_call_id": "c2", "content": "tree"})

    def test_visible_mode_includes_bring_to_front(self):
        client = FakeClient()
        runner, stepper, client, updates = make_runner(
            [done_reply()],
            background=False,
            client=client,
        )
        runner.start()
        runner.join(5.0)
        names = [item["function"]["name"] for item in stepper.calls[0]["tools"]]
        self.assertIn("bring_to_front", names)
        self.assertIs(stepper.calls[0]["background"], False)
        self.assertEqual([u.state for u in updates.snapshot()], ["done"])
        self.assertEqual(client.close_count, 1)

    def test_empty_and_blank_final_content_uses_done_title(self):
        for content in (None, "", "   "):
            with self.subTest(content=content):
                runner, _, _, updates = make_runner([done_reply(content)])
                runner.start()
                runner.join(5.0)
                received = updates.snapshot()
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0].state, "done")
                self.assertEqual(received[0].title, "Done")
                self.assertEqual(received[0].steps, ())
                self.assertEqual(received[0].detail, "")

    def test_final_content_is_trimmed(self):
        runner, _, _, updates = make_runner([done_reply("  All set.  ")])
        runner.start()
        runner.join(5.0)
        self.assertEqual(updates.snapshot()[0].title, "All set.")

    def test_task_update_is_frozen(self):
        update = TaskUpdate("done", "Done", (("A", True),))
        self.assertEqual(update.detail, "")
        with self.assertRaises(FrozenInstanceError):
            update.state = "failed"

    def test_start_is_idempotent_and_join_before_start_is_safe(self):
        runner, stepper, client, updates = make_runner([done_reply()])
        runner.join(0.1)
        self.assertEqual(updates.snapshot(), [])
        runner.start()
        runner.start()
        runner.join(5.0)
        self.assertEqual(len(stepper.calls), 1)
        self.assertEqual([u.state for u in updates.snapshot()], ["done"])
        self.assertEqual(client.close_count, 1)


class TaskRunnerPolicyFlowTests(unittest.TestCase):
    def test_denied_calls_are_fed_back_without_dispatch(self):
        client = FakeClient()
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("a", "run_script", "{}"),
                    (
                        "b",
                        "click",
                        '{"element_token": "snap:1", "delivery_mode": "foreground"}',
                    ),
                ),
                done_reply("I could not do that."),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(client.calls, [])
        messages = stepper.calls[1]["messages"]
        self.assertEqual(messages[1]["content"], "This tool is not available.")
        self.assertEqual(messages[1]["tool_call_id"], "a")
        self.assertIn("foreground", messages[2]["content"])
        self.assertIn("Stop", messages[2]["content"])
        self.assertEqual(messages[2]["tool_call_id"], "b")
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["done"])
        self.assertEqual(received[0].steps, ())
        self.assertEqual(client.close_count, 1)

    def test_bad_arguments_are_fed_back_without_dispatch_or_counting_steps(self):
        bad_values = ["{bad", "[]", "5", "", '"text"']
        calls = [
            (f"b{index}", "list_windows", value)
            for index, value in enumerate(bad_values)
        ]
        runner, stepper, client, updates = make_runner(
            [call_reply(*calls), done_reply("Stopped.")]
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(client.calls, [])
        messages = stepper.calls[1]["messages"]
        self.assertEqual(len(messages), 1 + len(bad_values))
        for offset, (call_id, _, _) in enumerate(calls):
            self.assertEqual(messages[1 + offset]["role"], "tool")
            self.assertEqual(messages[1 + offset]["tool_call_id"], call_id)
            self.assertEqual(
                messages[1 + offset]["content"],
                "Arguments must be a JSON object.",
            )
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["done"])
        self.assertEqual(received[0].steps, ())

    def test_duplicate_action_is_blocked_until_state_is_read(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("a", "type_text", '{"pid": 4, "window_id": 9, "text": "hello"}')),
                call_reply(("b", "type_text", '{"pid": 4, "window_id": 9, "text": "hello"}')),
                call_reply(("c", "get_window_state", "{}")),
                call_reply(("d", "type_text", '{"pid": 4, "window_id": 9, "text": "hello"}')),
                done_reply("Finished."),
            ]
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(
            client.calls,
            [
                ("type_text", {**AT, "text": "hello", "delivery_mode": "background"}),
                ("get_window_state", {}),
                ("type_text", {**AT, "text": "hello", "delivery_mode": "background"}),
            ],
        )
        denied_messages = stepper.calls[2]["messages"]
        self.assertEqual(denied_messages[-1]["tool_call_id"], "b")
        self.assertEqual(denied_messages[-1]["content"], DUPLICATE_REASON)
        received = updates.snapshot()
        self.assertEqual(received[-1].state, "done")
        self.assertEqual(
            received[-1].steps,
            (("Typing", True), ("Looking at the window", True), ("Typing", True)),
        )

    def test_confirm_click_approved_runs_once(self):
        tree = '- [12] Button "Send" [id=go actions=[invoke]]'
        client = FakeClient(results=[ToolResult(tree, None, False)])
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("w1", "get_window_state", "{}")),
                call_reply(("c1", "click", '{"element_token": "snap:12"}')),
                done_reply("Sent."),
            ],
            client=client,
        )
        runner.start()
        received = updates.wait_for(
            lambda items: any(u.state == "confirm" for u in items)
        )
        confirm = [u for u in received if u.state == "confirm"][0]
        self.assertEqual(confirm.title, "Click “Send”?")
        self.assertEqual(
            confirm.steps,
            (("Looking at the window", True), ("Clicking “Send”", False)),
        )
        self.assertTrue(confirm.detail)
        runner.approve(True)
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual(
            [u.state for u in received],
            ["working", "confirm", "working", "done"],
        )
        self.assertEqual(received[2].title, "Clicking “Send”")
        self.assertEqual(
            received[2].steps,
            (("Looking at the window", True), ("Clicking “Send”", False)),
        )
        self.assertEqual(received[3].title, "Sent.")
        self.assertEqual(
            received[3].steps,
            (("Looking at the window", True), ("Clicking “Send”", True)),
        )
        self.assertEqual(
            client.calls,
            [
                ("get_window_state", {}),
                ("click", {"element_token": "snap:12", "delivery_mode": "background"}),
            ],
        )
        self.assertEqual(client.close_count, 1)
        tool_reply = stepper.calls[2]["messages"][3]
        self.assertEqual(tool_reply["tool_call_id"], "c1")
        self.assertTrue(tool_reply["content"].startswith(APPROVED_TEXT))

    def test_confirm_declined_tells_stepper_and_skips_action(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": ["ctrl", "enter"]}'),
                ),
                done_reply("I did not press it."),
            ]
        )
        runner.approve(True)
        runner.start()
        received = updates.wait_for(
            lambda items: any(u.state == "confirm" for u in items)
        )
        confirm = [u for u in received if u.state == "confirm"][0]
        self.assertEqual(confirm.title, "Press Ctrl+Enter?")
        self.assertEqual(confirm.steps, (("Pressing Ctrl+Enter", False),))
        time.sleep(0.05)
        self.assertEqual(
            [u.state for u in updates.snapshot()],
            ["confirm"],
        )
        runner.approve(False)
        runner.join(5.0)
        self.assertEqual(client.calls, [])
        messages = stepper.calls[1]["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["role"], "tool")
        self.assertEqual(messages[1]["tool_call_id"], "c1")
        self.assertEqual(messages[1]["content"], DECLINED_TEXT)
        self.assertEqual(DECLINED_TEXT, (
            "The user declined this action. Do not retry it; finish and say what is left."
        ))
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["confirm", "done"])
        self.assertEqual(received[1].title, "I did not press it.")
        self.assertEqual(received[1].steps, ())
        self.assertEqual(client.close_count, 1)

    def test_confirm_hotkey_approved_runs_action(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": "ctrl+enter"}')),
                done_reply("Done."),
            ]
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        runner.approve(True)
        runner.join(5.0)
        self.assertEqual(
            client.calls,
            [("hotkey", {**AT, "keys": "ctrl+enter", "delivery_mode": "background"})],
        )
        self.assertEqual(
            [u.state for u in updates.snapshot()],
            ["confirm", "working", "done"],
        )


class TaskRunnerFailureTests(unittest.TestCase):
    def test_client_start_failures(self):
        cases = [
            ("start_error", FakeClient(start_error=CuaError("boom")), None),
            ("tools_error", FakeClient(tools_error=CuaError("bad tools")), None),
            ("factory_error", None, RuntimeError("no factory")),
            ("factory_none", None, "none"),
        ]
        for label, client, factory_error in cases:
            with self.subTest(case=label):
                if label == "factory_error":
                    def factory():
                        raise factory_error
                elif label == "factory_none":
                    factory = lambda: None
                else:
                    factory = lambda client=client: client
                runner, stepper, _, updates = make_runner(
                    [done_reply()],
                    client_factory=factory,
                )
                runner.start()
                runner.join(5.0)
                received = updates.snapshot()
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0].state, "failed")
                self.assertEqual(
                    received[0].title,
                    "Couldn't start the computer controller",
                )
                self.assertEqual(received[0].steps, ())
                self.assertEqual(stepper.calls, [])
                if client is not None:
                    self.assertEqual(client.close_count, 1)
                    self.assertEqual(client.calls, [])

        client = FakeClient(start_error=CuaError("missing controller"))
        runner, _, _, updates = make_runner([done_reply()], client=client)
        runner.start()
        runner.join(5.0)
        self.assertIn("missing controller", updates.snapshot()[0].detail)

    def test_stepper_errors(self):
        client = FakeClient()
        runner, stepper, client, updates = make_runner(
            [],
            client=client,
            stepper=FakeStepper(error=EditError("Minutes task step failed")),
        )
        runner.start()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].state, "failed")
        self.assertEqual(received[0].title, "DeepSeek didn't answer")
        self.assertEqual(received[0].steps, ())
        self.assertIn("failed", received[0].detail)
        self.assertEqual(client.close_count, 1)
        self.assertEqual(client.calls, [])

    def test_invalid_stepper_replies_fail(self):
        bad_replies = [
            "text",
            [],
            5,
            None,
            {"content": 5, "tool_calls": []},
            {"content": None, "tool_calls": "x"},
            {"content": None, "tool_calls": [{"id": "c", "name": "list_windows"}]},
            {"content": None, "tool_calls": [{"id": "", "name": "x", "arguments": "{}"}]},
            {"content": None, "tool_calls": [{"id": "c", "name": "", "arguments": "{}"}]},
            {"content": None, "tool_calls": [{"id": "c", "name": "x", "arguments": 5}]},
            {"content": None, "tool_calls": ["call"]},
        ]
        for bad in bad_replies:
            with self.subTest(bad=bad):
                client = FakeClient()
                runner, _, client, updates = make_runner(
                    [bad],
                    client=client,
                )
                runner.start()
                runner.join(5.0)
                received = updates.snapshot()
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0].state, "failed")
                self.assertEqual(received[0].title, "DeepSeek didn't answer")
                self.assertEqual(client.calls, [])
                self.assertEqual(client.close_count, 1)

    def test_tool_call_errors_fail_shortly(self):
        for error in (CuaError("tool crashed"), RuntimeError("driver died")):
            with self.subTest(error=type(error).__name__):
                def hook(client, name, arguments, error=error):
                    raise error

                client = FakeClient(call_hook=hook)
                runner, stepper, client, updates = make_runner(
                    [call_reply(("c1", "list_windows", "{}"))],
                    client=client,
                )
                runner.start()
                runner.join(5.0)
                received = updates.snapshot()
                self.assertEqual([u.state for u in received], ["working", "failed"])
                self.assertEqual(received[1].title, "Couldn't control the computer")
                self.assertEqual(
                    received[1].steps,
                    (("Finding the window", False),),
                )
                self.assertIn(str(error), received[1].detail)
                self.assertEqual(client.close_count, 1)

    def test_max_steps_stops_before_extra_dispatch(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("s1", "list_windows", "{}")),
                call_reply(("s2", "list_windows", "{}")),
                call_reply(("s3", "list_windows", "{}")),
                call_reply(("s4", "list_windows", "{}")),
            ],
            max_steps=2,
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(stepper.calls), 4)
        received = updates.snapshot()
        self.assertEqual(
            [u.state for u in received],
            ["working", "working", "failed"],
        )
        self.assertEqual(received[-1].title, "Stopped after too many steps")
        self.assertEqual(
            received[-1].steps,
            (("Finding the window", True),),
        )
        self.assertEqual(client.close_count, 1)

    def test_max_steps_boundary_allows_exact_count(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("s1", "list_windows", "{}")),
                done_reply("Enough."),
            ],
            max_steps=1,
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual([u.state for u in updates.snapshot()], ["working", "done"])

        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}"))],
            max_steps=0,
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(client.calls, [])
        self.assertEqual(len(stepper.calls), 2)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["failed"])
        self.assertEqual(received[0].title, "Stopped after too many steps")

    def test_time_budget_checks(self):
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}")), done_reply()],
            clock=SeqClock([0.0, 300.001]),
        )
        runner.start()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["failed"])
        self.assertEqual(received[0].title, "Took too long")
        self.assertEqual(received[0].steps, ())
        self.assertEqual(stepper.calls, [])
        self.assertEqual(client.calls, [])
        self.assertEqual(client.close_count, 1)

        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}")), done_reply("At limit.")],
            clock=SeqClock([0.0, 300.0, 300.0, 300.0]),
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(
            [u.state for u in updates.snapshot()],
            ["working", "done"],
        )
        self.assertEqual(len(client.calls), 1)

        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}")), done_reply(content=None)],
            clock=SeqClock([0.0, 0.0, 300.001]),
        )
        runner.start()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["failed"])
        self.assertEqual(received[0].title, "Took too long")
        self.assertEqual(len(stepper.calls), 2)
        self.assertEqual(client.calls, [])


class TaskRunnerStopTests(unittest.TestCase):
    def test_stop_during_blocking_call_emits_one_stopped_and_discards_errors(self):
        entered = threading.Event()

        def hook(client, name, arguments):
            entered.set()
            client.close_event.wait(5.0)
            raise CuaError("closed")

        client = FakeClient(call_hook=hook)
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}")), done_reply()],
            client=client,
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        updates.wait_for(lambda items: any(u.state == "working" for u in items))
        runner.stop()
        runner.stop()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["working", "stopped"])
        self.assertEqual(received[-1].title, "Nothing else will run.")
        self.assertEqual(received[-1].steps, (("Finding the window", False),))
        self.assertTrue(stepper.cancelled)
        self.assertEqual(len(stepper.calls), 1)
        self.assertEqual(len(client.calls), 1)
        # A stop ends the controller mid-action instead of letting it finish typing.
        self.assertEqual(client.kill_count, 1)

    def test_stop_during_blocking_call_discards_late_result(self):
        entered = threading.Event()

        def hook(client, name, arguments):
            entered.set()
            client.close_event.wait(5.0)
            return ToolResult("late result", ("image/png", png_data(40, 30)), False)

        client = FakeClient(call_hook=hook)
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "get_window_state", "{}")), done_reply()],
            client=client,
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        updates.wait_for(lambda items: any(u.state == "working" for u in items))
        runner.stop()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["working", "stopped"])
        self.assertEqual(len(stepper.calls), 1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.close_count, 1)
        self.assertFalse(any("late result" in json.dumps(c["messages"]) for c in stepper.calls))

    def test_stop_during_stepper_step(self):
        entered = threading.Event()
        release = threading.Event()
        runner, stepper, client, updates = make_runner(
            [done_reply()],
            gates={0: (entered, release)},
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        runner.stop()
        self.assertEqual([u.state for u in updates.snapshot()], ["stopped"])
        release.set()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["stopped"])
        self.assertEqual(received[0].steps, ())
        self.assertTrue(stepper.cancelled)
        self.assertEqual(len(stepper.calls), 1)
        self.assertEqual(client.calls, [])
        self.assertEqual(client.close_count, 1)

    def test_stop_during_confirm_closes_without_dispatch(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": ["ctrl", "enter"]}'),
                ),
                done_reply(),
            ]
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        runner.stop()
        runner.approve(True)
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual([u.state for u in received], ["confirm", "stopped"])
        self.assertEqual(
            received[-1].steps,
            (("Pressing Ctrl+Enter", False),),
        )
        self.assertEqual(client.calls, [])
        self.assertEqual(len(stepper.calls), 1)
        self.assertEqual(client.close_count, 1)

    def test_stop_from_working_callback_skips_dispatch(self):
        updates = []
        holder = {}

        def on_update(update):
            updates.append(update)
            if update.state == "working":
                holder["runner"].stop()

        stepper = FakeStepper(
            [
                call_reply(("t1", "type_text", '{"pid": 4, "window_id": 9, "text": "hello"}')),
                done_reply(),
            ]
        )
        client = FakeClient()
        runner = TaskRunner(
            "goal",
            background=True,
            stepper=stepper,
            client_factory=lambda: client,
            on_update=on_update,
        )
        holder["runner"] = runner
        runner.start()
        runner.join(5.0)
        self.assertEqual([u.state for u in updates], ["working", "stopped"])
        self.assertEqual(
            updates[1].steps,
            (("Typing", False),),
        )
        self.assertEqual(client.calls, [])
        self.assertEqual(len(stepper.calls), 1)
        self.assertEqual(client.close_count, 1)

    def test_stop_before_start_and_after_done(self):
        called = []

        def factory():
            called.append(True)
            return FakeClient()

        from bridge.task_session import TaskRunner as Runner

        updates = Updates()
        stepper = FakeStepper([done_reply()])
        runner = Runner(
            "goal",
            background=True,
            stepper=stepper,
            client_factory=factory,
            on_update=updates,
        )
        runner.stop()
        runner.stop()
        self.assertEqual([u.state for u in updates.snapshot()], ["stopped"])
        runner.start()
        runner.join(5.0)
        self.assertEqual(called, [])
        self.assertEqual(stepper.calls, [])
        self.assertEqual([u.state for u in updates.snapshot()], ["stopped"])

        runner, stepper, client, updates = make_runner([done_reply()])
        runner.start()
        runner.join(5.0)
        runner.stop()
        self.assertEqual([u.state for u in updates.snapshot()], ["done"])
        self.assertEqual(client.close_count, 1)


class TaskRunnerImageTests(unittest.TestCase):
    def test_screenshot_is_reencoded_as_jpeg_and_resized(self):
        client = FakeClient(
            results=[
                ToolResult("tree", ("image/png", png_data(3200, 1600)), False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("g1", "get_window_state", "{}")),
                done_reply("Finished."),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        messages = stepper.calls[1]["messages"]
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[1], {"role": "tool", "tool_call_id": "g1", "content": "tree"})
        self.assertEqual(messages[2]["role"], "user")
        parts = messages[2]["content"]
        self.assertEqual(
            parts[0],
            {
                "type": "text",
                "text": "Screenshot of the window after get_window_state.",
            },
        )
        url = parts[1]["image_url"]["url"]
        prefix = "data:image/jpeg;base64,"
        self.assertTrue(url.startswith(prefix))
        raw = base64.b64decode(url[len(prefix):], validate=True)
        self.assertEqual(raw[:3], b"\xff\xd8\xff")
        decoded = Image.open(io.BytesIO(raw))
        self.assertEqual(decoded.format, "JPEG")
        self.assertEqual(decoded.size, (1600, 800))

    def test_screenshot_follows_all_tool_results_of_the_turn(self):
        client = FakeClient(
            results=[
                ToolResult("tree", ("image/png", png_data(80, 60)), False),
                ToolResult("apps", None, False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("g1", "get_window_state", "{}"),
                    ("l1", "list_apps", "{}"),
                ),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        roles = [m["role"] for m in stepper.calls[1]["messages"]]
        self.assertEqual(roles, ["assistant", "tool", "tool", "user"])

    def test_screenshot_after_other_tool_names_the_tool(self):
        client = FakeClient(
            results=[ToolResult("clicked", ("image/png", png_data(80, 60)), False)]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("c1", "click", '{"pid": 4, "window_id": 9, "x": 1, "y": 2, "target_text": "Save"}')
                ),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        messages = stepper.calls[1]["messages"]
        self.assertEqual(
            messages[2]["content"][0]["text"],
            "Screenshot of the window after click.",
        )

    def test_older_screenshots_are_replaced_by_plain_text(self):
        png = png_data(64, 48)
        client = FakeClient(
            results=[
                ToolResult("t1", ("image/png", png), False),
                ToolResult("t2", ("image/png", png), False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("g1", "get_window_state", "{}")),
                call_reply(("g2", "get_window_state", "{}")),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        messages = stepper.calls[2]["messages"]
        self.assertEqual(len(messages), 6)
        self.assertEqual(messages[2]["content"], OLDER_SCREENSHOT_TEXT)
        self.assertEqual(OLDER_SCREENSHOT_TEXT, "[older screenshot removed]")
        latest = messages[5]["content"]
        self.assertIsInstance(latest, list)
        self.assertEqual(
            latest[0]["text"],
            "Screenshot of the window after get_window_state.",
        )
        self.assertTrue(latest[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        old_replaced = [m for m in messages if m.get("content") == OLDER_SCREENSHOT_TEXT]
        self.assertEqual(len(old_replaced), 1)

    def test_prepare_image_resizes_longest_edge_and_converts_modes(self):
        mime, data = _prepare_image("image/png", png_data(1600, 1000))
        self.assertEqual(mime, "image/jpeg")
        image = Image.open(io.BytesIO(base64.b64decode(data)))
        self.assertEqual(image.size, (1600, 1000))
        self.assertEqual(image.format, "JPEG")

        mime, data = _prepare_image("image/png", png_data(1601, 1000))
        image = Image.open(io.BytesIO(base64.b64decode(data)))
        self.assertEqual(image.size, (1600, 999))

        mime, data = _prepare_image("image/png", png_data(1000, 3200))
        image = Image.open(io.BytesIO(base64.b64decode(data)))
        self.assertEqual(image.size, (500, 1600))

        mime, data = _prepare_image(
            "image/png",
            png_data(100, 80, mode="RGBA", color=(10, 20, 30, 128)),
        )
        self.assertEqual(mime, "image/jpeg")
        image = Image.open(io.BytesIO(base64.b64decode(data)))
        self.assertEqual(image.mode, "RGB")
        self.assertEqual(image.size, (100, 80))

    def test_prepare_image_fallback_rules(self):
        self.assertEqual(_prepare_image("", "AAAA"), None)
        self.assertEqual(_prepare_image("image/png", ""), None)
        self.assertEqual(_prepare_image(None, "AAAA"), None)
        self.assertEqual(_prepare_image("image/png", 5), None)
        self.assertEqual(_prepare_image("image/png", ["AAAA"]), None)

        self.assertEqual(_prepare_image("image/png", "!!!!"), ("image/png", "!!!!"))

        with mock.patch(
            "bridge.task_session._encode_screenshot_jpeg",
            side_effect=RuntimeError("no pillow"),
        ):
            exact = base64.b64encode(
                b"\x00" * MAX_FALLBACK_IMAGE_BYTES
            ).decode("ascii")
            self.assertGreater(len(exact), MAX_FALLBACK_IMAGE_BYTES)
            self.assertEqual(
                _prepare_image("image/png", exact),
                ("image/png", exact),
            )
            over = base64.b64encode(
                b"\x00" * (MAX_FALLBACK_IMAGE_BYTES + 1)
            ).decode("ascii")
            self.assertEqual(_prepare_image("image/png", over), None)
            invalid_over = "!" * (MAX_FALLBACK_IMAGE_BYTES + 1)
            self.assertEqual(_prepare_image("image/png", invalid_over), None)
            self.assertEqual(_prepare_image("image/png", ""), None)

        with mock.patch(
            "bridge.task_session._encode_screenshot_jpeg",
            side_effect=ImportError("PIL missing"),
        ):
            self.assertEqual(
                _prepare_image("image/png", "AAAA"),
                ("image/png", "AAAA"),
            )

    def test_runner_keeps_small_original_when_pillow_fails(self):
        client = FakeClient(
            results=[
                ToolResult("tree", ("image/png", "iVBORw0KGgo="), False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("g1", "get_window_state", "{}")),
                done_reply(),
            ],
            client=client,
        )
        with mock.patch(
            "bridge.task_session._encode_screenshot_jpeg",
            side_effect=ImportError("PIL missing"),
        ):
            runner.start()
            runner.join(5.0)
        messages = stepper.calls[1]["messages"]
        self.assertEqual(len(messages), 3)
        parts = messages[2]["content"]
        self.assertEqual(
            parts[1]["image_url"]["url"],
            "data:image/png;base64,iVBORw0KGgo=",
        )

    def test_runner_drops_oversized_image_and_keeps_older_one(self):
        big = base64.b64encode(
            b"\x00" * (MAX_FALLBACK_IMAGE_BYTES + 1)
        ).decode("ascii")
        client = FakeClient(
            results=[
                ToolResult("t1", ("image/png", png_data(40, 30)), False),
                ToolResult("t2", ("image/png", big), False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("g1", "get_window_state", "{}")),
                call_reply(("g2", "get_window_state", "{}")),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        messages = stepper.calls[2]["messages"]
        self.assertEqual(len(messages), 5)
        self.assertIsInstance(messages[2]["content"], list)
        self.assertEqual(
            messages[2]["content"][0]["text"],
            "Screenshot of the window after get_window_state.",
        )
        self.assertTrue(all(m["role"] != "user" for m in messages[4:]))
        self.assertFalse(
            any(
                isinstance(m.get("content"), list)
                and any(
                    isinstance(part, dict) and part.get("type") == "image_url"
                    for part in m["content"]
                )
                for m in messages[3:]
            )
        )


class TaskRunnerTextLimitTests(unittest.TestCase):
    def test_tool_text_is_cut_at_the_limit(self):
        client = FakeClient(
            results=[
                ToolResult("a" * MAX_TOOL_TEXT_CHARS, None, False),
                ToolResult("b" * (MAX_TOOL_TEXT_CHARS + 1), None, False),
                ToolResult("", None, False),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(
                    ("t1", "list_windows", "{}"),
                    ("t2", "list_windows", "{}"),
                    ("t3", "list_windows", "{}"),
                ),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        messages = stepper.calls[1]["messages"]
        self.assertEqual(len(messages[1]["content"]), MAX_TOOL_TEXT_CHARS)
        self.assertEqual(messages[1]["content"], "a" * MAX_TOOL_TEXT_CHARS)
        self.assertEqual(len(messages[2]["content"]), MAX_TOOL_TEXT_CHARS)
        self.assertEqual(messages[2]["content"], "b" * MAX_TOOL_TEXT_CHARS)
        self.assertEqual(messages[3]["content"], "")


class CompactTreeTests(unittest.TestCase):
    def test_rows_keep_what_the_model_reads_and_lose_the_rest(self):
        tree = (
            'window_id=1 pid=2 snapshot_id=s1\n'
            '- Window "Docs"\n'
            '      - [4] Edit "Address [bar]" [value="a.example/?id=7 x" id=view_1 actions=[set_value,text]]\n'
            '          - [5] Hyperlink "Files" [value="https://a.example/files" id=_R_2 actions=[invoke]]\n'
            '          - [6] Hyperlink "" [value="https://a.example/icon" actions=[invoke]]\n'
            '          - [7] Button "Save id=3" [enabled=false actions=[invoke]]\n'
            '          - [8] Edit "Pin" [password id=pin actions=[set_value]]\n'
            '          - [9] Text "Costs [5]" [actions=[text]]\n'
            '          - [10] Edit "Note" [value="Customer id=12345 paid actions=[x]" id=n actions=[text]]\n'
            '          - [11] Edit "User" [value="user id=5" password actions=[set_value]]'
        )
        self.assertEqual(
            _compact_tree(tree).split("\n"),
            [
                "window_id=1 pid=2 snapshot_id=s1",
                '- Window "Docs"',
                '- [4] Edit "Address [bar]" [value="a.example/?id=7 x"]',
                '- [5] Hyperlink "Files"',
                '- [6] Hyperlink "" [value="https://a.example/icon"]',
                '- [7] Button "Save id=3" [enabled=false]',
                '- [8] Edit "Pin" [password]',
                '- [9] Text "Costs [5]"',
                '- [10] Edit "Note" [value="Customer id=12345 paid actions=[x]"]',
                '- [11] Edit "User" [value="user id=5" password]',
            ],
        )

    def test_one_huge_odd_row_is_quick(self):
        started = time.monotonic()
        _compact_tree('- [1] Text "' + " [ [y] " * 10000)
        _compact_tree("\n".join(['- [1] Text "' + " [ [y] " * 500] * 20))
        self.assertLess(time.monotonic() - started, 2.0)


class TaskRunnerForegroundTests(unittest.TestCase):
    """Some apps ignore input unless their window is in front."""

    REFUSED = ToolResult(
        'Background delivery is not available. Retry this action with delivery_mode:"foreground"; more.',
        None,
        True,
    )

    def run_scroll(self, background):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("s1", "scroll", '{"pid": 4, "window_id": 9, "direction": "down"}')),
                done_reply(),
            ],
            background=background,
            client=FakeClient(results=[self.REFUSED, ToolResult("Scrolled", None, False)]),
        )
        runner.start()
        runner.join(5.0)
        return client.calls, stepper.calls[-1]["messages"][-1]["content"]

    def test_a_visible_task_brings_the_window_forward_at_once(self):
        calls, answer = self.run_scroll(background=False)
        scroll = {**AT, "direction": "down"}
        self.assertEqual(
            calls, [("scroll", scroll), ("scroll", {**scroll, "delivery_mode": "foreground"})]
        )
        self.assertEqual(answer, "Scrolled")

    def launch(self, background, fronts, call=("launch_app", '{"name": "Notepad"}')):
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", *call)), done_reply()],
            background=background,
        )
        with mock.patch("bridge.task_session.front_window", side_effect=[*fronts[:1], *fronts]), mock.patch(
            "bridge.task_session.KEEP_FRONT_SECONDS", 0.07
        ), mock.patch("bridge.task_session.KEEP_FRONT_ACTION_SECONDS", 0.07):
            runner.start()
            runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].state, "done")
        return [call for call in client.calls if call[0] == "bring_to_front"]

    def test_a_background_launch_gives_the_focus_back(self):
        mine, other = {"pid": 1, "window_id": 2}, {"pid": 3, "window_id": 4}
        back = ("bring_to_front", mine)
        self.assertEqual(self.launch(True, [mine, other] + [mine] * 9), [back])
        self.assertEqual(self.launch(True, [mine, mine, other] + [mine] * 9), [back])
        self.assertEqual(self.launch(True, [mine] * 9), [])
        self.assertEqual(self.launch(True, [None]), [])
        self.assertEqual(self.launch(False, []), [])

    def test_a_background_action_gives_back_only_the_focus_the_task_took(self):
        mine, task, third = ({"pid": n, "window_id": w} for n, w in ((1, 2), (4, 9), (5, 6)))
        scroll = ("scroll", '{"pid": 4, "window_id": 9, "direction": "down"}')
        self.assertEqual(
            self.launch(True, [mine, task] + [mine] * 9, scroll), [("bring_to_front", mine)]
        )
        self.assertEqual(self.launch(True, [mine] + [third] * 9, scroll), [])
        self.assertEqual(self.launch(True, [task] * 9, scroll), [])
        self.assertEqual(self.launch(False, [], scroll), [])

    def focus_after(self, start, steps):
        """Run background steps; each says which window is in front once it ran."""
        front = [start]
        moves = iter(steps)

        def act(client, name, arguments):
            front[0] = arguments if name == "bring_to_front" else next(moves)[2] or front[0]

        replies = [
            call_reply((f"s{index}", name, json.dumps(arguments)))
            for index, (name, arguments, _) in enumerate(steps)
        ]
        runner, stepper, client, updates = make_runner(
            [*replies, done_reply()], client=FakeClient(call_hook=act)
        )
        with mock.patch("bridge.task_session.front_window", side_effect=lambda: front[0]), mock.patch(
            "bridge.task_session.KEEP_FRONT_SECONDS", 0.01
        ), mock.patch("bridge.task_session.KEEP_FRONT_ACTION_SECONDS", 0.01):
            runner.start()
            runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].state, "done")
        return front[0]

    def test_the_user_keeps_their_own_window(self):
        mine, other, task = ({"pid": n, "window_id": n * 10} for n in (1, 3, 4))
        launch = {"name": "Notepad"}
        scroll = {**task, "direction": "down"}
        late = [("launch_app", launch, None), ("get_window_state", task, task)]
        self.assertEqual(self.focus_after(mine, [*late, ("scroll", scroll, None)]), mine)
        token = {"element_token": "s1:2", "direction": "down"}
        self.assertEqual(self.focus_after(mine, [*late, ("scroll", token, None)]), mine)
        looked = [("get_window_state", mine, None), ("launch_app", launch, task)]
        self.assertEqual(self.focus_after(mine, looked), mine)
        moved = [("get_window_state", other, None), ("get_window_state", task, other)]
        self.assertEqual(self.focus_after(mine, [*moved, ("scroll", scroll, None)]), other)

    def test_a_task_goes_on_when_the_focus_cannot_be_given_back(self):
        mine, task = {"pid": 1, "window_id": 2}, {"pid": 4, "window_id": 9}

        def act(client, name, arguments):
            if name == "bring_to_front":
                raise RuntimeError("timed out")

        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "launch_app", '{"name": "Notepad"}')), done_reply()],
            client=FakeClient(call_hook=act),
        )
        fronts = iter([mine])
        with mock.patch(
            "bridge.task_session.front_window", side_effect=lambda: next(fronts, task)
        ):
            runner.start()
            runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].state, "done")

    def test_an_odd_window_id_does_not_end_the_task(self):
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "get_window_state", '{"pid": 2, "window_id": [20]}')), done_reply()]
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].state, "done")

    def test_a_background_task_never_does(self):
        calls, answer = self.run_scroll(background=True)
        self.assertEqual(len(calls), 1)
        self.assertIn("not available", answer)


class TaskRunnerWrapUpTests(unittest.TestCase):
    """A task that runs out of room still tells the user what it has."""

    def test_the_last_step_asks_for_the_result_instead_of_giving_up(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("s1", "list_windows", "{}")),
                call_reply(("s2", "list_windows", "{}"), ("s3", "list_apps", "{}")),
                done_reply("I found two of the three prices.\n\nA costs 5. B costs 7."),
            ],
            max_steps=1,
        )
        runner.start()
        runner.join(5.0)
        final = updates.snapshot()[-1]
        self.assertEqual(final.state, "partial")
        self.assertEqual(final.title, "I found two of the three prices.")
        self.assertEqual(final.detail, "A costs 5. B costs 7.")
        self.assertEqual(len(client.calls), 1)
        messages = stepper.calls[-1]["messages"]
        answered = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
        self.assertEqual(answered, ["s1", "s2", "s3"])
        self.assertEqual(messages[-1]["role"], "user")

    def test_running_out_of_time_asks_for_the_result(self):
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}")), done_reply("Only the first page loaded.")],
            clock=SeqClock([0.0, 0.0, 0.0, 300.001]),
        )
        runner.start()
        runner.join(5.0)
        final = updates.snapshot()[-1]
        self.assertEqual((final.state, final.title), ("partial", "Only the first page loaded."))

    def test_the_result_is_written_from_the_latest_screenshot(self):
        shots = [png_data(8, 8, color=(shade, 0, 0)) for shade in (10, 250)]
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("s1", "get_window_state", "{}")),
                call_reply(("s2", "get_window_state", "{}"), ("s3", "list_windows", "{}")),
                done_reply("Half done."),
            ],
            client=FakeClient(results=[ToolResult("t", ("image/png", shot), False) for shot in shots]),
            max_steps=2,
        )
        runner.start()
        runner.join(5.0)
        def images(call):
            return [
                part["image_url"]["url"]
                for message in call["messages"] if isinstance(message.get("content"), list)
                for part in message["content"] if part["type"] == "image_url"
            ]
        before, after = images(stepper.calls[1]), images(stepper.calls[2])
        self.assertEqual((len(before), len(after)), (1, 1))
        self.assertNotEqual(before, after)

    def test_another_action_at_the_end_is_not_run(self):
        runner, stepper, client, updates = make_runner(
            [call_reply((f"s{i}", "list_windows", "{}"), content="Next") for i in range(4)],
            max_steps=2,
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(updates.snapshot()[-1].title, "Stopped after too many steps")

    def test_stop_while_wrapping_up_stays_stopped(self):
        entered, release = threading.Event(), threading.Event()
        runner, stepper, client, updates = make_runner(
            [call_reply(("s1", "list_windows", "{}")), done_reply("Late.")],
            max_steps=0,
            gates={1: (entered, release)},
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        runner.stop()
        release.set()
        runner.join(5.0)
        self.assertEqual([u.state for u in updates.snapshot()][-1], "stopped")

    def test_the_model_hears_once_that_room_is_running_out(self):
        runner, stepper, client, updates = make_runner(
            [call_reply((f"s{i}", "list_windows", "{}")) for i in range(9)] + [done_reply()],
            max_steps=10,
        )
        runner.start()
        runner.join(5.0)
        notes = [
            [m["content"] for m in call["messages"] if m["role"] == "user"]
            for call in stepper.calls
        ]
        self.assertEqual(notes[7], [])
        self.assertEqual(len(notes[8]), 1)
        self.assertIn("2 actions left", notes[8][0])
        self.assertEqual(notes[9], notes[8])

    def test_updates_count_the_actions_and_the_apps_opened(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("s1", "launch_app", '{"name": "Notepad"}')),
                call_reply(("s2", "list_windows", "{}")),
                call_reply(("s3", "list_windows", "{}")),
                done_reply(),
            ]
        )
        runner.start()
        runner.join(5.0)
        final = updates.snapshot()[-1]
        self.assertEqual((final.calls, final.launches), (3, 1))


class TaskRunnerFinalTextTests(unittest.TestCase):
    def final(self, text):
        runner, stepper, client, updates = make_runner([done_reply(text)])
        runner.start()
        runner.join(5.0)
        return updates.snapshot()[-1]

    def test_the_result_follows_the_first_sentence(self):
        final = self.final("I compared both models.\n\nA is faster.\nB is cheaper.")
        self.assertEqual(final.title, "I compared both models.")
        self.assertEqual(final.detail, "A is faster.\nB is cheaper.")

    def test_a_long_first_paragraph_keeps_every_word(self):
        text = "I opened the page. " + "It says a lot about prices. " * 12
        final = self.final(text)
        self.assertEqual(final.title, "I opened the page.")
        self.assertEqual(final.title + " " + final.detail, text.strip())

    def test_tables_and_headings_become_plain_lines(self):
        final = self.final(
            "Done.\n\n## Scores\n| Test | A | B |\n|---|:-:|---|\n| Speed | 5 | **7** |\n- [one](https://a.example/b)\n* two"
        )
        self.assertEqual(
            final.detail,
            "Scores\nTest: A, B\nSpeed: 5, 7\n\u2022 one (https://a.example/b)\n\u2022 two",
        )

    def test_an_empty_table_cell_keeps_its_place(self):
        self.assertEqual(self.final("Done.\n| Rome | | 9 |").detail, "Rome: -, 9")

    def test_links_and_code_survive(self):
        for text in (
            "Edit __init__.py and my__var",
            "2**10 is 1024 and 3**2 is 9",
            "Look in src/**/*.py and test/**/*.py",
            "See https://a.example/x__y__z",
        ):
            self.assertEqual(self.final(text).title, text)
        self.assertEqual(
            self.final("See [Foo](https://en.wikipedia.org/wiki/Foo_(bar)).").title,
            "See Foo (https://en.wikipedia.org/wiki/Foo_(bar)).",
        )

    def test_long_text_splits_after_a_sentence_in_any_language(self):
        chinese = "\u6211\u6bd4\u8f83\u4e86\u4e24\u6b3e\u624b\u673a\u3002" * 20
        final = self.final(chinese)
        self.assertEqual(final.title, chinese[:9])
        self.assertEqual(final.title + final.detail, chinese)
        price = "Harga laptop itu Rp. 12.500.000 di toko resmi. " + "Toko lain lebih murah. " * 5
        self.assertEqual(self.final(price).title, "Harga laptop itu Rp. 12.500.000 di toko resmi.")

    def test_one_very_long_sentence_is_whole_under_a_short_title(self):
        text = "word " * 60 + "end"
        final = self.final(text)
        self.assertLessEqual(len(final.title), 141)
        self.assertEqual(final.detail, text)

    def test_final_text_drops_markdown_marks(self):
        runner, stepper, client, updates = make_runner(
            [done_reply("It shows **5,888** in `Calculator`.")]
        )
        runner.start()
        runner.join(5.0)
        final = [u for u in updates.snapshot() if u.state == "done"]
        self.assertEqual(final[-1].title, "It shows 5,888 in Calculator.")


class TaskRunnerRobustnessTests(unittest.TestCase):
    def test_unexpected_client_error_emits_failed_and_closes(self):
        class BrokenResult:
            @property
            def text(self):
                raise RuntimeError("broken result")

            @property
            def image(self):
                return None

            @property
            def is_error(self):
                return False

        client = FakeClient(call_hook=lambda *_: BrokenResult())
        runner, stepper, client, updates = make_runner(
            [call_reply(("c1", "list_windows", "{}"))],
            client=client,
        )
        runner.start()
        runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual(received[-1].state, "failed")
        self.assertEqual(received[-1].title, TITLE_UNEXPECTED)
        self.assertEqual(TITLE_UNEXPECTED, "Something went wrong")
        self.assertEqual(client.close_count, 1)

    def test_unexpected_policy_error_emits_failed_and_closes(self):
        client = FakeClient()
        with mock.patch(
            "bridge.task_session.TaskPolicy",
            side_effect=RuntimeError("policy boom"),
        ):
            runner, stepper, client, updates = make_runner(
                [done_reply()],
                client=client,
            )
            runner.start()
            runner.join(5.0)
        received = updates.snapshot()
        self.assertEqual(received[-1].state, "failed")
        self.assertEqual(received[-1].title, TITLE_UNEXPECTED)
        self.assertIn("policy boom", received[-1].detail)
        self.assertEqual(client.close_count, 1)

    def test_confirm_wait_does_not_count_toward_time_budget(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": ["ctrl", "enter"]}')),
                done_reply("Finished."),
            ],
            max_seconds=0.1,
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        time.sleep(0.25)
        runner.approve(True)
        runner.join(5.0)
        self.assertEqual(
            [u.state for u in updates.snapshot()],
            ["confirm", "working", "done"],
        )
        self.assertEqual(
            client.calls,
            [("hotkey", {**AT, "keys": ["ctrl", "enter"], "delivery_mode": "background"})],
        )
        self.assertEqual(client.close_count, 1)

    def test_stop_returns_quickly_with_slow_client_close(self):
        class SlowCloseClient(FakeClient):
            def close(self):
                time.sleep(1.0)
                super().close()

        client = SlowCloseClient()
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": ["ctrl", "enter"]}')),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        started = time.monotonic()
        runner.stop()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.2)
        self.assertTrue(client.close_event.wait(2.0))
        self.assertEqual(client.close_count, 1)
        runner.join(5.0)
        self.assertEqual(client.close_count, 1)
        self.assertEqual(
            [u.state for u in updates.snapshot()], ["confirm", "stopped"]
        )

    def test_stop_starts_closer_before_join_can_see_it(self):
        class SlowCloseClient(FakeClient):
            def close(self):
                time.sleep(0.8)
                super().close()

        client = SlowCloseClient()
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": ["ctrl", "enter"]}')),
                done_reply(),
            ],
            client=client,
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        runner.stop()
        closer = runner._close_thread
        self.assertIsNotNone(closer)
        self.assertTrue(closer.is_alive())
        runner.join(5.0)
        self.assertFalse(closer.is_alive())
        self.assertEqual(client.close_count, 1)

    def test_join_before_start_does_not_raise(self):
        runner, stepper, client, updates = make_runner([done_reply("ok")])
        runner.join(1.0)
        self.assertEqual(stepper.calls, [])
        runner.start()
        runner.join(5.0)
        self.assertEqual([u.state for u in updates.snapshot()], ["done"])


def note_messages(messages):
    return [m for m in messages if m.get("role") == "user" and isinstance(m.get("content"), str)]


class TaskRunnerUserTests(unittest.TestCase):
    """The user talks to a running task: notes change it, and it can wait for the user."""

    def test_note_during_a_step_skips_its_actions_and_reaches_the_model(self):
        entered, release = threading.Event(), threading.Event()
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "launch_app", '{"urls": ["https://openai.com"]}')),
                done_reply("Compared with Mistral."),
            ],
            gates={0: (entered, release)},
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        self.assertTrue(runner.add_note("compare with Mistral instead"))
        release.set()
        runner.join(5.0)
        self.assertEqual(client.calls, [])
        messages = stepper.calls[1]["messages"]
        self.assertEqual(messages[1], {"role": "tool", "tool_call_id": "c1", "content": NOTE_SKIP_TEXT})
        self.assertEqual(messages[-1]["content"], NOTE_TEXT.format("compare with Mistral instead"))
        received = updates.snapshot()
        noted = [u for u in received if ("You: compare with Mistral instead", True) in u.steps]
        self.assertTrue(noted)
        self.assertEqual(received[-1].state, "done")

    def test_note_gives_the_new_direction_a_fresh_step_budget(self):
        entered, release = threading.Event(), threading.Event()
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("a1", "get_window_state", '{"pid": 1, "window_id": 2}')),
                call_reply(("b1", "get_window_state", '{"pid": 1, "window_id": 3}')),
                call_reply(("c1", "get_window_state", '{"pid": 1, "window_id": 4}')),
                done_reply("Done."),
            ],
            gates={1: (entered, release)},
            max_steps=1,
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        runner.add_note("look at the other window")
        release.set()
        runner.join(5.0)
        self.assertEqual(
            [args.get("window_id") for _name, args in client.calls], [2, 4]
        )
        self.assertEqual(updates.snapshot()[-1].state, "done")

    def test_ask_user_waits_for_continue(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("q1", ASK_USER, '{"question": "Accept the ICPM notice, then continue."}')),
                done_reply("Done."),
            ]
        )
        runner.start()
        received = updates.wait_for(lambda items: any(u.state == "waiting" for u in items))
        waiting = [u for u in received if u.state == "waiting"][0]
        self.assertEqual(waiting.title, "Accept the ICPM notice, then continue.")
        self.assertEqual(len(stepper.calls), 1)
        runner.resume()
        runner.join(5.0)
        self.assertEqual(client.calls, [])
        reply = stepper.calls[1]["messages"][1]
        self.assertEqual(reply, {"role": "tool", "tool_call_id": "q1", "content": CONTINUE_TEXT})
        self.assertEqual([u.state for u in updates.snapshot()], ["waiting", "working", "done"])

    def test_spoken_answer_resumes_the_wait_as_the_tool_reply(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("q1", ASK_USER, '{"question": "Which account?"}')),
                done_reply("Done."),
            ]
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "waiting" for u in items))
        self.assertTrue(runner.add_note("the work one"))
        runner.join(5.0)
        messages = stepper.calls[1]["messages"]
        self.assertEqual(messages[1]["content"], ANSWER_TEXT.format("the work one"))
        self.assertEqual(note_messages(messages), [])

    def test_ask_user_is_offered_and_not_counted_as_an_action(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("q1", ASK_USER, '{"question": "Sign in, then continue."}')),
                call_reply(("a1", "get_window_state", '{"pid": 1, "window_id": 2}')),
                done_reply("Done."),
            ],
            max_steps=1,
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "waiting" for u in items))
        runner.resume()
        runner.join(5.0)
        names = [tool["function"]["name"] for tool in stepper.calls[0]["tools"]]
        self.assertIn(ASK_USER, names)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(updates.snapshot()[-1].state, "done")

    def test_stop_while_waiting_ends_the_task(self):
        runner, stepper, client, updates = make_runner(
            [call_reply(("q1", ASK_USER, '{"question": "Accept it?"}')), done_reply()]
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "waiting" for u in items))
        runner.stop()
        runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].state, "stopped")
        self.assertEqual(len(stepper.calls), 1)

    def test_note_during_a_confirmation_keeps_the_question_on_the_card(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "hotkey", '{"pid": 4, "window_id": 9, "keys": ["ctrl", "enter"]}')),
                done_reply("Sent."),
            ]
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        count = len(updates.snapshot())
        self.assertTrue(runner.add_note("and cc my manager"))
        self.assertEqual(len(updates.snapshot()), count)
        runner.approve(True)
        runner.join(5.0)
        messages = stepper.calls[1]["messages"]
        self.assertEqual(messages[-1]["content"], NOTE_TEXT.format("and cc my manager"))

    def test_a_note_during_the_final_reply_is_still_followed(self):
        entered, release = threading.Event(), threading.Event()
        runner, stepper, client, updates = make_runner(
            [done_reply("Notepad is open."), done_reply("Saved it too.")],
            gates={0: (entered, release)},
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        self.assertTrue(runner.add_note("save it as well"))
        release.set()
        runner.join(5.0)
        self.assertEqual(len(stepper.calls), 2)
        last = stepper.calls[1]["messages"]
        self.assertEqual(last[0], {"role": "assistant", "content": "Notepad is open."})
        self.assertEqual(last[1]["content"], NOTE_TEXT.format("save it as well"))
        self.assertEqual(updates.snapshot()[-1].title, "Saved it too.")

    def test_a_note_during_the_wrap_up_gets_a_new_budget(self):
        entered, release = threading.Event(), threading.Event()
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("a1", "get_window_state", '{"pid": 1, "window_id": 2}')),
                call_reply(("b1", "get_window_state", '{"pid": 1, "window_id": 3}')),
                done_reply("Partial."),
                call_reply(("c1", "get_window_state", '{"pid": 1, "window_id": 4}')),
                done_reply("Done with the note."),
            ],
            gates={2: (entered, release)},
            max_steps=1,
        )
        runner.start()
        self.assertTrue(entered.wait(5.0))
        runner.add_note("save it first")
        release.set()
        runner.join(5.0)
        self.assertEqual([args.get("window_id") for _name, args in client.calls], [2, 4])
        self.assertEqual(updates.snapshot()[-1].title, "Done with the note.")

    def test_note_after_the_end_is_refused(self):
        runner, stepper, client, updates = make_runner([done_reply("ok")])
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner.add_note("one more thing"))


TYPED = ("Model report", "notes v2", "old", "setup", "missing")


def found_file(text, since, typed):
    saved = saved_file(text, since, typed)
    return saved[1] if saved else None


class TaskOutputTests(unittest.TestCase):
    """What a finished task made, so the card can open it."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.dir = self.folder.name
        self.addCleanup(self.folder.cleanup)

    def write(self, name, age=0.0):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def test_a_document_named_in_the_result_is_found(self):
        path = self.write("Model report.docx")
        text = f"I saved the report to {path}."
        self.assertEqual(found_file(text, time.time() - 60, TYPED), path)

    def test_a_path_among_other_words_and_dots_is_found(self):
        path = self.write("notes v2.txt")
        text = f"Done. See {path}, which has the list. Also checked C:\\nowhere\\a.pdf"
        self.assertEqual(found_file(text, time.time() - 60, TYPED), path)

    def test_a_path_before_punctuation_or_markdown_is_found(self):
        path = self.write("Model report.docx")
        for text in (f"Saved {path}!", f"Saved {path}?", f"Saved `{path}`.", f"Saved **{path}**"):
            with self.subTest(text=text):
                self.assertEqual(found_file(text, time.time() - 60, TYPED), path)

    def test_a_file_the_task_never_named_is_not_offered(self):
        path = self.write("invoice.pdf")
        self.assertIsNone(found_file(f"Open {path}", time.time() - 60, ("shopping list",)))
        report = self.write("report.txt")
        self.assertIsNone(found_file(f"Saved {report}", time.time() - 60, ("this is a reporting tool",)))
        self.assertIsNone(found_file(f"Saved {report}", time.time() - 60, ("see the report below",)))

    def test_a_path_with_the_wrong_user_folder_is_found_in_the_real_one(self):
        path = self.write("ptest-list.txt")
        text = "Saved it at C:\\Users\\Display Name\\Documents\\ptest-list.txt"
        with mock.patch("bridge.task_session._user_folders", return_value={"documents": [self.dir]}):
            self.assertEqual(found_file(text, time.time() - 60, ("ptest-list",)), path)
        with mock.patch("bridge.task_session._user_folders", return_value={"desktop": [self.dir]}):
            self.assertIsNone(found_file(text, time.time() - 60, ("ptest-list",)))

    def test_the_name_typed_in_a_save_box_or_as_a_full_path_counts(self):
        path = self.write("report.txt")
        for typed in ("report", "Report.txt", f"{self.dir}\\report.txt", "  report  "):
            with self.subTest(typed=typed):
                self.assertEqual(found_file(f"Saved {path}", time.time() - 60, (typed,)), path)

    def test_a_file_older_than_the_task_is_not_offered(self):
        path = self.write("old.docx", age=3600)
        self.assertIsNone(found_file(f"Saved to {path}", time.time() - 60, TYPED))

    def test_a_program_is_never_offered(self):
        path = self.write("setup.exe")
        self.assertIsNone(found_file(f"Saved to {path}", time.time() - 60, TYPED))

    def test_a_missing_file_is_not_offered(self):
        missing = os.path.join(self.dir, "missing.docx")
        self.assertIsNone(found_file(f"Saved to {missing}", time.time() - 60, TYPED))

    def test_an_app_window_the_task_wrote_in_is_shown_by_its_app_name(self):
        with mock.patch("bridge.task_session.window_title", return_value="*shopping list - Notepad"), \
             mock.patch("bridge.task_session.window_program", return_value="notepad"):
            self.assertEqual(written_window(42), TaskOutput("window", 42, "Show Notepad"))

    def test_a_browser_window_or_a_closed_one_is_not_shown(self):
        with mock.patch("bridge.task_session.window_title", return_value="Results - Google Chrome"), \
             mock.patch("bridge.task_session.window_program", return_value="chrome"):
            self.assertIsNone(written_window(42))
        with mock.patch("bridge.task_session.window_title", return_value=""):
            self.assertIsNone(written_window(42))
        with mock.patch("bridge.task_session.window_title", return_value="Results - Google Chrome"), \
             mock.patch("bridge.task_session.window_program", return_value=""):
            self.assertIsNone(written_window(42))

    def test_a_long_app_name_gets_a_short_label(self):
        with mock.patch("bridge.task_session.window_title", return_value="Doc - A Very Long Application Name"), \
             mock.patch("bridge.task_session.window_program", return_value="longapp"):
            self.assertEqual(written_window(7).label, "Show window")

    def test_the_finished_update_carries_the_window_the_task_typed_in(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("t1", "type_text", '{"pid": 5, "window_id": 77, "text": "eggs"}')),
                done_reply("The list is in Notepad."),
            ]
        )
        found = TaskOutput("window", 77, "Show Notepad")
        with mock.patch("bridge.task_session.written_window", return_value=found) as lookup:
            runner.start()
            runner.join(5.0)
        lookup.assert_called_with(77)
        self.assertEqual(updates.snapshot()[-1].output, found)

    def test_a_closed_save_dialog_falls_back_to_the_document_window(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("t1", "type_text", '{"pid": 5, "window_id": 77, "text": "eggs"}')),
                call_reply(("t2", "set_value", '{"pid": 5, "window_id": 88, "value": "list"}')),
                done_reply("Saved."),
            ]
        )
        shown = {77: TaskOutput("window", 77, "Show Notepad"), 88: None}
        with mock.patch("bridge.task_session.written_window", side_effect=shown.get):
            runner.start()
            runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].output, shown[77])

    def test_a_window_where_the_task_pressed_keys_can_be_shown(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("h1", "hotkey", '{"pid": 5, "window_id": 77, "keys": ["ctrl", "s"]}')),
                done_reply("Saved."),
            ]
        )
        found = TaskOutput("window", 77, "Show Notepad")
        with mock.patch("bridge.task_session.written_window", return_value=found) as lookup:
            runner.start()
            runner.join(5.0)
        lookup.assert_called_with(77)

    def test_a_saved_file_wins_over_the_window(self):
        path = self.write("list.txt")
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("t1", "type_text", '{"pid": 5, "window_id": 77, "text": "list"}')),
                done_reply(f"Saved the list to {path}"),
            ]
        )
        with mock.patch("bridge.task_session.written_window", return_value=None):
            runner.start()
            runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].output, TaskOutput("file", path, "Open list.txt"))

    def finish_in(self, title, typed, reply):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("t1", "type_text", json.dumps({"pid": 5, "window_id": 77, "text": typed}))),
                done_reply(reply),
            ]
        )
        with mock.patch("bridge.task_session._user_folders", return_value={"documents": [self.dir]}), \
                mock.patch("bridge.task_session.window_title", return_value=title), \
                mock.patch("bridge.task_session.window_program", return_value="notepad"):
            runner.start()
            runner.join(5.0)
        return updates.snapshot()[-1].output

    def test_a_file_named_only_in_the_window_title_is_opened(self):
        path = self.write("Trip List.txt")
        output = self.finish_in("Trip List.txt - Notepad", "Trip List", "Saved it in your Documents.")
        self.assertEqual(output, TaskOutput("file", path, "Open file"))

    def test_a_title_without_the_extension_finds_the_document(self):
        path = self.write("Cloud Report .docx")
        output = self.finish_in("Cloud Report  - Word", "Cloud Report ", "The report is saved.")
        self.assertEqual(output, TaskOutput("file", path, "Open file"))

    def test_an_unsaved_or_untyped_title_shows_the_window(self):
        self.write("Trip List.txt")
        for title, typed in (("*Untitled - Notepad", "eggs"), ("Trip List.txt - Notepad", "eggs")):
            with self.subTest(title=title, typed=typed):
                output = self.finish_in(title, typed, "Done.")
                self.assertEqual(output, TaskOutput("window", 77, "Show Notepad"))

    def test_an_old_file_with_the_title_name_shows_the_window(self):
        self.write("Trip List.txt", age=3600)
        output = self.finish_in("Trip List.txt - Notepad", "Trip List", "Done.")
        self.assertEqual(output, TaskOutput("window", 77, "Show Notepad"))

    def test_a_guessed_folder_in_the_reply_shows_the_real_one(self):
        path = self.write("list.txt")
        guessed = "C:\\Users\\YourName\\Documents\\list.txt"
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("t1", "type_text", '{"pid": 5, "window_id": 77, "text": "list"}')),
                done_reply(f"Saved the list.\nThe file is at {guessed}."),
            ]
        )
        with mock.patch("bridge.task_session._user_folders", return_value={"documents": [self.dir]}):
            runner.start()
            runner.join(5.0)
        final = updates.snapshot()[-1]
        self.assertEqual(final.output, TaskOutput("file", path, "Open list.txt"))
        self.assertIn(path, f"{final.title}\n{final.detail}")
        self.assertNotIn("YourName", f"{final.title}\n{final.detail}")


class TaskRunnerWindowTests(unittest.TestCase):
    def test_a_window_that_opens_is_named_in_the_result(self):
        desktop = [
            {1: (4, "Mine")},
            {1: (4, "Mine"), 2: (5, "ICPM Notification - Google Chrome")},
        ]
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("l1", "launch_app", '{"urls": ["https://chatgpt.com"]}')),
                call_reply(("g1", "get_window_state", '{"pid": 5, "window_id": 2}')),
                done_reply("Done."),
            ]
        )
        calls = []

        def top_windows():
            calls.append(1)
            return desktop[0] if len(calls) == 1 else desktop[1]

        with mock.patch("bridge.task_session.top_windows", side_effect=top_windows):
            runner.start()
            runner.join(5.0)
        launched = stepper.calls[1]["messages"][-1]["content"]
        self.assertIn('New window: "ICPM Notification - Google Chrome" pid=5 window_id=2', launched)
        looked = stepper.calls[2]["messages"][-1]["content"]
        self.assertNotIn("New window", looked)

    def test_an_opened_app_comes_to_the_front(self):
        desktop = [{1: (4, "Mine")}, {1: (4, "Mine"), 2: (5, "Untitled - Notepad")}]
        calls = []

        def top_windows():
            calls.append(1)
            return desktop[0] if len(calls) == 1 else desktop[1]

        runner, stepper, client, updates = make_runner(
            [call_reply(("l1", "launch_app", '{"name": "Notepad"}')), done_reply("Done.")],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", side_effect=top_windows):
            runner.start()
            runner.join(5.0)
        self.assertIn(("bring_to_front", {"pid": 5, "window_id": 2}), client.calls)

    def test_a_page_opened_as_a_tab_is_named_and_shown(self):
        desktop = [
            {1: (4, "Inbox - Google Chrome")},
            {1: (4, "Weather Jakarta - Google Search - Google Chrome")},
        ]
        calls = []

        def top_windows():
            calls.append(1)
            return desktop[0] if len(calls) == 1 else desktop[1]

        runner, stepper, client, updates = make_runner(
            [
                call_reply(("l1", "launch_app", '{"urls": ["https://www.google.com/search?q=weather"]}')),
                done_reply("Done."),
            ],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", side_effect=top_windows), \
             mock.patch("bridge.task_session.window_program", return_value="chrome"):
            runner.start()
            runner.join(5.0)
        launched = stepper.calls[1]["messages"][-1]["content"]
        self.assertIn('Opened in: "Weather Jakarta - Google Search - Google Chrome" pid=4 window_id=1', launched)
        self.assertIn(("bring_to_front", {"pid": 4, "window_id": 1}), client.calls)

    def test_typing_in_word_happens_in_front(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("t1", "type_text", '{"pid": 7, "window_id": 3, "text": "Memo"}')),
                done_reply("Done."),
            ],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={3: (7, "Document1 - Word")}), \
             mock.patch("bridge.task_session.window_program", return_value="winword"), \
             mock.patch("bridge.task_session.front_window", return_value={"pid": 4, "window_id": 1}):
            runner.start()
            runner.join(5.0)
        self.assertEqual(
            client.calls,
            [
                ("bring_to_front", {"pid": 7, "window_id": 3}),
                ("type_text", {"pid": 7, "window_id": 3, "text": "Memo", "delivery_mode": "foreground"}),
            ],
        )

    def test_ctrl_s_in_word_is_pressed_in_front(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("h1", "hotkey", '{"pid": 7, "window_id": 3, "keys": ["ctrl", "s"]}')),
                done_reply("Done."),
            ],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={3: (7, "Memo - Word")}), \
             mock.patch("bridge.task_session.window_program", return_value="winword"), \
             mock.patch("bridge.task_session.front_window", return_value={"pid": 7, "window_id": 3}):
            runner.start()
            runner.join(5.0)
        self.assertEqual(
            client.calls,
            [("hotkey", {"pid": 7, "window_id": 3, "keys": ["ctrl", "s"], "delivery_mode": "foreground"})],
        )

    def test_a_background_task_leaves_the_opened_app_behind(self):
        desktop = [{1: (4, "Mine")}, {1: (4, "Mine"), 2: (5, "Untitled - Notepad")}]
        calls = []

        def top_windows():
            calls.append(1)
            return desktop[0] if len(calls) == 1 else desktop[1]

        runner, stepper, client, updates = make_runner(
            [call_reply(("l1", "launch_app", '{"name": "Notepad"}')), done_reply("Done.")],
            background=True,
        )
        with mock.patch("bridge.task_session.top_windows", side_effect=top_windows), \
             mock.patch("bridge.task_session.front_window", return_value={"pid": 4, "window_id": 1}):
            runner.start()
            runner.join(5.0)
        self.assertNotIn(("bring_to_front", {"pid": 5, "window_id": 2}), client.calls)

    def test_a_browser_whose_program_cannot_be_read_is_still_protected(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("h1", "hotkey", '{"pid": 4, "window_id": 1, "keys": ["ctrl", "t"]}')),
                done_reply("Done."),
            ],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={1: (4, "Inbox - Google Chrome")}), \
             mock.patch("bridge.task_session.window_program", return_value=""):
            runner.start()
            runner.join(5.0)
        self.assertEqual(client.calls, [])

    def test_a_reused_window_id_is_a_new_window(self):
        desktop = [{500: (40, "Inbox - Google Chrome")}, {500: (50, "Task - Google Chrome")}]
        calls = []

        def top_windows():
            calls.append(1)
            return desktop[0] if len(calls) == 1 else desktop[1]

        runner, stepper, client, updates = make_runner(
            [
                call_reply(("g1", "get_window_state", '{"pid": 50, "window_id": 500}')),
                call_reply(("h1", "hotkey", '{"pid": 50, "window_id": 500, "keys": ["ctrl", "t"]}')),
                done_reply("Done."),
            ],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", side_effect=top_windows), \
             mock.patch("bridge.task_session.window_program", return_value="chrome"):
            runner.start()
            runner.join(5.0)
        self.assertIn('New window: "Task - Google Chrome" pid=50 window_id=500', stepper.calls[1]["messages"][-1]["content"])
        self.assertEqual([name for name, _args in client.calls], ["get_window_state", "hotkey"])

    def test_a_failed_launch_does_not_wait_for_windows(self):
        client = FakeClient(results=[ToolResult("failed", None, True)])
        runner, stepper, client, updates = make_runner(
            [call_reply(("l1", "launch_app", '{"name": "Notepad"}')), done_reply("No.")],
            client=client,
        )
        with mock.patch("bridge.task_session.LAUNCH_SETTLE_SECONDS", 5.0):
            started = time.monotonic()
            runner.start()
            runner.join(10.0)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_the_users_browser_window_keeps_its_tabs(self):
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("h1", "hotkey", '{"pid": 4, "window_id": 1, "keys": ["ctrl", "t"]}')),
                done_reply("Done."),
            ],
            background=False,
        )
        with mock.patch("bridge.task_session.top_windows", return_value={1: (4, "Inbox - Google Chrome")}), \
             mock.patch("bridge.task_session.window_program", return_value="chrome"):
            runner.start()
            runner.join(5.0)
        self.assertEqual(client.calls, [])
        self.assertIn("open before the task", stepper.calls[1]["messages"][-1]["content"])


if __name__ == "__main__":
    unittest.main()
