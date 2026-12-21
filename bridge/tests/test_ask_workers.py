import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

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


if __name__ == "__main__":
    unittest.main()
