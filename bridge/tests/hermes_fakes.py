"""Shared fakes for the Hermes-only tests.

A fake Hermes asker records every call and returns a canned AskResult or
raises a canned gateway error. A spy brain fails the test if anything other
than Hermes is asked. No real gateway, Minutes or Hermes settings are touched.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.ask import AskResult


class SpyBrain:
    """Any call here means the old brain was used; fail the test."""

    def __init__(self) -> None:
        self.calls = []

    def ask(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("the old brain must not be asked")

    def edit(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("the old brain must not be asked")

    edit_selection = edit
    polish = edit

    def cancel(self) -> None:
        return None


class FakeHermesAsker:
    """Stand-in for HermesAsker that records calls and replays a script."""

    def __init__(self, result=None, error=None, walkthrough=None, results=None) -> None:
        self.result = result if result is not None else AskResult("answer", "ok")
        self.error = error
        self.walkthrough = walkthrough
        # A scripted list of AskResults or exceptions, popped one per call.
        self.results = list(results) if results is not None else None
        self.calls = []
        self.last_walkthrough = None

    def ask(
        self,
        target,
        prompt,
        *,
        images=(),
        allowed=(),
        on_chunk=None,
        on_state=None,
        new_chat=False,
        selected="",
        rewrite=False,
    ):
        self.calls.append(
            {
                "selected": selected,
                "target": target,
                "prompt": prompt,
                "images": tuple(images),
                "allowed": tuple(allowed),
                "new_chat": new_chat,
            }
        )
        if self.results is not None:
            if not self.results:
                raise AssertionError("missing fake result")
            item = self.results.pop(0)
            if isinstance(item, BaseException):
                raise item
            self.last_walkthrough = self.walkthrough
            return item
        if self.error is not None:
            raise self.error
        self.last_walkthrough = self.walkthrough
        return self.result

    def cancel(self) -> None:
        return None


class FakeController:
    """The on_conversation object the pipeline calls back into."""

    def __init__(
        self,
        asker=None,
        *,
        target="hermes-target",
        task_enabled=False,
        screen_enabled=False,
        web_enabled=False,
    ) -> None:
        self._asker = asker
        self._target = target
        self._task_enabled = task_enabled
        self._screen_enabled = screen_enabled
        self._web_enabled = web_enabled
        self.ask_states = []
        self.companion_events = []
        self.conversations = []
        self.task_calls = []
        self.pipeline = None

    def attach_pipeline(self, pipeline) -> None:
        self.pipeline = pipeline

    def detach_pipeline(self, pipeline) -> None:
        if self.pipeline is pipeline:
            self.pipeline = None

    def hermes_asker(self):
        return self._asker

    def resolve_desktop_target(self, snapshot=None):
        return self._target

    def task_enabled(self) -> bool:
        return self._task_enabled

    def web_enabled(self) -> bool:
        return self._web_enabled

    def on_ask_state(self, state, question=None) -> None:
        self.ask_states.append((state, question))

    def on_companion_event(self, name, data) -> None:
        self.companion_events.append((name, data))

    def __call__(self, conversation, result=None) -> None:
        self.conversations.append((conversation, result))

    def on_task(self, goal, background) -> None:
        self.task_calls.append((goal, background))
