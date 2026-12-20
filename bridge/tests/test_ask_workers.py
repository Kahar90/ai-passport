import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import threading
import unittest
from types import SimpleNamespace

from bridge.ask import AskConversation, AskResult, MAX_ASK_HISTORY
from bridge.direct import DirectPipeline


class _FakeDecoder:
    def reset(self):
        pass

    def decode(self, frame):
        return b"\x00\x00"


class _FakeTranscriber:
    def transcribe(self, path):
        return ""


class _FakePaster:
    def paste(self, text):
        raise AssertionError("paste must not run for asks")


class _FakeFocus:
    def current(self):
        return 7


class _FakeSelection:
    def __init__(self, text="hello", editable=True):
        self.snapshot = SimpleNamespace(text=text, editable=editable)

    def replace(self, snapshot, text):
        return True


class _FakeAsker:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.payloads = []

    def ask(self, payload, on_progress=None):
        self.payloads.append(payload)
        if not self.results:
            return AskResult("answer", "default answer")
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def cancel(self):
        pass


def _make_pipeline(asker, conversations, ask_states=None):
    return DirectPipeline(
        _FakeDecoder(),
        _FakeTranscriber(),
        _FakePaster(),
        _FakeFocus(),
        asker=asker,
        selection=_FakeSelection(),
        on_conversation=lambda conversation, result: conversations.append(
            (conversation, result)
        ),
        on_ask_state=(
            (lambda state, question: ask_states.append((state, question)))
            if ask_states is not None
            else None
        ),
    )


class AskHistoryTests(unittest.TestCase):
    def test_request_preserves_opening_and_last_eleven_of_fifteen(self):
        conversation = AskConversation.start(SimpleNamespace(text="hello"))
        for index in range(15):
            conversation = conversation.after(
                f"q{index}", AskResult("answer", f"a{index}")
            )
        self.assertEqual(len(conversation.turns), 15)
        payload = conversation.request("next")
        history = payload["history"]
        self.assertEqual(len(history), MAX_ASK_HISTORY)
        self.assertEqual(history[0], {"question": "q0", "answer": "a0"})
        self.assertEqual(history[-1], {"question": "q14", "answer": "a14"})
        self.assertEqual(
            history[1:],
            [
                {"question": f"q{index}", "answer": f"a{index}"}
                for index in range(4, 15)
            ],
        )


class StartCompanionTests(unittest.TestCase):
    def test_start_companion_opens_blank_without_selection_or_hardware(self):
        conversations = []
        pipeline = _make_pipeline(_FakeAsker(), conversations)
        try:
            self.assertTrue(pipeline.start_companion_conversation())
            conversation = pipeline.conversation
            self.assertIsNotNone(conversation)
            self.assertTrue(conversation.is_companion)
            self.assertEqual(conversation.text, "")
            self.assertEqual(conversation.original_text, "")
            self.assertIsNone(conversation.snapshot)
            self.assertIsNone(conversation.image)
            self.assertEqual(conversation.turns, ())
        finally:
            pipeline.close()


class AgentWorkerTests(unittest.TestCase):
    @staticmethod
    def _drain_agent(pipeline):
        executor = pipeline._agent_executor
        if executor is not None:
            executor.submit(lambda: None).result(5.0)

    def test_quick_ask_answers_while_slow_agent_blocked(self):
        asker = _FakeAsker([AskResult("answer", "quick answer")])
        conversations = []
        pipeline = _make_pipeline(asker, conversations)
        gate = threading.Event()
        started = threading.Event()
        finished = threading.Event()
        cancelled = threading.Event()

        def slow_runner(conversation, text):
            started.set()
            gate.wait(5.0)
            finished.set()
            return AskResult("answer", "slow answer")

        try:
            self.assertTrue(pipeline.start_companion_conversation())
            slow_conversation = pipeline.conversation

            self.assertTrue(
                pipeline.submit_agent_typed(
                    "slow question",
                    slow_runner,
                    on_cancel=cancelled.set,
                    expected_conversation=slow_conversation,
                )
            )
            self.assertTrue(started.wait(5.0))

            pipeline.end_conversation()
            self.assertTrue(cancelled.wait(5.0))

            self.assertTrue(pipeline.start_companion_conversation())
            active = pipeline.conversation
            self.assertTrue(pipeline.submit_typed("quick question"))
            self.assertTrue(pipeline.wait_idle(5.0))

            answered = pipeline.conversation
            self.assertIsNotNone(answered)
            self.assertEqual(len(answered.turns), 1)
            self.assertEqual(answered.turns[0].question, "quick question")
            self.assertEqual(answered.turns[0].answer, "quick answer")

            before = len(conversations)
            gate.set()
            self.assertTrue(finished.wait(5.0))
            self._drain_agent(pipeline)
            self.assertIs(pipeline.conversation, answered)
            self.assertEqual(len(conversations), before)
            self.assertNotIn(
                "slow answer",
                [result.text for _conversation, result in conversations],
            )
        finally:
            gate.set()
            pipeline.close()

    def test_agent_runner_exception_emits_failed_state(self):
        states = []
        pipeline = DirectPipeline(
            _FakeDecoder(),
            _FakeTranscriber(),
            _FakePaster(),
            _FakeFocus(),
            asker=_FakeAsker(),
            on_ask_state=lambda state, question=None: states.append(state),
            companion=True,
        )
        try:
            self.assertTrue(pipeline.start_companion_conversation())

            def boom(_conversation, _text):
                raise RuntimeError("agent error")

            self.assertTrue(pipeline.submit_agent_typed("hello", boom))
            self._drain_agent(pipeline)
            self.assertIn("failed", states)
        finally:
            pipeline.close()


if __name__ == "__main__":
    unittest.main()
