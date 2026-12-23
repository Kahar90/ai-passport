import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import hermes_gateway as hg
from bridge.hermes_gateway import clean_reply


def _profile():
    local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"))
    return os.path.join(local, "hermes")


def _ready_record(
    port=5050,
    profile=None,
    protocols=None,
    ticket="tkt",
    code_sha="abc123",
    client_sha="abc123",
    state="ready",
    runtime_protocol=1,
    api_origin=None,
    url=None,
    protocol="hermes-gateway-v1",
):
    origin = api_origin if api_origin is not None else f"http://127.0.0.1:{port}"
    return {
        "state": state,
        "endpoint": {
            "profile_id": profile if profile is not None else _profile(),
            "api_origin": origin,
            "code_sha": code_sha,
            "runtime_protocol": runtime_protocol,
        },
        "client_code_sha": client_sha,
        "protocol": protocol,
        "protocols": protocols
        if protocols is not None
        else ["hermes-gateway-v1", "hermes-gateway-ticket." + ticket],
        "ticket": ticket,
        "url": url if url is not None else f"ws://127.0.0.1:{port}/api/ws",
    }


class _Completed:
    def __init__(self, stdout, returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class FakeWS:
    """A scripted loopback WebSocket that records what the client sends."""

    def __init__(self, script, subprotocol="hermes-gateway-v1"):
        self.script = list(script)
        self.subprotocol = subprotocol
        self.state = "OPEN"
        self.sent = []
        self.closed = False
        self._inbox = []
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def push(self, message):
        with self._cond:
            self._inbox.append(json.dumps(message))
            self._cond.notify_all()

    def send(self, data):
        message = json.loads(data)
        replies = []
        with self._lock:
            self.sent.append(message)
            method = message.get("method")
            req_id = message.get("id")
            scripted = self.script.pop(0) if self.script else None
            if method == "prompt.submit":
                if isinstance(scripted, list):
                    replies.extend(_reply_for(item, req_id) for item in scripted)
                elif scripted is not None:
                    replies.append(_reply_for(scripted, req_id))
                    while (
                        self.script
                        and isinstance(self.script[0], dict)
                        and self.script[0].get("method") == "event"
                    ):
                        replies.append(self.script.pop(0))
            elif scripted is not None:
                if isinstance(scripted, list):
                    replies.extend(_reply_for(item, req_id) for item in scripted)
                else:
                    replies.append(_reply_for(scripted, req_id))
        for item in replies:
            self.push(item)

    def recv(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while not self._inbox:
                if self.closed:
                    raise ConnectionError("closed")
                wait = 5.0 if deadline is None else min(5.0, deadline - time.monotonic())
                if wait <= 0:
                    raise TimeoutError("timed out")
                self._cond.wait(timeout=wait)
                if not self._inbox and self.closed:
                    raise ConnectionError("closed")
                if not self._inbox and deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("timed out")
            return self._inbox.pop(0)

    def ping(self):
        if self.closed:
            raise ConnectionError("closed")
        pong = threading.Event()
        pong.set()
        return pong

    def close(self):
        with self._cond:
            self.closed = True
            self.state = "CLOSED"
            self._cond.notify_all()


def _reply_for(item, req_id):
    if (
        isinstance(item, dict)
        and req_id is not None
        and "id" in item
        and ("result" in item or "error" in item)
    ):
        rewritten = dict(item)
        rewritten["id"] = req_id
        return rewritten
    return item


class FakeConnect:
    def __init__(self, ws):
        self.ws = ws
        self.calls = []

    def __call__(self, uri, **kwargs):
        self.calls.append((uri, kwargs))
        if isinstance(self.ws, Exception):
            raise self.ws
        if len(self.calls) > 1:
            self.ws.state, self.ws.closed = "OPEN", False  # a new connection is open
        return self.ws


def _resume_ok(session_id, generation="gen-1"):
    return {"jsonrpc": "2.0", "id": 1, "result": {"session_id": session_id, "execution_generation": generation}}


def _submit_ok(admission="adm-1"):
    return {"jsonrpc": "2.0", "id": 2, "result": {"admission_id": admission, "execution_generation": "gen-1"}}


def _event(session_id, admission, etype, payload):
    return {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {
            "type": etype,
            "session_id": session_id,
            "admission_id": admission,
            "payload": payload,
        },
    }


class DesktopGatewayTests(unittest.TestCase):
    def _patch_discovery(self, record=None, returncode=0, stdout=None):
        if stdout is None:
            stdout = json.dumps(record if record is not None else _ready_record())
        return mock.patch.object(
            hg.subprocess, "run", return_value=_Completed(stdout, returncode)
        )

    def _patch_connect(self, ws):
        fake = FakeConnect(ws)
        return mock.patch.object(
            hg, "_open", wraps=None
        ), fake

    def _run_ask(self, ws, session_id="sess-1", text="hi", on_chunk=None, on_state=None):
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", fake
        ):
            client = hg.DesktopGateway()
            try:
                return client.ask(session_id, text, on_chunk=on_chunk, on_state=on_state)
            finally:
                client.close()

    # -- input validation --------------------------------------------------

    def test_invalid_input_raises_without_discovery(self):
        with mock.patch.object(
            hg.subprocess, "run", side_effect=AssertionError("no discovery")
        ):
            client = hg.DesktopGateway()
            try:
                for target, words in [("", "test"), ("kestrel-123", " "), ("   ", "x"), ("ok", "")]:
                    with self.assertRaises(hg.GatewayError):
                        client.ask(target, words)
            finally:
                client.close()

    def test_non_string_input_rejected(self):
        client = hg.DesktopGateway()
        try:
            with self.assertRaises(hg.GatewayError):
                client.ask(None, "hi")
            with self.assertRaises(hg.GatewayError):
                client.ask("sess", None)
        finally:
            client.close()

    # -- discovery / ready record -----------------------------------------

    def test_discovery_command_attaches_and_recovers_the_gateway(self):
        with mock.patch.object(
            hg, "find_hermes_command", return_value=["hermes.exe", "acp"]
        ):
            command = hg._gateway_command()
        self.assertEqual(
            command,
            ["hermes.exe", "gateway", "attach", "--json", "--recover", "--timeout", "25"],
        )
        self.assertLess(hg.START_TIMEOUT, hg.DISCOVERY_TIMEOUT)

    def test_discovery_unavailable_raises(self):
        with mock.patch.object(hg, "find_hermes_command", return_value=None):
            client = hg.DesktopGateway()
            try:
                with self.assertRaises(hg.GatewayError):
                    client.ask("sess-1", "hi")
            finally:
                client.close()

    def test_discovery_nonzero_exit_raises(self):
        with self._patch_discovery(returncode=2):
            client = hg.DesktopGateway()
            try:
                with self.assertRaises(hg.GatewayError):
                    client.ask("sess-1", "hi")
            finally:
                client.close()

    def test_ready_record_rejects_bad_variants(self):
        bad = [
            _ready_record(state="starting"),
            _ready_record(profile=os.path.join(_profile(), "other")),
            _ready_record(profile="relative/hermes"),
            _ready_record(protocols=["other-proto"]),
            _ready_record(protocols=["hermes-gateway-v1"]),
            _ready_record(protocol="other-proto"),
            _ready_record(client_sha="different"),
            _ready_record(runtime_protocol=2),
            _ready_record(api_origin="http://0.0.0.0:5050"),
            _ready_record(url="ws://127.0.0.1:5051/api/ws"),
            _ready_record(ticket="different"),
            _ready_record(port=0),
            _ready_record(port=70000),
        ]
        for record in bad:
            with self._patch_discovery(record=record):
                client = hg.DesktopGateway()
                try:
                    with self.assertRaises(hg.GatewayError):
                        client.ask("sess-1", "hi")
                finally:
                    client.close()

    def test_ready_record_garbage_json_raises(self):
        with self._patch_discovery(stdout="not json"):
            client = hg.DesktopGateway()
            try:
                with self.assertRaises(hg.GatewayError):
                    client.ask("sess-1", "hi")
            finally:
                client.close()

    def test_connect_uses_required_options(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "done"}),
        ])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", fake):
            client = hg.DesktopGateway()
            try:
                self.assertEqual(client.ask("sess-1", "hi"), "done")
            finally:
                client.close()
        uri, kwargs = fake.calls[0]
        self.assertEqual(uri, "ws://127.0.0.1:5050/api/ws")
        self.assertEqual(
            kwargs["subprotocols"],
            ["hermes-gateway-v1", "hermes-gateway-ticket.tkt"],
        )
        self.assertIsNone(kwargs["proxy"])
        self.assertIsNone(kwargs["origin"])

    def test_wrong_negotiated_protocol_raises(self):
        ws = FakeWS([], subprotocol="something-else")
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", FakeConnect(ws)
        ):
            client = hg.DesktopGateway()
            try:
                with self.assertRaises(hg.GatewayError):
                    client.ask("sess-1", "hi")
            finally:
                client.close()

    # -- happy path --------------------------------------------------------

    def test_ask_streams_deltas_and_returns_complete(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.delta", {"text": "hello "}),
            _event("sess-1", "adm-1", "message.delta", {"text": "world"}),
            _event("sess-1", "adm-1", "message.complete", {"text": "hello world"}),
        ])
        chunks = []
        result = self._run_ask(ws, on_chunk=chunks.append)
        self.assertEqual(result, "hello world")
        self.assertEqual(chunks, ["hello ", "world"])

    def test_broken_letters_and_color_codes_do_not_cost_the_answer(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.delta", {"text": "a\ud83d"}),
            _event("sess-1", "adm-1", "message.delta", {"text": "\ude00b\x00"}),
            _event("sess-1", "adm-1", "message.delta", {"text": "\x07"}),
            _event("sess-1", "adm-1", "message.delta", {"text": "\ud83dc\n\t\x1b[31mred\x1b[0m"}),
            _event("sess-1", "adm-1", "message.complete", {"text": ""}),
        ])
        chunks = []
        result = self._run_ask(ws, on_chunk=chunks.append)
        self.assertEqual(result, "a\U0001f600b\ufffdc\n\tred")
        self.assertEqual(chunks, ["a", "\U0001f600b", "\ufffdc\n\tred"])
        self.assertEqual(clean_reply("\ud83d\ude00 ok\ud83d"), "\U0001f600 ok\ufffd")

    def _ask_then(self, frames, then=lambda reply: "rules", info=None, **ask):
        resumed = _resume_ok("sess-1")
        resumed["result"]["info"] = {"model": "small-1"} if info is None else info
        ws = FakeWS([
            resumed,
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "OK"}),
            *frames,
        ])
        client = hg.DesktopGateway()
        self.addCleanup(client.close)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", FakeConnect(ws)
        ):
            try:
                reply = client.ask("sess-1", "draw", then=then, then_text="now", **ask)
            except hg.GatewayError as exc:
                reply = exc
        sent = [m["params"] for m in ws.sent if m["method"] == "prompt.submit"]
        return reply, [(p["text"], p.get("api_text"), p.get("model_override")) for p in sent], sent

    def test_a_second_prompt_in_the_turn_is_answered_without_thinking(self):
        reply, sent, raw = self._ask_then([
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "drawn"}),
        ])
        self.assertEqual(reply, "drawn")
        self.assertEqual(sent, [
            ("draw", None, None),
            ("now", "now\n\nrules", {"model": "small-1", "reasoning": "none"}),
        ])
        self.assertNotEqual(raw[0]["submission_id"], raw[1]["submission_id"])

    def test_no_second_prompt_when_the_reply_needs_none(self):
        reply, sent, _ = self._ask_then([], then=lambda reply: "")
        self.assertEqual((reply, len(sent)), ("OK", 1))

    def test_an_older_hermes_that_refuses_gets_it_all_in_the_text(self):
        reply, sent, _ = self._ask_then([
            {"jsonrpc": "2.0", "id": 0, "error": {"code": 4001}},
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "drawn"}),
        ])
        self.assertEqual(reply, "drawn")
        self.assertEqual(sent[2:], [("now\n\nrules", None, None)])

    def test_an_unknown_model_sends_no_level(self):
        _, sent, _ = self._ask_then([
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "drawn"}),
        ], info={})
        self.assertEqual(sent[1], ("now", "now\n\nrules", None))

    def test_a_question_can_have_a_hidden_part(self):
        _, sent, _ = self._ask_then([], then=None, hidden="rules")
        self.assertEqual(
            sent, [("draw", "draw\n\nrules", {"model": "small-1", "reasoning": "none"})]
        )

    def test_a_note_leaves_the_thinking_as_it_is(self):
        _, sent, _ = self._ask_then([], then=None, note="be quick")
        self.assertEqual(sent, [("draw", "draw\n\nbe quick", None)])
        _, sent, _ = self._ask_then([], then=None, note="be quick", hidden="rules")
        self.assertEqual(sent[0][1], "draw\n\nbe quick\n\nrules")

    def test_a_cancel_before_the_second_prompt_stops_the_turn(self):
        client_box = []
        real = hg.DesktopGateway

        def build(*args, **kwargs):
            client_box.append(real(*args, **kwargs))
            return client_box[-1]

        def then(_reply):
            client_box[0]._cancelled_turn = client_box[0]._turn
            return "rules"

        with mock.patch.object(hg, "DesktopGateway", build):
            reply, sent, _ = self._ask_then([], then=then)
        self.assertIsInstance(reply, hg.GatewayCancelled)
        self.assertEqual(len(sent), 1)

    def test_ask_sends_resume_then_submit_with_uuid(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        self._run_ask(ws, text="question")
        methods = [m.get("method") for m in ws.sent]
        self.assertEqual(methods[0], "session.resume")
        self.assertEqual(methods[1], "prompt.submit")
        self.assertEqual(ws.sent[0]["params"], {"session_id": "sess-1"})
        submit = ws.sent[1]["params"]
        self.assertEqual(submit["session_id"], "sess-1")
        self.assertEqual(submit["text"], "question")
        self.assertIsInstance(submit["submission_id"], str)
        self.assertTrue(submit["submission_id"])

    def test_state_callback_for_tool_and_approval(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "tool.call", {}),
            _event("sess-1", "adm-1", "tool.needs_approval", {}),
            _event("sess-1", "adm-1", "message.complete", {"text": "done"}),
        ])
        states = []
        result = self._run_ask(ws, on_state=states.append)
        self.assertEqual(result, "done")
        self.assertEqual(states, ["working", "waiting"])

    def test_says_which_step_it_is_on(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "tool.generating", {"name": "web_search"}),
            _event("sess-1", "adm-1", "tool.start", {"name": "web_search", "args": {"query": "night train Sofia"}}),
            _event("sess-1", "adm-1", "tool.complete", {"name": "web_search"}),
            _event("sess-1", "adm-1", "tool.start", {"name": "something_new", "args": {"a": 1}}),
            _event("sess-1", "adm-1", "message.complete", {"text": "done"}),
        ])
        states = []
        self._run_ask(ws, on_state=lambda *state: states.append(state))
        self.assertEqual(
            states,
            [("working",), ("working", "Searching the web: night train Sofia"), ("working",), ("working",)],
        )

    def test_ignores_events_for_other_sessions_and_admissions(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("other-sess", "adm-1", "message.delta", {"text": "leak"}),
            _event("sess-1", "other-adm", "message.delta", {"text": "leak2"}),
            _event("sess-1", "adm-1", "message.delta", {"text": "good"}),
            _event("sess-1", "adm-1", "message.complete", {"text": "good"}),
        ])
        chunks = []
        result = self._run_ask(ws, on_chunk=chunks.append)
        self.assertEqual(result, "good")
        self.assertEqual(chunks, ["good"])

    def test_thinking_never_leaks(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.delta", {"thinking": "secret plan"}),
            _event("sess-1", "adm-1", "message.delta", {"text": "answer"}),
            _event("sess-1", "adm-1", "message.complete", {"text": "answer"}),
        ])
        chunks = []
        result = self._run_ask(ws, on_chunk=chunks.append)
        self.assertEqual(result, "answer")
        self.assertEqual(chunks, ["answer"])

    def test_early_events_before_submit_result_are_handled(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            [_event("sess-1", "adm-1", "message.delta", {"text": "early"}),
             _submit_ok(),
             _event("sess-1", "adm-1", "message.complete", {"text": "early"})],
        ])
        chunks = []
        result = self._run_ask(ws, on_chunk=chunks.append)
        self.assertEqual(result, "early")
        self.assertEqual(chunks, ["early"])

    # -- failures ----------------------------------------------------------

    def test_resume_mismatch_raises(self):
        ws = FakeWS([{"jsonrpc": "2.0", "id": 1, "result": {"session_id": "different"}}])
        with self.assertRaises(hg.GatewayError):
            self._run_ask(ws)

    def test_resume_error_raises(self):
        ws = FakeWS([{"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "no"}}])
        with self.assertRaises(hg.GatewayError):
            self._run_ask(ws)

    def test_submit_error_raises(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            {"jsonrpc": "2.0", "id": 2, "error": {"code": -1, "message": "no"}},
        ])
        with self.assertRaises(hg.GatewayError):
            self._run_ask(ws)

    def test_turn_error_event_raises(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "error", {"message": "boom"}),
        ])
        with self.assertRaises(hg.GatewayError):
            self._run_ask(ws)

    def test_turn_cancel_event_raises(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "turn.cancelled", {}),
        ])
        with self.assertRaises(hg.GatewayCancelled):
            self._run_ask(ws)

    def test_message_complete_interrupted_is_cancelled(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"status": "interrupted"}),
        ])
        with self.assertRaises(hg.GatewayCancelled):
            self._run_ask(ws)

    def test_disconnect_raises(self):
        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])
        ws.closed = True
        with self.assertRaises(hg.GatewayError):
            self._run_ask(ws)

    def test_timeout_raises_and_interrupts_the_turn(self):
        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])
        with mock.patch.object(hg, "TURN_IDLE_TIMEOUT", 0.2):
            with self.assertRaises(hg.GatewayError):
                self._run_ask(ws)
        stop = [m for m in ws.sent if m.get("method") == "prompt.cancel"]
        self.assertEqual([m["params"] for m in stop], [{"session_id": "sess-1", "admission_id": "adm-1"}])

    def test_events_keep_a_long_turn_alive(self):
        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])

        def feed():
            for _ in range(8):
                time.sleep(0.1)
                ws.push(_event("sess-1", "adm-1", "tool.progress", {}))
            ws.push(_event("sess-1", "adm-1", "message.complete", {"text": "done"}))

        feeder = threading.Thread(target=feed)
        with mock.patch.object(hg, "TURN_IDLE_TIMEOUT", 0.3):
            feeder.start()
            try:
                self.assertEqual(self._run_ask(ws), "done")
            finally:
                feeder.join(timeout=5.0)

    def test_an_approval_may_take_longer_than_the_idle_limit(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "tool.needs_approval", {}),
            _event("sess-1", "adm-1", "session.info", {}),  # says nothing about the wait
        ])

        def feed():
            time.sleep(0.6)
            ws.push(_event("sess-1", "adm-1", "message.complete", {"text": "done"}))

        feeder = threading.Thread(target=feed)
        with mock.patch.object(hg, "TURN_IDLE_TIMEOUT", 0.2):
            feeder.start()
            try:
                self.assertEqual(self._run_ask(ws), "done")
            finally:
                feeder.join(timeout=5.0)

    def test_quiet_after_the_approval_still_times_out(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "tool.needs_approval", {}),
            _event("sess-1", "adm-1", "tool.progress", {}),
        ])
        with mock.patch.object(hg, "TURN_IDLE_TIMEOUT", 0.2):
            with self.assertRaises(hg.GatewayError):
                self._run_ask(ws)

    # -- concurrency / no duplicates ---------------------------------------

    def test_tools_reload_is_sent_before_the_prompt(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            {"jsonrpc": "2.0", "id": 0, "result": {}},
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", fake):
            client = hg.DesktopGateway()
            try:
                client.reload_tools_on_next_turn()
                self.assertEqual(client.ask("sess-1", "one"), "ok")
                self.assertFalse(client._tools_reload_pending)
            finally:
                client.close()
        methods = [m.get("method") for m in ws.sent]
        self.assertEqual(methods.count("reload.mcp"), 1)
        self.assertLess(methods.index("reload.mcp"), methods.index("prompt.submit"))

    def test_only_one_inflight_ask(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
        ])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", fake):
            client = hg.DesktopGateway()
            errors = []
            done = {}

            def first():
                try:
                    done["text"] = client.ask("sess-1", "one")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            t1 = threading.Thread(target=first)
            t1.start()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not any(
                m.get("method") == "prompt.submit" for m in ws.sent
            ):
                time.sleep(0.01)
            with self.assertRaises(hg.GatewayError):
                client.ask("sess-1", "two")
            ws.push(_event("sess-1", "adm-1", "message.complete", {"text": "ok"}))
            t1.join(timeout=5.0)
            client.close()
        self.assertFalse(errors)
        self.assertEqual(done.get("text"), "ok")

    def test_no_duplicate_submit(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        self._run_ask(ws)
        submits = [m for m in ws.sent if m.get("method") == "prompt.submit"]
        self.assertEqual(len(submits), 1)

    def test_warm_reuses_connection(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "one"}),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "two"}),
        ])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", fake):
            client = hg.DesktopGateway()
            try:
                client.warm()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and client._conn is None:
                    time.sleep(0.01)
                self.assertEqual(client.ask("sess-1", "a"), "one")
                self.assertEqual(client.ask("sess-1", "b"), "two")
            finally:
                client.close()
        self.assertEqual(len(fake.calls), 1)

    def test_connection_keepalive_tolerates_gateway_stalls(self):
        ws = FakeWS([])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", fake):
            client = hg.DesktopGateway()
            try:
                client._ensure_connection()
            finally:
                client.close()
        kwargs = fake.calls[0][1]
        self.assertIsNone(kwargs["ping_interval"])
        self.assertIsNone(kwargs["ping_timeout"])

    def test_warm_replaces_a_dropped_connection(self):
        first, second = FakeWS([]), FakeWS([])
        sockets = iter([first, second])
        calls = []

        def connect(uri, **kwargs):
            calls.append(uri)
            return next(sockets)

        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", connect):
            client = hg.DesktopGateway()
            try:
                client.warm()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not client.ready():
                    time.sleep(0.01)
                self.assertTrue(client.ready())
                first.state = "CLOSED"  # the gateway or a keepalive dropped it
                self.assertFalse(client.ready())
                client.warm()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not client.ready():
                    time.sleep(0.01)
                self.assertTrue(client.ready())
                self.assertIs(client._conn.ws, second)
            finally:
                client.close()
        self.assertEqual(len(calls), 2)

    def test_warm_is_nonblocking_when_discovery_hangs(self):
        release = threading.Event()

        def slow_run(*args, **kwargs):
            release.wait(timeout=5.0)
            return _Completed(json.dumps(_ready_record()))

        with mock.patch.object(
            hg.subprocess, "run", side_effect=slow_run
        ), mock.patch(
            "websockets.sync.client.connect",
            side_effect=AssertionError("should not connect"),
        ):
            client = hg.DesktopGateway()
            begin = time.monotonic()
            client.warm()
            elapsed = time.monotonic() - begin
            self.assertLess(elapsed, 1.0)
            try:
                client.close()
            finally:
                release.set()
                if client._warm_thread is not None:
                    client._warm_thread.join(timeout=2.0)

    # -- a question while Hermes starts ------------------------------------

    def _starting(self, *answers):
        """Discovery that takes a moment, and then ends as each answer says."""
        left = list(answers)

        def run(*_args, **_kwargs):
            time.sleep(0.2)
            return _Completed(json.dumps(_ready_record()), 0 if left.pop(0) else 1)

        return mock.patch.object(hg.subprocess, "run", side_effect=run)

    def test_a_question_waits_while_hermes_starts_and_says_so(self):
        ws = FakeWS([_resume_ok("sess-1"), _submit_ok(),
                     _event("sess-1", "adm-1", "message.complete", {"text": "done"})])
        states = []
        with self._starting(False, True), mock.patch(
            "websockets.sync.client.connect", FakeConnect(ws)
        ), mock.patch.object(hg, "STARTING_AFTER", 0.1), mock.patch.object(hg, "FAST_FAILURE", 0.05):
            client = hg.DesktopGateway()
            self.addCleanup(client.close)
            self.assertEqual(client.ask("sess-1", "hi", on_state=lambda *s: states.append(s[0])), "done")
        self.assertEqual(states[:2], ["starting", "working"])
        self.assertEqual(states.count("starting"), 1)

    def test_a_hermes_that_cannot_start_is_told_at_once(self):
        with self._starting(False, True):
            client = hg.DesktopGateway()
            self.addCleanup(client.close)
            began = time.monotonic()
            with self.assertRaises(hg.GatewayError):
                client.ask("sess-1", "hi")
        self.assertLess(time.monotonic() - began, 1.5)

    def test_a_cancelled_question_lets_go_while_hermes_goes_on_starting(self):
        go = threading.Event()

        def run(*_args, **_kwargs):
            go.wait(5)
            return _Completed(json.dumps(_ready_record()))

        with mock.patch.object(hg.subprocess, "run", side_effect=run), mock.patch(
            "websockets.sync.client.connect", FakeConnect(FakeWS([]))
        ):
            client = hg.DesktopGateway()
            self.addCleanup(client.close)
            raised = []

            def ask():
                try:
                    client.ask("sess-1", "hi")
                except hg.GatewayError as exc:
                    raised.append(type(exc))

            asking = threading.Thread(target=ask)
            asking.start()
            time.sleep(0.2)
            client.cancel()
            asking.join(1)
            self.assertEqual(raised, [hg.GatewayCancelled])
            self.assertFalse(client.ready())
            go.set()
            client._warm_thread.join(2)
            self.assertTrue(client.ready())

    # -- cancel ------------------------------------------------------------

    def test_a_cancelled_turn_that_never_ends_is_dropped(self):
        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", FakeConnect(ws)
        ), mock.patch.object(hg, "CANCEL_GRACE", 0.2):
            client = hg.DesktopGateway()
            raised = []

            def run():
                try:
                    client.ask("sess-1", "block")
                except hg.GatewayError as exc:
                    raised.append(type(exc))

            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not any(
                m.get("method") == "prompt.submit" for m in ws.sent
            ):
                time.sleep(0.01)
            client.cancel()
            client.cancel()  # a second press sends nothing more
            thread.join(timeout=3.0)
            self.assertFalse(thread.is_alive())
            client.close()
        self.assertEqual(raised, [hg.GatewayCancelled])
        self.assertTrue(ws.closed)

    def test_a_stop_that_hermes_confirms_keeps_the_connection(self):
        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])
        for _ in self._cancel_once_sent(ws, "prompt.cancel"):
            pass
        self.assertFalse(ws.closed)

    def test_an_answer_that_is_enough_returns_and_the_next_question_waits_for_the_rest(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            [_submit_ok(), _event("sess-1", "adm-1", "message.delta", {"text": "Do"})],
            [_submit_ok("adm-2"), _event("sess-1", "adm-2", "message.complete", {"text": "two"})],
        ])
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", FakeConnect(ws)):
            client = hg.DesktopGateway()
            self.addCleanup(client.close)
            self.assertEqual(client.ask("sess-1", "one", enough=lambda: True), "Do")
            second = []
            thread = threading.Thread(target=lambda: second.append(client.ask("sess-1", "two")))
            thread.start()
            time.sleep(0.1)
            self.assertEqual(len([m for m in ws.sent if m["method"] == "prompt.submit"]), 1)
            ws.push(_event("sess-1", "adm-1", "message.complete", {"text": "Done"}))
            thread.join(timeout=5.0)
        self.assertEqual(second, ["two"])

    def test_a_rest_that_never_ends_does_not_block_for_long(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            [_submit_ok(), _event("sess-1", "adm-1", "message.delta", {"text": "Do"})],
        ])
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", FakeConnect(ws)
        ), mock.patch.object(hg, "REST_SECONDS", 0.1):
            client = hg.DesktopGateway()
            self.addCleanup(client.close)
            client.ask("sess-1", "one", enough=lambda: True)
            self.assertTrue(client._talking.acquire(timeout=3.0))
            client._talking.release()

    def test_a_second_prompt_can_bring_its_own_words(self):
        _, sent, _ = self._ask_then([
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "drawn"}),
        ], then=lambda reply: ("again", "rules"))
        self.assertEqual(sent[1][:2], ("again", "again\n\nrules"))

    def test_a_connection_lost_halfway_is_not_reported_as_offline(self):
        from bridge.hermes_asker import REASON_LOST, failure_text, reason_code

        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])
        threading.Timer(0.2, ws.close).start()
        with self.assertRaises(hg.GatewayError) as caught:
            self._run_ask(ws)
        self.assertEqual(reason_code(caught.exception), REASON_LOST)
        self.assertIn("Try again", failure_text(REASON_LOST))

    def test_a_quiet_turn_is_not_reported_as_offline(self):
        from bridge.hermes_asker import is_offline, reason_code

        ws = FakeWS([_resume_ok("sess-1"), _submit_ok()])
        with mock.patch.object(hg, "TURN_IDLE_TIMEOUT", 0.2):
            with self.assertRaises(hg.GatewayError) as caught:
                self._run_ask(ws)
        self.assertFalse(is_offline(reason_code(caught.exception)))
        self.assertEqual(reason_code(hg.GatewayError("session busy")), 5)
        self.assertTrue(is_offline(reason_code(hg.GatewayError("gateway unavailable"))))

    def _cancel_once_sent(self, ws, method, wait_for="prompt.submit"):
        """Ask, cancel when ``wait_for`` was sent, and return what was sent as ``method``."""
        def until(name):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                found = [m for m in list(ws.sent) if m.get("method") == name]
                if found:
                    return found
                time.sleep(0.01)
            return []

        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", FakeConnect(ws)
        ):
            client = hg.DesktopGateway()
            self.addCleanup(client.close)
            raised = []

            def run():
                try:
                    client.ask("sess-1", "block")
                except hg.GatewayError as exc:
                    raised.append(type(exc))

            thread = threading.Thread(target=run)
            thread.start()
            until(wait_for)
            time.sleep(0.05)
            client.cancel()
            yield
            self.sent = until(method)
            ws.push(_event("sess-1", "adm-1", "turn.cancelled", {}))
            thread.join(timeout=5.0)
        self.assertEqual(raised, [hg.GatewayCancelled])

    def test_cancel_stops_the_question_by_its_name(self):
        ws = FakeWS([_resume_ok("sess-1", generation=41), _submit_ok()])
        for _ in self._cancel_once_sent(ws, "prompt.cancel"):
            pass
        self.assertEqual(
            [m["params"] for m in self.sent], [{"session_id": "sess-1", "admission_id": "adm-1"}]
        )
        self.assertFalse([m for m in ws.sent if m.get("method") == "session.interrupt"])

    def test_cancel_before_hermes_named_the_question_waits_for_the_name(self):
        ws = FakeWS([_resume_ok("sess-1")])
        for _ in self._cancel_once_sent(ws, "prompt.cancel"):
            self.assertFalse([m for m in ws.sent if m.get("method") == "prompt.cancel"])
            ws.push(_submit_ok())
        self.assertEqual(self.sent[0]["params"]["admission_id"], "adm-1")

    def test_an_older_hermes_is_interrupted_with_the_running_generation(self):
        receipt = _submit_ok()
        del receipt["result"]["execution_generation"]
        started = _event("sess-1", "adm-1", "tool.start", {"name": "web_search"})
        started["params"]["execution_generation"] = 42
        ws = FakeWS([_resume_ok("sess-1", generation=41), receipt, started])
        for _ in self._cancel_once_sent(ws, "session.interrupt"):
            deadline = time.monotonic() + 5.0
            stop = []
            while not stop and time.monotonic() < deadline:
                stop = [m for m in list(ws.sent) if m.get("method") == "prompt.cancel"]
            ws.push({"jsonrpc": "2.0", "id": stop[0]["id"], "error": {"code": -32601}})
        self.assertEqual(
            self.sent[0]["params"],
            {"session_id": "sess-1", "hold_queue": True, "execution_generation": 42},
        )

    def test_cancel_without_inflight_is_noop(self):
        ws = FakeWS([])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch("websockets.sync.client.connect", fake):
            client = hg.DesktopGateway()
            client.cancel()
            client.close()
        self.assertEqual(ws.sent, [])

    def test_close_is_idempotent(self):
        client = hg.DesktopGateway()
        client.close()
        client.close()
        with self.assertRaises(hg.GatewayError):
            client.ask("sess-1", "hi")

    # -- privacy -----------------------------------------------------------

    def test_errors_do_not_leak_prompt_text(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "error", {"message": "secret prompt material"}),
        ])
        try:
            self._run_ask(ws, text="secret prompt material")
        except hg.GatewayError as exc:
            self.assertNotIn("secret prompt material", str(exc))
        else:
            self.fail("expected GatewayError")

    def test_discovery_env_strips_providers_and_pyinstaller(self):
        captured = {}

        def capture(command, **kwargs):
            captured.update(kwargs)
            return _Completed(json.dumps(_ready_record()))

        env = {
            "OPENAI_API_KEY": "x",
            "ANTHROPIC_API_KEY": "y",
            "HERMES_SECRET": "z",
            "DEEPSEEK_BASE": "w",
            "DEEPSEEK_API_KEY": "keep",
            "_PYI_APPLICATION_HOME_DIR": "/tmp/pyi",
            "PATH": os.environ.get("PATH", ""),
        }
        with mock.patch.object(hg.subprocess, "run", side_effect=capture), mock.patch.dict(
            os.environ, env, clear=True
        ), mock.patch.object(
            hg, "find_hermes_command", return_value=["hermes.exe", "acp"]
        ):
            client = hg.DesktopGateway()
            try:
                with mock.patch(
                    "websockets.sync.client.connect", FakeConnect(FakeWS([]))
                ):
                    with self.assertRaises(hg.GatewayError):
                        client.ask("sess-1", "hi")
            finally:
                client.close()
        child_env = captured["env"]
        self.assertNotIn("OPENAI_API_KEY", child_env)
        self.assertNotIn("ANTHROPIC_API_KEY", child_env)
        self.assertNotIn("HERMES_SECRET", child_env)
        self.assertNotIn("DEEPSEEK_BASE", child_env)
        self.assertNotIn("_PYI_APPLICATION_HOME_DIR", child_env)
        self.assertEqual(child_env["DEEPSEEK_API_KEY"], "keep")

    # -- passport chat -----------------------------------------------------

    def _create_ok(self, session_id="new-sess", stored="stored-1"):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"session_id": session_id, "stored_session_id": stored},
        }

    def test_a_locked_chat_file_does_not_lose_the_chat(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "hermes_chat.json"
            client = hg.DesktopGateway(chat_path=path)
            self.addCleanup(client.close)
            client._write_chat_state({"version": 1, "session": "one"})
            with mock.patch.object(Path, "read_text", side_effect=PermissionError):
                self.assertEqual(client._read_chat_state()["session"], "one")
            with mock.patch.object(hg.os, "replace", side_effect=PermissionError):
                client._write_chat_state({"version": 1, "session": "two"})
            self.assertEqual(client._read_chat_state()["session"], "two")
            client._write_chat_state({"version": 1, "session": "three"})
            path.write_text('{"version": 1, "session": "four"}')
            self.assertEqual(client._read_chat_state()["session"], "four")

    def _run_passport_ask(self, ws, chat_path, text="hi"):
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", fake
        ):
            client = hg.DesktopGateway(chat_path=chat_path)
            try:
                return client.ask(hg.PASSPORT_CHAT, text)
            finally:
                client.close()

    def test_passport_chat_first_ask_creates_submits_and_saves(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            ws = FakeWS([
                self._create_ok(session_id="new-sess", stored="stored-1"),
                _submit_ok(),
                _event("new-sess", "adm-1", "message.complete", {"text": "hello"}),
            ])
            self.assertEqual(self._run_passport_ask(ws, chat_path), "hello")
            methods = [m.get("method") for m in ws.sent]
            self.assertEqual(methods[0], "session.create")
            self.assertEqual(methods[1], "prompt.submit")
            self.assertNotIn("session.resume", methods)
            create = ws.sent[0]["params"]
            self.assertNotIn("title", create)
            self.assertIsInstance(create["request_id"], str)
            self.assertTrue(create["request_id"])
            self.assertEqual(ws.sent[1]["params"]["session_id"], "new-sess")
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"version": 1, "session": "stored-1"})

    def test_passport_chat_cancel_stops_created_session(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            ws = FakeWS([
                self._create_ok(session_id="new-sess", stored="stored-1"),
                _submit_ok(),
            ])
            fake = FakeConnect(ws)
            with self._patch_discovery(), mock.patch(
                "websockets.sync.client.connect", fake
            ):
                client = hg.DesktopGateway(chat_path=chat_path)
                result = {}

                def run():
                    try:
                        client.ask(hg.PASSPORT_CHAT, "block")
                    except hg.GatewayError:
                        result["raised"] = True

                thread = threading.Thread(target=run)
                thread.start()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not any(
                    m.get("method") == "prompt.submit" for m in ws.sent
                ):
                    time.sleep(0.01)
                client.cancel()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not any(
                    m.get("method") == "prompt.cancel" for m in ws.sent
                ):
                    time.sleep(0.01)
                stop = [
                    m for m in ws.sent if m.get("method") == "prompt.cancel"
                ]
                self.assertEqual(len(stop), 1)
                self.assertEqual(stop[0]["params"]["session_id"], "new-sess")
                ws.push(_event("new-sess", "adm-1", "turn.cancelled", {}))
                thread.join(timeout=5.0)
                client.close()
            self.assertTrue(result.get("raised"))
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"version": 1, "session": "stored-1"})

    def test_passport_chat_second_ask_resumes_saved_id(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            chat_path.write_text(
                json.dumps({"version": 1, "session": "stored-1"}), encoding="utf-8"
            )
            ws = FakeWS([
                _resume_ok("stored-1"),
                _submit_ok(),
                _event("stored-1", "adm-1", "message.complete", {"text": "again"}),
            ])
            self.assertEqual(self._run_passport_ask(ws, chat_path), "again")
            methods = [m.get("method") for m in ws.sent]
            self.assertEqual(methods[0], "session.resume")
            self.assertNotIn("session.create", methods)

    def test_passport_new_chat_creates_instead_of_resuming(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            chat_path.write_text(
                json.dumps({"version": 1, "session": "stored-1", "pending": "old"}),
                encoding="utf-8",
            )
            ws = FakeWS([
                self._create_ok(session_id="new-sess", stored="stored-2"),
                _submit_ok(),
                _event("new-sess", "adm-1", "message.complete", {"text": "fresh"}),
            ])
            fake = FakeConnect(ws)
            with self._patch_discovery(), mock.patch(
                "websockets.sync.client.connect", fake
            ):
                client = hg.DesktopGateway(chat_path=chat_path)
                try:
                    reply = client.ask(hg.PASSPORT_CHAT, "hi", new_chat=True)
                finally:
                    client.close()
            self.assertEqual(reply, "fresh")
            methods = [m.get("method") for m in ws.sent]
            self.assertEqual(methods[:2], ["session.create", "prompt.submit"])
            self.assertNotIn("session.resume", methods)
            self.assertNotEqual(ws.sent[0]["params"]["request_id"], "old")
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"version": 1, "session": "stored-2"})

    def test_new_chat_is_ignored_for_a_named_session(self):
        ws = FakeWS([
            _resume_ok("kestrel-1"),
            _submit_ok(),
            _event("kestrel-1", "adm-1", "message.complete", {"text": "same"}),
        ])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", fake
        ):
            client = hg.DesktopGateway(chat_path=None)
            try:
                reply = client.ask("kestrel-1", "hi", new_chat=True)
            finally:
                client.close()
        self.assertEqual(reply, "same")
        methods = [m.get("method") for m in ws.sent]
        self.assertEqual(methods[0], "session.resume")
        self.assertNotIn("session.create", methods)

    def test_passport_chat_failing_resume_creates_once(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            chat_path.write_text(
                json.dumps({"version": 1, "session": "stored-1"}), encoding="utf-8"
            )
            ws = FakeWS([
                {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "no"}},
                self._create_ok(session_id="new-sess", stored="stored-2"),
                _submit_ok(),
                _event("new-sess", "adm-1", "message.complete", {"text": "made"}),
            ])
            self.assertEqual(self._run_passport_ask(ws, chat_path), "made")
            methods = [m.get("method") for m in ws.sent]
            self.assertEqual(methods.count("session.create"), 1)
            self.assertEqual(methods.count("session.resume"), 1)
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"version": 1, "session": "stored-2"})

    def test_passport_chat_busy_resume_raises_without_creating(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            chat_path.write_text(
                json.dumps({"version": 1, "session": "stored-1"}), encoding="utf-8"
            )
            busy = _resume_ok("stored-1")
            busy["result"]["running"] = True
            ws = FakeWS([busy])
            with self.assertRaises(hg.GatewayError):
                self._run_passport_ask(ws, chat_path)
            methods = [m.get("method") for m in ws.sent]
            self.assertNotIn("session.create", methods)
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"version": 1, "session": "stored-1"})

    def test_passport_chat_corrupt_file_counts_as_missing(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            chat_path.write_text("{not json", encoding="utf-8")
            ws = FakeWS([
                self._create_ok(session_id="new-sess", stored="stored-1"),
                _submit_ok(),
                _event("new-sess", "adm-1", "message.complete", {"text": "ok"}),
            ])
            self.assertEqual(self._run_passport_ask(ws, chat_path), "ok")
            methods = [m.get("method") for m in ws.sent]
            self.assertEqual(methods[0], "session.create")

    def test_passport_chat_invalid_create_result_raises(self):

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            ws = FakeWS([
                {"jsonrpc": "2.0", "id": 1, "result": {"session_id": "x"}},
            ])
            with self.assertRaises(hg.GatewayError):
                self._run_passport_ask(ws, chat_path)
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertNotIn("session", saved)

    def test_ready_false_before_and_true_after_connection(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", fake
        ):
            client = hg.DesktopGateway()
            try:
                self.assertFalse(client.ready())
                self.assertEqual(client.ask("sess-1", "hi"), "ok")
                self.assertTrue(client.ready())
            finally:
                client.close()
            self.assertFalse(client.ready())

    def test_ready_never_starts_discovery(self):
        with mock.patch.object(
            hg.subprocess, "run", side_effect=AssertionError("no discovery")
        ):
            client = hg.DesktopGateway()
            try:
                self.assertFalse(client.ready())
            finally:
                client.close()

    # -- images and tool reload --------------------------------------------

    def _run_ask_images(self, ws, images, session_id="sess-1", text="hi"):
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", fake
        ):
            client = hg.DesktopGateway()
            try:
                return client.ask(session_id, text, images=images)
            finally:
                client.close()

    def test_ask_with_png_image_attaches_before_submit(self):
        from bridge.ask import AskImage

        payload = b"\x89PNG\r\n\x1a\nDATA"
        ws = FakeWS([
            _resume_ok("sess-1"),
            {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}},
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        result = self._run_ask_images(ws, [AskImage("image/png", payload)])
        self.assertEqual(result, "ok")
        methods = [m.get("method") for m in ws.sent]
        self.assertEqual(methods.index("image.attach_bytes") + 1, methods.index("prompt.submit"))
        attach = ws.sent[methods.index("image.attach_bytes")]["params"]
        import base64 as _b64

        self.assertEqual(attach["content_base64"], _b64.b64encode(payload).decode("ascii"))
        self.assertEqual(attach["ext"], "png")
        self.assertEqual(attach["session_id"], "sess-1")

    def test_ask_with_jpeg_image_uses_jpg_ext(self):
        from bridge.ask import AskImage

        ws = FakeWS([
            _resume_ok("sess-1"),
            {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}},
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        self._run_ask_images(ws, [AskImage("image/jpeg", b"JPEGDATA")])
        attach = [m for m in ws.sent if m.get("method") == "image.attach_bytes"][0]
        self.assertEqual(attach["params"]["ext"], "jpg")

    def test_ask_without_images_sends_no_attach(self):
        ws = FakeWS([
            _resume_ok("sess-1"),
            _submit_ok(),
            _event("sess-1", "adm-1", "message.complete", {"text": "ok"}),
        ])
        self.assertEqual(self._run_ask_images(ws, []), "ok")
        methods = [m.get("method") for m in ws.sent]
        self.assertNotIn("image.attach_bytes", methods)

    def test_ask_attach_error_raises_and_sends_no_submit(self):
        from bridge.ask import AskImage

        ws = FakeWS([
            _resume_ok("sess-1"),
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "no"}},
        ])
        with self.assertRaises(hg.GatewayError):
            self._run_ask_images(ws, [AskImage("image/png", b"DATA")])
        methods = [m.get("method") for m in ws.sent]
        self.assertNotIn("prompt.submit", methods)

    def test_passport_chat_attach_rejected_raises_without_creating(self):

        from bridge.ask import AskImage

        with tempfile.TemporaryDirectory() as root:
            chat_path = Path(root) / "hermes_chat.json"
            chat_path.write_text(
                json.dumps({"version": 1, "session": "stored-1"}), encoding="utf-8"
            )
            ws = FakeWS([
                _resume_ok("stored-1"),
                {"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "no"}},
            ])
            fake = FakeConnect(ws)
            with self._patch_discovery(), mock.patch(
                "websockets.sync.client.connect", fake
            ):
                client = hg.DesktopGateway(chat_path=chat_path)
                try:
                    with self.assertRaises(hg.GatewayError):
                        client.ask(
                            hg.PASSPORT_CHAT,
                            "hi",
                            images=[AskImage("image/png", b"DATA")],
                        )
                finally:
                    client.close()
            methods = [m.get("method") for m in ws.sent]
            self.assertIn("image.attach_bytes", methods)
            self.assertNotIn("session.create", methods)
            self.assertNotIn("prompt.submit", methods)
            saved = json.loads(chat_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"version": 1, "session": "stored-1"})

    def test_reload_tools_is_false_when_hermes_is_away(self):
        with mock.patch.object(hg.subprocess, "run", side_effect=OSError):
            client = hg.DesktopGateway()
            try:
                self.assertFalse(client.reload_tools())
            finally:
                client.close()

    def test_reload_tools_uses_its_own_connection(self):
        ws = FakeWS([{"jsonrpc": "2.0", "id": 99, "result": {"ok": True}}])
        fake = FakeConnect(ws)
        with self._patch_discovery(), mock.patch(
            "websockets.sync.client.connect", fake
        ):
            client = hg.DesktopGateway()
            try:
                client._inflight = True  # a question is being answered
                self.assertTrue(client.reload_tools())
                self.assertFalse(client.ready())
            finally:
                client.close()
        self.assertEqual(
            [(m["method"], m["params"]) for m in ws.sent],
            [("reload.mcp", {"confirm": True})],
        )


if __name__ == "__main__":
    unittest.main()
