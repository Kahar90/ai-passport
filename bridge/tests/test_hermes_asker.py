import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.ask import AskImage
from bridge.explain import DRAW_NOW, DRAW_TEXT, FOLLOW_HINT
from bridge.hermes_asker import EDIT_AGAIN, EDIT_NOW, WAITING_NOTE, HermesAsker, compose_prompt
from bridge.passport_mcp import Hands, HandsError


class _FakeGateway:
    """A gateway whose ask can record a tool call, as the MCP server would."""

    def __init__(self, reply="", record=None):
        self.reply = reply
        self.record = record
        self.hands = None
        self.calls = []

    def ask(self, target, prompt, *, on_chunk=None, on_state=None, images=(), new_chat=False, **more):
        self.calls.append(
            {
                "new_chat": new_chat,
                "target": target,
                "prompt": prompt,
                "images": list(images),
                "on_chunk": on_chunk,
                "on_state": on_state,
                **more,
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

    def ask(self, target, prompt, *, on_chunk=None, on_state=None, images=(), new_chat=False, **more):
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

    def test_a_question_stays_as_it_was_asked(self):
        for up in (False, True):
            gateway = _FakeGateway(reply="words")
            asker, _ = self._asker(gateway)
            asker.ask("sess", "What is a tide?", drawing_guide=lambda: "rules", drawing_up=up)
            call = gateway.calls[0]
            self.assertEqual(call["prompt"], "What is a tide?")
            self.assertEqual(call["note"], WAITING_NOTE + ("\n\n" + FOLLOW_HINT if up else ""))
            self.assertEqual(call["hidden"], "")

    def test_a_new_chat_knows_the_request_just_before(self):
        gateway = _FakeGateway(reply="ignored", record=("replace", "Sales were 412", False))
        asker, _ = self._asker(gateway)
        asker.ask("sess", "Fix this\n\nSales was 412", allowed=("replace",), new_chat=True)
        self.assertNotIn("earlier", gateway.calls[0]["note"])
        gateway.record, gateway.reply = None, "Here.\n```js\nstep(1); say(\"Up.\")\n```"
        asker.ask("sess", "Draw a chart of the sales", new_chat=True)
        note = gateway.calls[1]["note"]
        self.assertIn("Sales was 412", note)
        self.assertIn("<earlier_answer>\nSales were 412\n", note)
        asker.ask("sess", "And now?")  # the chat itself knows what was said in it
        self.assertEqual(gateway.calls[2]["note"], WAITING_NOTE)
        gateway.reply = "x" * 9000
        asker.ask("sess", "Long")
        asker.ask("sess", "Next", new_chat=True)
        self.assertLess(len(gateway.calls[4]["note"]), 4000)
        with mock.patch("bridge.hermes_asker.time.monotonic", return_value=time.monotonic() + 601):
            asker.ask("sess", "Later", new_chat=True)
        self.assertEqual(gateway.calls[5]["note"], WAITING_NOTE)

    def test_a_stopped_request_does_not_hide_the_one_before(self):
        from bridge.hermes_gateway import GatewayError

        gateway = _FakeGateway(reply="```js\nstep(1); say(\"A tree.\")\n```")
        asker, _ = self._asker(gateway)
        asker.ask("sess", "Draw a tree", new_chat=True)
        with mock.patch.object(gateway, "ask", side_effect=GatewayError("stopped")):
            with self.assertRaises(GatewayError):
                asker.ask("sess", "Make it twenty boxes")
        rules = {"new_chat": True, "drawing_guide": lambda: "rules"}
        asker.ask("sess", "Go back to the tree", redraw=True, **rules)
        call = gateway.calls[1]
        note = call["note"]
        self.assertIn("<earlier_request>\nDraw a tree\n", note)
        self.assertIn("<earlier_answer>\nA tree.\n", note)
        self.assertIn("stopped it", note)
        self.assertIn("<stopped_request>\nMake it twenty boxes\n", note)
        self.assertIn("<last_drawing>\nstep(1); say(\"A tree.\")", note)
        self.assertTrue(call["hidden"].startswith("rules"))
        # Words in between don't lose the drawing.
        gateway.reply = "Words."
        asker.ask("sess", "Why?")
        asker.ask("sess", "Make the tree green", redraw=True, **rules)
        self.assertIn("<last_drawing>", gateway.calls[3]["note"])
        asker.ask("sess", "What is a tide?", **rules)
        self.assertNotIn("<last_drawing>", gateway.calls[4]["note"])
        self.assertEqual(gateway.calls[4]["hidden"], "")
        # Nothing was drawn, so there is nothing to bring back.
        asker, _ = self._asker(gateway)
        asker.ask("sess", "Go back to the tree", redraw=True, **rules)
        self.assertEqual(gateway.calls[5]["hidden"], "")

    def test_a_request_for_a_drawing_takes_the_rules_along(self):
        gateway = _FakeGateway(reply="```js\nstep(1)\n```")
        asker, hands = self._asker(gateway)
        shown = []
        asker.ask(
            "sess", "Draw a tide", drawing_guide=lambda: "rules", drawing_up=True, draw=True,
            on_chunk=shown.append,
        )
        call = gateway.calls[0]
        self.assertEqual(call["prompt"], "Draw a tide")
        self.assertEqual(call["hidden"], "rules\n\n" + DRAW_NOW)
        call["on_chunk"]("words")  # nothing is held back
        self.assertEqual(shown, ["words"])
        self.assertEqual(call["then"]("words"), "")

    def _edit(self, *replies, selected="Tom met Ann.", **more):
        """One request to change ``selected``. Hermes gives ``replies``, one per prompt."""
        gateway = _FakeGateway()
        asker, _ = self._asker(gateway)
        shown, asked = [], []

        def ask(*_args, on_chunk, then, enough, hidden="", **_kwargs):
            asked.append(hidden)
            for reply in replies:
                for at in range(0, len(reply), 3):
                    on_chunk(reply[at:at + 3])
                more = then(reply) if len(asked) == 1 else ""
                if not more:
                    break
                asked.append(more)
            return reply

        gateway.ask = ask
        result = asker.ask(
            "sess", "change it", allowed=("replace",), selected=selected,
            on_chunk=shown.append, **more
        )
        return result, "".join(shown), asked

    def test_a_change_in_the_reply_replaces_the_text_and_is_not_shown_as_words(self):
        for reply, text in [
            ("<new_text>Bob met Ann.</new_text>", "Bob met Ann."),
            ("\n<new_text>\nBob.\n\nAnn.\n</new_text>", "Bob.\n\nAnn."),
            ('<changes>[{"find": "Tom", "replace": "Ann"}, {"find": "Ann", "replace": "Tom"}]</changes>',
             "Ann met Tom."),
        ]:
            with self.subTest(reply):
                result, shown, asked = self._edit(reply)
                self.assertEqual((result.mode, result.text, shown), ("replace", text, ""))
                self.assertEqual(asked, [""])

    def test_a_plain_rewrite_is_asked_for_without_thinking(self):
        _, _, asked = self._edit("<new_text>Hi.</new_text>", rewrite=True)
        self.assertEqual(asked, [EDIT_NOW])

    def test_words_about_the_text_stay_words(self):
        for reply in ("It is about Tom.", "<b>Tom</b> met Ann.", "<"):
            with self.subTest(reply):
                result, shown, asked = self._edit(reply)
                self.assertEqual((result.mode, result.text), ("answer", reply))
                self.assertIn(shown, (reply, ""))
                self.assertEqual(len(asked), 1)

    def test_a_change_that_can_not_be_made_is_asked_for_once_more(self):
        good = "<new_text>Bob met Ann.</new_text>"
        for bad in (
            '<changes>[{"find": "Zoe", "replace": "Bob"}]</changes>',
            "<changes>[{oops]</changes>",
            "<new_text>Bob met",
        ):
            with self.subTest(bad):
                result, shown, asked = self._edit(bad, good)
                self.assertEqual((result.mode, result.text, shown), ("replace", "Bob met Ann.", ""))
                self.assertEqual(asked[1][0], EDIT_AGAIN)
        result, _, asked = self._edit(bad, bad)
        self.assertEqual((result.mode, result.text, len(asked)), ("answer", "Bob met", 2))

    def test_without_a_screen_to_draw_on_the_question_goes_alone(self):
        def broken():
            raise RuntimeError

        gateway = _FakeGateway(reply="words")
        asker, _ = self._asker(gateway)
        asker.ask("sess", "Draw a tide", drawing_guide=broken, draw=True)
        self.assertEqual(gateway.calls[0]["hidden"], "")

    def _tool(self, first, calls_tool=True):
        """One question whose first reply is ``first``, in pieces of three letters."""
        gateway = _FakeGateway()
        asker, hands = self._asker(gateway)
        shown, more = [], []

        def ask(*_args, on_chunk, then, then_text, hidden, **_kwargs):
            self.assertEqual((then_text, hidden), (DRAW_TEXT, ""))
            on_chunk("So. ")
            if calls_tool:
                # Hermes marks a longer answer of a tool as not to be followed.
                self.assertLess(len(hands.drawing_guide()), 18)
            for at in range(0, len(first), 3):
                on_chunk(first[at:at + 3])
            more.append(then(first))
            if not more[-1]:
                return first
            on_chunk("```js\nstep(1)")
            return "```js\nstep(1)"

        gateway.ask = ask
        result = asker.ask(
            "sess", "Why tides?", drawing_guide=lambda: "rules", on_chunk=shown.append
        )
        with self.assertRaises(HandsError):
            hands.drawing_guide()
        return result.text, "".join(shown), more[0]

    def test_after_the_tool_hermes_gets_the_rules_with_a_second_prompt(self):
        text, shown, more = self._tool("OK")
        self.assertEqual(more, "rules\n\n" + DRAW_NOW)
        self.assertEqual(text, "```js\nstep(1)")
        self.assertEqual(shown, "So. ```js\nstep(1)")

    def test_a_drawing_written_right_away_is_shown_and_not_asked_for_again(self):
        text, shown, more = self._tool("```js\nstep(2)\n```")
        self.assertEqual(more, "")
        self.assertEqual(shown, "So. " + text)

    def test_an_answer_in_words_is_left_alone(self):
        text, shown, more = self._tool("The moon.", calls_tool=False)
        self.assertEqual((text, shown, more), ("The moon.", "So. The moon.", ""))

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
        self.assertIn("<new_text>", gateway.calls[0]["note"])
        self.assertNotIn("do_on_computer", gateway.calls[0]["note"])
        asker.ask("sess", "hi", allowed=("task", "walkthrough"))
        self.assertEqual([call["prompt"] for call in gateway.calls], ["hi", "hi"])
        note = gateway.calls[1]["note"]
        self.assertIn("do_on_computer", note)
        self.assertIn("show_me_how", note)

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
