import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.ask import AskImage
from bridge.hermes_asker import HermesAsker, compose_prompt
from bridge.passport_mcp import Hands, HandsError


class _FakeGateway:
    """A gateway whose ask can record a tool call, as the MCP server would."""

    def __init__(self, reply="", record=None):
        self.reply = reply
        self.record = record
        self.hands = None
        self.calls = []

    def ask(self, target, prompt, *, on_chunk=None, on_state=None, images=(), new_chat=False):
        self.calls.append(
            {
                "new_chat": new_chat,
                "target": target,
                "prompt": prompt,
                "images": list(images),
                "on_chunk": on_chunk,
                "on_state": on_state,
            }
        )
        if self.record is not None:
            kind, text, background = self.record
            try:
                self.hands.record(kind, text, background)
            except HandsError as exc:
                self.record_error = exc
        return self.reply


class _ErrorGateway:
    def __init__(self, error):
        self.error = error
        self.hands = None

    def ask(self, target, prompt, *, on_chunk=None, on_state=None, images=(), new_chat=False):
        raise self.error


class ComposePromptTests(unittest.TestCase):
    def test_no_context_is_instruction_only(self):
        self.assertEqual(compose_prompt("  hello  "), "hello")

    def test_selection_and_editable(self):
        text = compose_prompt("fix this", selected="teh", editable=True)
        self.assertEqual(
            text,
            "fix this\n\nSelected text:\nteh\nPassport can replace the selected text for the user.",
        )

    def test_rows_and_where(self):
        text = compose_prompt("sum these", rows="1\t2", where="Sheet1")
        self.assertEqual(text, "sum these\n\nSelected cells in Sheet1:\n1\t2")

    def test_rows_without_where(self):
        text = compose_prompt("sum these", rows="1\t2")
        self.assertEqual(text, "sum these\n\nSelected cells:\n1\t2")

    def test_screen_and_known(self):
        text = compose_prompt(
            "what is this", screen=True, known="42"
        )
        self.assertEqual(
            text,
            "what is this\n\nA picture of the window the user is looking at is attached."
            "\nChecked numbers:\n42",
        )

    def test_editable_without_selection_omits_line(self):
        text = compose_prompt("hi", editable=True)
        self.assertEqual(text, "hi")


class HermesAskerTests(unittest.TestCase):
    def _asker(self, gateway):
        hands = Hands()
        gateway.hands = hands
        return HermesAsker(gateway, hands), hands

    def test_replace_action(self):
        gateway = _FakeGateway(reply="ignored", record=("replace", "new text", False))
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "fix", allowed=("replace",))
        self.assertEqual(result.mode, "replace")
        self.assertEqual(result.text, "new text")
        self.assertFalse(result.used_screen)

    def test_task_action_with_background(self):
        gateway = _FakeGateway(reply="ignored", record=("task", "open word", True))
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "do it", allowed=("task",))
        self.assertEqual(result.mode, "task")
        self.assertEqual(result.text, "open word")
        self.assertTrue(result.background)

    def test_walkthrough_sets_last_walkthrough(self):
        gateway = _FakeGateway(reply="here is how", record=("walkthrough", "step 1", False))
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "show me", allowed=("walkthrough",))
        self.assertEqual(result.mode, "answer")
        self.assertEqual(result.text, "here is how")
        self.assertEqual(asker.last_walkthrough, "step 1")

    def test_plain_answer(self):
        gateway = _FakeGateway(reply="just words")
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "hi")
        self.assertEqual(result.mode, "answer")
        self.assertEqual(result.text, "just words")
        self.assertIsNone(asker.last_walkthrough)

    def test_only_a_request_for_a_drawing_gets_the_hint(self):
        for text, up, hint in (
            ("What is a tide?", False, None),
            ("Draw how tides work", False, "draw_to_explain"),
            ("And at night?", True, "still on the user's screen"),
        ):
            gateway = _FakeGateway(reply="words")
            asker, _ = self._asker(gateway)
            asker.ask("sess", text, drawing_guide=lambda: "rules", drawing_up=up)
            sent = gateway.calls[0]["prompt"]
            if hint is None:
                self.assertEqual(sent, text)
            else:
                self.assertIn(hint, sent)

    def test_the_drawing_rules_turn_thinking_off(self):
        gateway = _FakeGateway(reply="words")
        asker, hands = self._asker(gateway)
        order = []
        gateway.stop_thinking = lambda: order.append("stop")

        def ask(*_args, **_kwargs):
            order.append(hands.drawing_guide())
            return "words"

        gateway.ask = ask
        asker.ask("sess", "Draw it", drawing_guide=lambda: "rules")
        self.assertEqual(order, ["stop", "rules"])
        with self.assertRaises(HandsError):
            hands.drawing_guide()

    def test_empty_reply_no_action_is_empty_answer(self):
        gateway = _FakeGateway(reply="")
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "hi")
        self.assertEqual(result.mode, "answer")
        self.assertEqual(result.text, "")

    def test_disallowed_kind_is_plain_answer(self):
        gateway = _FakeGateway(reply="fine", record=("replace", "x", False))
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "hi", allowed=("task",))
        self.assertIsInstance(gateway.record_error, HandsError)
        self.assertEqual(result.mode, "answer")
        self.assertEqual(result.text, "fine")

    def test_images_reach_gateway_and_set_used_screen(self):
        image = AskImage("image/png", b"DATA")
        gateway = _FakeGateway(reply="seen")
        asker, _ = self._asker(gateway)
        result = asker.ask("sess", "look", images=[image])
        self.assertEqual(gateway.calls[0]["images"], [image])
        self.assertTrue(result.used_screen)

    def test_new_chat_reaches_gateway(self):
        gateway = _FakeGateway(reply="ok")
        asker, _ = self._asker(gateway)
        asker.ask("sess", "hi", new_chat=True)
        asker.ask("sess", "again")
        self.assertEqual([c["new_chat"] for c in gateway.calls], [True, False])

    def test_prompt_names_passport_tools_only_for_allowed_actions(self):
        gateway = _FakeGateway(reply="ok")
        asker, _ = self._asker(gateway)
        asker.ask("sess", "hi", allowed=("replace",))
        self.assertEqual(gateway.calls[0]["prompt"], "hi")
        asker.ask("sess", "hi", allowed=("task", "walkthrough"))
        prompt = gateway.calls[1]["prompt"]
        self.assertTrue(prompt.startswith("hi\n\n"))
        self.assertIn("do_on_computer", prompt)
        self.assertIn("show_me_how", prompt)

    def test_gateway_error_closes_turn_and_propagates(self):
        from bridge.hermes_gateway import GatewayError

        gateway = _ErrorGateway(GatewayError("boom"))
        asker, hands = self._asker(gateway)
        with self.assertRaises(GatewayError):
            asker.ask("sess", "hi", allowed=("replace",))
        with self.assertRaises(HandsError):
            hands.record("replace", "x")


if __name__ == "__main__":
    unittest.main()
