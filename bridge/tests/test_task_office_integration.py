import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import copy
import threading
import time
import unittest
from unittest import mock

from bridge import task_controller as tc
from bridge.task_cua import ToolResult
from bridge.task_session import (
    ASK_USER,
    DECLINED_TEXT,
    TaskOutput,
    TaskRunner,
    TaskUpdate,
)
from bridge.workbench import WORKBENCH_TOOLS, WorkbenchToolResult


# -- helpers ----------------------------------------------------------------


def tool_def(name):
    return {
        "name": name,
        "description": name,
        "inputSchema": {"type": "object", "properties": {}},
    }


CUA_TOOLS = [
    tool_def(name)
    for name in (
        "list_windows",
        "get_window_state",
        "click",
        "type_text",
        "launch_app",
    )
]


class FakeStepper:
    def __init__(self, replies=None):
        self.replies = list(replies or [])
        self.calls = []
        self.cancelled = False

    def step(self, goal, background, messages, tools):
        self.calls.append(
            {
                "goal": goal,
                "background": background,
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
            }
        )
        if not self.replies:
            raise RuntimeError("no scripted replies left")
        return copy.deepcopy(self.replies.pop(0))

    def cancel(self):
        self.cancelled = True


class FakeClient:
    def __init__(self, tools=None, results=None, start_error=None):
        self.raw_tools = tools if tools is not None else CUA_TOOLS
        self.results = list(results or [])
        self.start_error = start_error
        self.calls = []
        self.started = False
        self.close_count = 0

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def tools(self):
        return copy.deepcopy(self.raw_tools)

    def call(self, name, arguments):
        self.calls.append((name, copy.deepcopy(arguments)))
        if self.results:
            return self.results.pop(0)
        return ToolResult("ok", None, False)

    def close(self):
        self.close_count += 1

    def kill(self):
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


class FakeWorkbench:
    """A duck-typed TaskWorkbench with scripted tool results."""

    def __init__(
        self,
        *,
        active_doc=None,
        selected_skills=None,
        results=None,
        consent_title="Let Passport run scripts on Q3 sales.xlsx?",
        consent_detail="Scripts can access only this file.",
        best_output=None,
        needs_consent=True,
    ):
        self.active_doc = active_doc
        self.selected_skills = selected_skills
        self.results = list(results or [])
        self.consent_title = consent_title
        self.consent_detail = consent_detail
        self.best_output = best_output
        self._needs_consent = needs_consent
        self.script_consented = False
        self.consent_calls = 0
        self.grant_calls = 0
        self.executed = []
        self.killed = 0
        self.context_calls = []

    def tool_defs(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": name,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name in WORKBENCH_TOOLS
        ]

    def context_message(self, goal):
        self.context_calls.append(goal)
        return f"Workbench context for: {goal}"

    def needs_script_consent(self, tool_name):
        return self._needs_consent and tool_name == "run_script" and not self.script_consented

    def grant_script_consent(self):
        self.grant_calls += 1
        self.script_consented = True

    def consent_prompt(self):
        self.consent_calls += 1
        return self.consent_title, self.consent_detail

    def label(self, tool_name, arguments):
        if tool_name == "run_script":
            return "Running script"
        if tool_name == "read_skill":
            return "Reading skill"
        if tool_name == "render":
            return "Rendering"
        return tool_name

    def execute(self, tool_name, arguments):
        self.executed.append((tool_name, copy.deepcopy(arguments)))
        if self.results:
            return self.results.pop(0)
        return WorkbenchToolResult(text="ok")

    def kill_running(self):
        self.killed += 1

    def best_output_file(self, reply_text=""):
        return self.best_output


def make_runner(
    replies,
    *,
    workbench=None,
    client=None,
    client_factory=None,
    background=False,
    goal="Make a deck",
    max_steps=40,
    max_seconds=300.0,
    clock=time.monotonic,
):
    stepper = FakeStepper(replies)
    updates = Updates()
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
        workbench=workbench,
    )
    return runner, stepper, client, updates


def _tool_names(tools):
    return [item["function"]["name"] for item in tools]


def _image_count(messages):
    count = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    count += 1
    return count


# -- TaskRunner integration -------------------------------------------------


class TaskRunnerWorkbenchToolsTests(unittest.TestCase):
    def test_workbench_tools_combine_with_cua_and_ask_user(self):
        workbench = FakeWorkbench()
        runner, stepper, client, updates = make_runner(
            [done_reply("Finished.")],
            workbench=workbench,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        names = _tool_names(stepper.calls[0]["tools"])
        self.assertEqual(names, sorted(names))
        self.assertIn("click", names)
        self.assertIn(ASK_USER, names)
        for name in WORKBENCH_TOOLS:
            self.assertIn(name, names)
        # The workbench context message is the first message.
        first_messages = stepper.calls[0]["messages"]
        self.assertEqual(first_messages[0]["role"], "user")
        self.assertEqual(first_messages[0]["content"], "Workbench context for: Make a deck")
        self.assertEqual(workbench.context_calls, ["Make a deck"])

    def test_workbench_only_mode_when_client_unavailable(self):
        workbench = FakeWorkbench()

        def broken_factory():
            raise RuntimeError("no cua driver")

        runner, stepper, client, updates = make_runner(
            [done_reply("Did it without Cua.")],
            workbench=workbench,
            client_factory=broken_factory,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        received = updates.snapshot()
        self.assertEqual(received[-1].state, "done")
        names = _tool_names(stepper.calls[0]["tools"])
        self.assertIn("run_script", names)
        self.assertNotIn("click", names)

    def test_workbench_only_mode_when_client_start_raises(self):
        workbench = FakeWorkbench()
        client = FakeClient(start_error=RuntimeError("driver crashed"))
        runner, stepper, client, updates = make_runner(
            [done_reply("Did it.")],
            workbench=workbench,
            client=client,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertEqual(updates.snapshot()[-1].state, "done")
        self.assertEqual(client.close_count, 1)

    def test_client_failure_without_workbench_still_fails(self):
        def broken_factory():
            raise RuntimeError("no cua driver")

        runner, stepper, client, updates = make_runner(
            [done_reply("never")],
            workbench=None,
            client_factory=broken_factory,
        )
        runner.start()
        runner.join(5.0)
        self.assertEqual(updates.snapshot()[-1].state, "failed")


class TaskRunnerConsentTests(unittest.TestCase):
    def test_one_consent_card_for_two_scripts_and_no_reprompt(self):
        workbench = FakeWorkbench(
            results=[
                WorkbenchToolResult(text="script one output"),
                WorkbenchToolResult(text="script two output"),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "run_script", '{"code": "print(1)"}')),
                call_reply(("c2", "run_script", '{"code": "print(2)"}')),
                done_reply("All done."),
            ],
            workbench=workbench,
        )
        runner.start()

        # First run_script: one confirm card appears.
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        confirm_updates = [u for u in updates.snapshot() if u.state == "confirm"]
        self.assertEqual(len(confirm_updates), 1)
        self.assertEqual(confirm_updates[0].title, "Let Passport run scripts on Q3 sales.xlsx?")
        self.assertEqual(workbench.consent_calls, 1)

        # Approve once; the second run_script must not prompt again.
        runner.approve(True)
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        confirm_updates = [u for u in updates.snapshot() if u.state == "confirm"]
        self.assertEqual(len(confirm_updates), 1)
        self.assertEqual(workbench.consent_calls, 1)
        self.assertEqual(workbench.grant_calls, 1)
        self.assertEqual([name for name, _ in workbench.executed], ["run_script", "run_script"])
        self.assertEqual(updates.snapshot()[-1].state, "done")

    def test_declined_script_is_not_executed(self):
        workbench = FakeWorkbench(
            results=[WorkbenchToolResult(text="should not run")]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "run_script", '{"code": "print(1)"}')),
                done_reply("Stopped."),
            ],
            workbench=workbench,
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        runner.approve(False)
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertEqual(workbench.executed, [])
        self.assertEqual(workbench.grant_calls, 0)
        # The model is told the action was declined.
        tool_messages = [
            m for m in stepper.calls[1]["messages"] if m.get("role") == "tool"
        ]
        self.assertTrue(any(m["content"] == DECLINED_TEXT for m in tool_messages))

    def test_stop_while_confirming_ends_task(self):
        workbench = FakeWorkbench()
        runner, stepper, client, updates = make_runner(
            [call_reply(("c1", "run_script", '{"code": "print(1)"}'))],
            workbench=workbench,
        )
        runner.start()
        updates.wait_for(lambda items: any(u.state == "confirm" for u in items))
        runner.stop()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertEqual(workbench.executed, [])


class TaskRunnerImageTests(unittest.TestCase):
    def test_render_images_replace_older_and_stay_at_three(self):
        # Each render returns exactly 3 images; after two renders the older set
        # must be replaced so no more than 3 images ever reach the stepper.
        def images(n):
            return tuple(("image/jpeg", "QUJD") for _ in range(n))

        workbench = FakeWorkbench(
            results=[
                WorkbenchToolResult(text="render 1", images=images(3)),
                WorkbenchToolResult(text="render 2", images=images(3)),
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "render", '{"path": "deck.pptx"}')),
                call_reply(("c2", "render", '{"path": "deck.pptx"}')),
                done_reply("Done."),
            ],
            workbench=workbench,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        # The final step call (index 2) sees at most 3 images.
        for call in stepper.calls:
            self.assertLessEqual(_image_count(call["messages"]), 3)

    def test_render_caps_images_at_three(self):
        workbench = FakeWorkbench(
            results=[
                WorkbenchToolResult(
                    text="render",
                    images=tuple(("image/jpeg", "QUJD") for _ in range(5)),
                )
            ]
        )
        runner, stepper, client, updates = make_runner(
            [
                call_reply(("c1", "render", '{"path": "deck.pptx"}')),
                done_reply("Done."),
            ],
            workbench=workbench,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertLessEqual(_image_count(stepper.calls[1]["messages"]), 3)


class TaskRunnerOutputTests(unittest.TestCase):
    def _run_with_output(self, path):
        workbench = FakeWorkbench(best_output=path)
        runner, stepper, client, updates = make_runner(
            [done_reply("Saved the file.")],
            workbench=workbench,
        )
        runner.start()
        runner.join(5.0)
        self.assertFalse(runner._thread.is_alive())
        return updates.snapshot()[-1]

    def test_pptx_output_surfaces_as_open_file(self):
        final = self._run_with_output("C:\\work\\deck.pptx")
        self.assertEqual(final.state, "done")
        self.assertIsInstance(final.output, TaskOutput)
        self.assertEqual(final.output.kind, "file")
        self.assertEqual(final.output.target, "C:\\work\\deck.pptx")
        self.assertTrue(final.output.label.startswith("Open "))

    def test_drawio_output_surfaces_as_open_file(self):
        final = self._run_with_output("C:\\work\\diagram.drawio")
        self.assertEqual(final.output.kind, "file")
        self.assertEqual(final.output.target, "C:\\work\\diagram.drawio")

    def test_xlsx_output_surfaces_as_open_file(self):
        final = self._run_with_output("C:\\work\\book.xlsx")
        self.assertEqual(final.output.kind, "file")
        self.assertEqual(final.output.target, "C:\\work\\book.xlsx")


# -- TaskController routing -------------------------------------------------


class FakeWorkbenchForController:
    def __init__(self, active_doc=None, selected_skills=None):
        self.active_doc = active_doc
        self.selected_skills = selected_skills


class FakeDocumentRunner:
    def __init__(self, goal, **kwargs):
        self.goal = goal
        self.kwargs = kwargs
        self.started = 0

    def start(self):
        self.started += 1

    def stop(self):
        pass

    def approve(self, allowed):
        pass

    def add_note(self, text):
        return False

    def resume(self):
        pass


class FakeTaskRunner:
    def __init__(self, goal, **kwargs):
        self.goal = goal
        self.kwargs = kwargs
        self.started = 0

    def start(self):
        self.started += 1

    def stop(self):
        pass

    def approve(self, allowed):
        pass

    def add_note(self, text):
        return False

    def resume(self):
        pass


class ControllerHarness:
    def __init__(self):
        self.runners = []
        self.claude_runners = []
        self.events = []

    def build(
        self,
        *,
        exe="minutes.exe",
        cua="cua-driver.exe",
        workbench_factory=None,
        doc_engine=None,
        claude_exe=None,
    ):
        def runner_factory(goal, **kwargs):
            runner = FakeTaskRunner(goal, **kwargs)
            self.runners.append(runner)
            return runner

        def claude_runner_factory(goal, **kwargs):
            runner = FakeDocumentRunner(goal, **kwargs)
            self.claude_runners.append(runner)
            return runner

        return tc.TaskController(
            None,
            1.0,
            exe=exe,
            post=lambda work: work(),
            load_consent=lambda: True,
            save_consent=lambda value: None,
            on_event=lambda name, number: self.events.append((name, number)),
            panel_factory=lambda root, scale: None,
            runner_factory=runner_factory,
            cua_path=cua,
            workbench_factory=workbench_factory,
            doc_engine=doc_engine,
            claude_exe=claude_exe,
            claude_runner_factory=claude_runner_factory,
        )


class TaskControllerRoutingTests(unittest.TestCase):
    def test_document_task_routes_to_claude_when_enabled_and_installed(self):
        harness = ControllerHarness()
        workbench = FakeWorkbenchForController()
        controller = harness.build(
            workbench_factory=lambda goal: workbench,
            doc_engine=lambda: "claude",
            claude_exe=lambda: "C:\\claude\\claude.exe",
        )
        controller.start("Clean up this Excel workbook", False)
        self.assertEqual(len(harness.claude_runners), 1)
        self.assertEqual(harness.runners, [])
        runner = harness.claude_runners[0]
        self.assertEqual(runner.kwargs["claude_exe"], "C:\\claude\\claude.exe")
        self.assertIs(runner.kwargs["workbench"], workbench)

    def test_deepseek_is_default_even_for_document_task(self):
        harness = ControllerHarness()
        workbench = FakeWorkbenchForController()
        controller = harness.build(
            workbench_factory=lambda goal: workbench,
            doc_engine=lambda: "deepseek",
            claude_exe=lambda: "C:\\claude\\claude.exe",
        )
        controller.start("Clean up this Excel workbook", False)
        self.assertEqual(harness.claude_runners, [])
        self.assertEqual(len(harness.runners), 1)

    def test_claude_missing_keeps_document_task_on_deepseek(self):
        harness = ControllerHarness()
        workbench = FakeWorkbenchForController()
        controller = harness.build(
            workbench_factory=lambda goal: workbench,
            doc_engine=lambda: "claude",
            claude_exe=lambda: None,
        )
        controller.start("Clean up this Excel workbook", False)
        self.assertEqual(harness.claude_runners, [])
        self.assertEqual(len(harness.runners), 1)

    def test_browser_task_stays_on_deepseek_even_with_claude_on(self):
        harness = ControllerHarness()
        workbench = FakeWorkbenchForController()
        controller = harness.build(
            workbench_factory=lambda goal: workbench,
            doc_engine=lambda: "claude",
            claude_exe=lambda: "C:\\claude\\claude.exe",
        )
        controller.start("Open Notepad and write a shopping list", False)
        self.assertEqual(harness.claude_runners, [])
        self.assertEqual(len(harness.runners), 1)

    def test_available_with_workbench_factory_and_exe_only(self):
        harness = ControllerHarness()
        controller = harness.build(
            exe="minutes.exe",
            cua="",
            workbench_factory=lambda goal: FakeWorkbenchForController(),
        )
        self.assertTrue(controller.available())

    def test_available_with_workbench_factory_and_claude_only(self):
        harness = ControllerHarness()
        controller = harness.build(
            exe="",
            cua="",
            workbench_factory=lambda goal: FakeWorkbenchForController(),
            doc_engine=lambda: "claude",
            claude_exe=lambda: "C:\\claude\\claude.exe",
        )
        self.assertTrue(controller.available())

    def test_available_unchanged_without_workbench_factory(self):
        harness = ControllerHarness()
        self.assertTrue(harness.build(exe="minutes.exe", cua="cua-driver.exe").available())
        self.assertFalse(harness.build(exe="minutes.exe", cua="").available())
        self.assertFalse(harness.build(exe="", cua="cua-driver.exe").available())


class WorkbenchBudgetTests(unittest.TestCase):
    def test_workbench_calls_enforce_max_steps(self):
        import json

        stepper = FakeStepper(
            [
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "name": "read_skill",
                            "arguments": json.dumps({"skill": "deck"}),
                        }
                    ],
                },
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c2",
                            "name": "read_skill",
                            "arguments": json.dumps({"skill": "deck"}),
                        }
                    ],
                },
                {"content": "Wrapped up after hitting the step cap.", "tool_calls": []},
            ]
        )
        wb = FakeWorkbench()
        updates = []
        runner = TaskRunner(
            "Check skill",
            background=False,
            stepper=stepper,
            client_factory=lambda: None,
            on_update=updates.append,
            workbench=wb,
            max_steps=1,
        )
        runner.start()
        runner.join(timeout=5.0)
        self.assertEqual(len(wb.executed), 1)
        self.assertEqual(updates[-1].state, "partial")


if __name__ == "__main__":
    unittest.main()
