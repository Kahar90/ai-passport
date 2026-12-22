"""Chats that are already open on the connection, and the new chat made ahead."""

import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import hermes_gateway as hg


class Hermes:
    """A Hermes that keeps its chats while connections come and go."""

    def __init__(self):
        self.calls = []  # (method, chat)
        self.prompts = []
        self.chats = {}
        self.create_waits = None  # an Event that a create waits for
        self.answers = True
        self.connections = 0
        self.last = None

    def connect(self, uri, **kwargs):
        self.connections += 1
        self.last = Socket(self)
        return self.last

    def count(self, method):
        return sum(1 for name, _ in self.calls if name == method)


class Socket:
    subprotocol = hg.PROTOCOL

    def __init__(self, hermes):
        self.hermes, self.state = hermes, "OPEN"
        self.inbox, self.attached = queue.Queue(), set()

    def event(self, kind, chat, payload, **more):
        self.inbox.put(json.dumps({"method": "event", "params": {
            "type": kind, "session_id": chat, "payload": payload, **more}}))

    def ping(self):
        if self.state != "OPEN":
            raise ConnectionError("closed")
        pong = threading.Event()
        pong.set()
        return pong

    def recv(self, timeout=None):
        try:
            found = self.inbox.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError
        if found is None:
            raise ConnectionError("closed")
        return found

    def close(self):
        self.state = "CLOSED"
        self.inbox.put(None)

    def send(self, data):
        message = json.loads(data)
        if self.state != "OPEN":
            raise ConnectionError("closed")
        threading.Thread(target=self.answer, args=(message,), daemon=True).start()

    def answer(self, message):
        hermes, method = self.hermes, message["method"]
        params = message["params"]
        chat = params.get("session_id")
        if method == "session.create":
            chat = "chat-" + params["request_id"][:6]
            hermes.chats.setdefault(chat, "model-1")
        hermes.calls.append((method, chat))
        if method == "session.create" and hermes.create_waits is not None:
            hermes.create_waits.wait(5)
        known = chat in hermes.chats
        if method == "prompt.submit":
            known = known and chat in self.attached
        if not known:
            self.inbox.put(json.dumps({"id": message["id"], "error": {"code": 404}}))
            return
        if method == "prompt.submit":
            hermes.prompts.append((chat, params["text"]))
            name = f"question-{len(hermes.prompts)}"
            self.inbox.put(json.dumps({"id": message["id"], "result": {"admission_id": name}}))
            if not hermes.answers:
                return
            self.event("message.complete", chat, {"text": "re: " + params["text"]}, admission_id=name)
            self.event("session.info", chat, {"running": False, "pending": []})
            return
        self.attached.add(chat)
        self.inbox.put(json.dumps({"id": message["id"], "result": {
            "session_id": chat, "stored_session_id": chat, "running": False,
            "info": {"model": hermes.chats[chat]}}}))


class OpenChatTests(unittest.TestCase):
    def setUp(self):
        self.hermes = Hermes()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.settings = "as they were"
        for patch in (
            mock.patch("websockets.sync.client.connect", self.hermes.connect),
            mock.patch.object(hg.DesktopGateway, "_discover", lambda self: {"url": "ws://x", "protocols": []}),
            mock.patch.object(hg, "_hermes_settings", lambda: self.settings),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.gateway = hg.DesktopGateway(chat_path=os.path.join(self.folder.name, "chat.json"))
        self.addCleanup(self.gateway.close)

    def ask(self, text, new=False):
        return self.gateway.ask(hg.PASSPORT_CHAT, text, new_chat=new)

    def prepare(self):
        self.gateway.prepare()
        end = time.monotonic() + 5
        while self.gateway._spare_wanted and time.monotonic() < end:
            time.sleep(0.005)
        self.assertFalse(self.gateway._spare_wanted)

    # -- follow-ups ----------------------------------------------------------

    def test_a_follow_up_goes_out_without_reopening_the_chat(self):
        self.assertEqual(self.ask("one", new=True), "re: one")
        self.assertEqual(self.ask("two"), "re: two")
        self.assertEqual(self.ask("three"), "re: three")
        self.assertEqual(self.hermes.count("session.resume"), 0)
        self.assertEqual(len({chat for chat, _ in self.hermes.prompts}), 1)

    def test_stop_and_a_drawing_use_the_chat_of_the_follow_up(self):
        self.ask("one", new=True)
        chat = self.hermes.prompts[0][0]
        reply = self.gateway.ask(
            hg.PASSPORT_CHAT, "draw", then=lambda reply: "rules", then_text="now")
        self.assertEqual(reply, "re: now")
        self.assertEqual({where for where, _ in self.hermes.prompts}, {chat})
        self.hermes.answers = False

        def stop():
            while len(self.hermes.prompts) < 4:
                time.sleep(0.005)
            time.sleep(0.05)  # Hermes has named the question by now
            self.gateway.cancel()

        threading.Thread(target=stop, daemon=True).start()
        with mock.patch.object(hg, "CANCEL_GRACE", 0.2), self.assertRaises(hg.GatewayCancelled):
            self.ask("two")
        self.assertIn(("prompt.cancel", chat), self.hermes.calls)

    def test_a_late_stop_leaves_the_next_question_alone(self):
        gateway, sent = self.gateway, []
        gateway._conn = mock.Mock(next_id=lambda: 1, send=sent.append)
        gateway._inflight, gateway._active_session = True, "chat"
        gateway._active_admission, gateway._turn = "question-2", 2
        with mock.patch.object(hg.threading, "Thread") as thread:
            gateway.cancel()
        gateway._active_admission, gateway._turn = "question-3", 3
        thread.call_args.kwargs["target"]()
        self.assertEqual([call["params"]["admission_id"] for call in sent], ["question-2"])

    def test_a_chat_that_another_program_uses_is_busy(self):
        self.ask("one", new=True)
        chat = self.hermes.prompts[0][0]
        self.hermes.last.event("session.info", chat, {"running": True, "pending": []})
        self.prepare()  # reads the message, and keeps what it said
        self.ask("two")
        self.assertEqual(self.hermes.count("session.resume"), 1)

    def test_lost_messages_reopen_the_chat(self):
        self.ask("one", new=True)
        self.hermes.last.event("session.replay_gap", self.hermes.prompts[0][0], {})
        self.assertEqual(self.ask("two"), "re: two")
        self.assertEqual(self.hermes.count("session.resume"), 1)

    def test_words_left_from_the_turn_before_are_not_the_answer(self):
        self.ask("one", new=True)
        chat = self.hermes.prompts[0][0]
        self.hermes.last.event("message.complete", chat, {"text": "old"}, admission_id="question-0")
        self.assertEqual(self.ask("two"), "re: two")

    def test_a_chat_that_hermes_closed_is_reopened_and_asked_once(self):
        self.ask("one", new=True)
        self.hermes.last.attached.clear()
        self.assertEqual(self.ask("two"), "re: two")
        self.assertEqual([text for _, text in self.hermes.prompts], ["one", "two"])
        self.assertEqual(self.hermes.count("session.resume"), 1)

    def test_a_deleted_chat_gives_a_new_one(self):
        self.ask("one", new=True)
        self.hermes.chats.clear()
        self.assertEqual(self.ask("two"), "re: two")
        first, second = [chat for chat, _ in self.hermes.prompts]
        self.assertNotEqual(first, second)

    def test_a_connection_that_closed_is_replaced(self):
        self.ask("one", new=True)
        self.hermes.last.close()
        self.assertEqual(self.ask("two"), "re: two")
        self.assertEqual(self.hermes.connections, 2)
        self.assertEqual(self.hermes.count("session.resume"), 1)

    def test_a_drawing_uses_the_model_that_the_chat_has_now(self):
        self.ask("one", new=True)
        chat = self.hermes.prompts[0][0]
        self.hermes.last.event("session.info", chat, {"running": False, "model": "model-2"})
        self.ask("two")
        self.assertEqual(self.gateway._conn.chats[chat], "model-2")

    # -- the new chat made ahead ---------------------------------------------

    def test_a_new_question_uses_the_chat_that_is_ready(self):
        self.prepare()
        self.prepare()
        self.assertEqual(self.hermes.count("session.create"), 1)
        self.assertEqual(self.ask("one", new=True), "re: one")
        self.assertEqual(self.ask("two"), "re: two")
        self.assertEqual(self.hermes.count("session.create"), 1)
        self.assertEqual(self.hermes.count("session.resume"), 0)
        self.assertEqual(self.gateway._read_chat_state()["session"], self.hermes.prompts[0][0])

    def test_every_conversation_gets_its_own_chat(self):
        self.prepare()
        self.ask("one", new=True)
        self.ask("two", new=True)
        self.prepare()
        self.ask("three", new=True)
        self.assertEqual(len({chat for chat, _ in self.hermes.prompts}), 3)

    def test_a_ready_chat_does_not_take_a_follow_up(self):
        self.ask("one", new=True)
        self.prepare()
        self.ask("two")
        self.assertEqual(len({chat for chat, _ in self.hermes.prompts}), 1)

    def test_changed_settings_or_age_give_a_fresh_chat(self):
        self.prepare()
        self.settings = "another model"
        self.ask("one", new=True)
        self.assertEqual(self.hermes.count("session.create"), 2)
        self.prepare()
        with mock.patch.object(hg, "SPARE_CHAT_SECONDS", -1):
            self.ask("two", new=True)
        self.assertEqual(self.hermes.count("session.create"), 4)

    def test_a_ready_chat_that_is_gone_is_replaced(self):
        self.prepare()
        self.hermes.chats.clear()
        self.assertEqual(self.ask("one", new=True), "re: one")
        self.prepare()
        self.hermes.last.close()
        self.assertEqual(self.ask("two", new=True), "re: two")

    def test_a_question_waits_for_the_chat_on_its_way(self):
        self.hermes.create_waits = threading.Event()
        self.gateway.prepare()
        while not self.hermes.count("session.create"):
            time.sleep(0.005)
        threading.Timer(0.1, self.hermes.create_waits.set).start()
        self.assertEqual(self.ask("one", new=True), "re: one")
        self.assertEqual(self.hermes.count("session.create"), 1)

    def test_stop_lets_go_while_the_chat_is_on_its_way(self):
        self.hermes.create_waits = threading.Event()
        self.addCleanup(self.hermes.create_waits.set)
        self.gateway.prepare()
        while not self.hermes.count("session.create"):
            time.sleep(0.005)
        threading.Timer(0.1, self.gateway.cancel).start()
        began = time.monotonic()
        with self.assertRaises(hg.GatewayCancelled):
            self.ask("one", new=True)
        self.assertLess(time.monotonic() - began, 1)
        self.assertEqual(self.hermes.prompts, [])

    def test_no_chat_is_made_during_a_question_or_after_quitting(self):
        self.gateway._inflight = True
        self.prepare()
        self.gateway._inflight = False
        self.gateway.close()
        self.prepare()
        self.assertEqual(self.hermes.count("session.create"), 0)


if __name__ == "__main__":
    unittest.main()
