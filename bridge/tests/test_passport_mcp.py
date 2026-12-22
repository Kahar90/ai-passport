import http.client
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import passport_mcp as pm


class HandsTest(unittest.TestCase):
    def test_open_record_close(self):
        hands = pm.Hands()
        token = hands.open_turn(["replace"])
        self.assertIsInstance(token, int)
        result = hands.record("replace", "hello")
        self.assertEqual(result, pm.RECORD_RESULT)
        action = hands.close_turn(token)
        self.assertEqual(action, pm.Action(kind="replace", text="hello", background=False))

    def test_record_replaces_earlier(self):
        hands = pm.Hands()
        token = hands.open_turn(["replace"])
        hands.record("replace", "first")
        hands.record("replace", "second")
        self.assertEqual(hands.close_turn(token).text, "second")

    def test_open_discards_earlier(self):
        hands = pm.Hands()
        first = hands.open_turn(["replace"])
        hands.record("replace", "old")
        second = hands.open_turn(["replace"])
        self.assertNotEqual(first, second)
        self.assertIsNone(hands.close_turn(first))
        self.assertIsNone(hands.close_turn(second))

    def test_no_open_turn(self):
        hands = pm.Hands()
        with self.assertRaises(pm.HandsError):
            hands.record("replace", "x")

    def test_disallowed_kind(self):
        hands = pm.Hands()
        hands.open_turn(["replace"])
        with self.assertRaises(pm.HandsError):
            hands.record("task", "x")

    def test_empty_text(self):
        hands = pm.Hands()
        hands.open_turn(["replace"])
        with self.assertRaises(pm.HandsError):
            hands.record("replace", "   ")

    def test_text_too_long(self):
        hands = pm.Hands()
        hands.open_turn(["replace"])
        with self.assertRaises(pm.HandsError):
            hands.record("replace", "a" * 200001)

    def test_text_at_limit(self):
        hands = pm.Hands()
        token = hands.open_turn(["replace"])
        hands.record("replace", "a" * 200000)
        self.assertEqual(len(hands.close_turn(token).text), 200000)

    def test_stale_token(self):
        hands = pm.Hands()
        token = hands.open_turn(["replace"])
        self.assertIsNone(hands.close_turn(token + 1))
        hands.record("replace", "still here")
        self.assertEqual(hands.close_turn(token).text, "still here")


class ChangesTest(unittest.TestCase):
    def test_only_the_changes_are_made(self):
        text = "Anna met Ben.\r\nAnnabel was late. The biggest customer were Ohm."
        done = pm.apply_changes(text, [
            {"find": "Anna", "replace": "Ben", "all": True},
            {"find": "Ben", "replace": "Anna", "all": True},
            {"find": "customer were", "replace": "customer was"},
        ])
        self.assertEqual(done, "Ben met Anna.\nAnnabel was late. The biggest customer was Ohm.")
        self.assertEqual(pm.apply_changes("a\nb\nc", [{"find": "b\n", "replace": ""}]), "a\nc")
        self.assertEqual(pm.apply_changes("5 euros, 7 euros", [{"find": "euros", "replace": r"\1$", "all": True}]), r"5 \1$, 7 \1$")

    def test_a_change_that_is_not_clear_changes_nothing(self):
        for changes, words in (
            ([{"find": "cat", "replace": "dog"}], "2 times"),
            ([{"find": "bird", "replace": "dog"}], "not in the selected text"),
            ([{"find": "a cat", "replace": "x"}, {"find": "cat and", "replace": "y"}], "two changes"),
            ([{"find": "", "replace": "x"}], "needs find"),
            ([{"find": "cat"}], "needs find"),
            ([], "list"), ("cat", "list"), ([3], "needs find"),
        ):
            with self.assertRaises(pm.HandsError) as raised:
                pm.apply_changes("a cat and the cat", changes)
            self.assertIn(words, str(raised.exception))

    def test_changes_need_a_selection_that_may_change(self):
        hands = pm.Hands()
        change = [{"find": "helo", "replace": "hello"}]
        hands.open_turn(["task"], selection="helo")
        self.assertRaises(pm.HandsError, hands.change, change)
        token = hands.open_turn(["replace"], selection="helo you")
        self.assertEqual(hands.change(change), pm.RECORD_RESULT)
        self.assertEqual(hands.close_turn(token), pm.Action("replace", "hello you"))
        self.assertRaises(pm.HandsError, hands.change, change)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.hands = pm.Hands()
        self.server = pm.PassportMcpServer(self.hands, port=0)
        self.server.start()
        self.port = self.server.port

    def tearDown(self):
        self.server.close()

    def test_close_is_quick(self):
        began = time.monotonic()
        self.server.close()
        self.assertLess(time.monotonic() - began, 0.25)  # http.server alone takes up to 0.5
        self.assertRaises(OSError, self._conn().request, "GET", "/")

    def _conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def _post(self, body, host=None, origin=None, raw=None):
        conn = self._conn()
        headers = {"Content-Type": "application/json"}
        headers["Host"] = host if host is not None else f"127.0.0.1:{self.port}"
        if origin is not None:
            headers["Origin"] = origin
        data = raw if raw is not None else json.dumps(body).encode("utf-8")
        conn.request("POST", "/mcp", body=data, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        return resp.status, payload

    def _rpc(self, method, params=None, msg_id=1):
        body = {"jsonrpc": "2.0", "method": method, "id": msg_id}
        if params is not None:
            body["params"] = params
        status, payload = self._post(body)
        return status, json.loads(payload)

    def test_initialize(self):
        status, data = self._rpc("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(status, 200)
        result = data["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"]["name"], "passport")

    def test_initialize_unknown_version(self):
        status, data = self._rpc("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(data["result"]["protocolVersion"], "2025-06-18")

    def test_notification_202(self):
        status, payload = self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)
        self.assertEqual(payload, b"")

    def test_ping(self):
        status, data = self._rpc("ping")
        self.assertEqual(data["result"], {})

    def test_tools_list(self):
        status, data = self._rpc("tools/list")
        names = [t["name"] for t in data["result"]["tools"]]
        self.assertEqual(names, ["replace_selection", "do_on_computer", "show_me_how", "draw_to_explain"])

    def test_tools_call_records(self):
        token = self.hands.open_turn(["replace"])
        status, data = self._rpc(
            "tools/call", {"name": "replace_selection", "arguments": {"text": "hi"}}
        )
        self.assertFalse(data["result"]["isError"])
        self.assertEqual(data["result"]["content"][0]["text"], pm.RECORD_RESULT)
        self.assertEqual(self.hands.close_turn(token), pm.Action("replace", "hi"))

    def test_tools_call_with_changes(self):
        token = self.hands.open_turn(["replace"], selection="helo you, helo me")
        call = {"name": "replace_selection", "arguments": {"changes": [{"find": "helo", "replace": "hello"}]}}
        _status, data = self._rpc("tools/call", call)
        self.assertTrue(data["result"]["isError"])
        self.assertIn("2 times", data["result"]["content"][0]["text"])
        call["arguments"]["changes"][0]["all"] = True
        _status, data = self._rpc("tools/call", call)
        self.assertFalse(data["result"]["isError"])
        self.assertEqual(self.hands.close_turn(token), pm.Action("replace", "hello you, hello me"))

    def test_tools_call_no_open_turn(self):
        status, data = self._rpc(
            "tools/call", {"name": "replace_selection", "arguments": {"text": "hi"}}
        )
        self.assertTrue(data["result"]["isError"])

    def test_tools_call_disallowed(self):
        self.hands.open_turn(["replace"])
        status, data = self._rpc(
            "tools/call", {"name": "show_me_how", "arguments": {"goal": "do it"}}
        )
        self.assertTrue(data["result"]["isError"])

    def test_unknown_tool(self):
        status, data = self._rpc("tools/call", {"name": "nope", "arguments": {}})
        self.assertEqual(data["error"]["code"], -32602)

    def test_bad_arguments(self):
        status, data = self._rpc("tools/call", {"name": "replace_selection", "arguments": {}})
        self.assertEqual(data["error"]["code"], -32602)

    def test_unknown_method(self):
        status, data = self._rpc("bogus/method")
        self.assertEqual(data["error"]["code"], -32601)

    def test_bad_host_403(self):
        status, payload = self._post(
            {"jsonrpc": "2.0", "method": "ping", "id": 1}, host="evil.example:1234"
        )
        self.assertEqual(status, 403)

    def test_origin_403(self):
        status, payload = self._post(
            {"jsonrpc": "2.0", "method": "ping", "id": 1}, origin="http://evil.example"
        )
        self.assertEqual(status, 403)

    def test_get_405(self):
        conn = self._conn()
        conn.request("GET", "/mcp", headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 405)

    def test_other_path_404(self):
        conn = self._conn()
        conn.request("GET", "/other", headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 404)

    def test_large_body_413(self):
        big = b"{" + b" " * pm.MAX_BODY + b"}"
        status, payload = self._post(None, raw=big)
        self.assertEqual(status, 413)

    def test_invalid_json_parse_error(self):
        status, payload = self._post(None, raw=b"not json")
        data = json.loads(payload)
        self.assertEqual(data["error"]["code"], -32700)


    def test_missing_jsonrpc_version_is_invalid(self):
        status, payload = self._post({"method": "ping", "id": 1})
        self.assertEqual(json.loads(payload)["error"]["code"], -32600)

    def test_second_server_on_same_port_fails(self):
        other = pm.PassportMcpServer(pm.Hands(), port=self.port)
        with self.assertRaises(OSError):
            other.start(retry_seconds=0.1, retry_interval=0.02, spare_ports=0)
        other.close()

class BindRetryTest(unittest.TestCase):
    def _hold_port(self):
        import socket

        held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held.bind(("127.0.0.1", 0))
        held.listen(1)
        return held, held.getsockname()[1]

    def test_binds_once_the_previous_copy_releases_the_port(self):
        import threading

        held, port = self._hold_port()
        self.addCleanup(held.close)

        def release_later():
            import time

            time.sleep(0.5)
            try:
                held.close()
            except OSError:
                pass

        releaser = threading.Thread(target=release_later, daemon=True)
        releaser.start()

        server = pm.PassportMcpServer(pm.Hands(), port=port)
        self.addCleanup(server.close)
        server.start(retry_interval=0.05, retry_seconds=5.0)
        self.assertEqual(server.port, port)
        releaser.join(timeout=2.0)

    def test_a_port_held_for_the_whole_window_fails_after_the_deadline(self):
        held, port = self._hold_port()
        self.addCleanup(held.close)

        server = pm.PassportMcpServer(pm.Hands(), port=port)
        with self.assertRaises(OSError):
            server.start(retry_interval=0.02, retry_seconds=0.2, spare_ports=0)
        server.close()

    def test_a_port_another_program_keeps_is_replaced_by_the_next_free_one(self):
        held, port = self._hold_port()
        self.addCleanup(held.close)
        server = pm.PassportMcpServer(pm.Hands(), port=port)
        self.addCleanup(server.close)
        server.start(retry_interval=0.02, retry_seconds=0.1)
        self.assertIn(server.port, range(port + 1, port + 1 + pm.SPARE_PORTS))
        self.assertIn(f":{server.port}/", pm._tools_url(server.port))

    def test_address_in_use_detection(self):
        import errno as _errno

        self.assertTrue(pm._is_address_in_use(OSError(_errno.EADDRINUSE, "in use")))
        win = OSError(_errno.EADDRINUSE, "in use")
        win.winerror = 10048
        self.assertTrue(pm._is_address_in_use(win))
        self.assertFalse(pm._is_address_in_use(OSError(_errno.EACCES, "denied")))


class RegisterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.marker = Path(self.tmp.name) / "hermes_mcp.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_command_passed(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return mock.Mock(returncode=0)

        with mock.patch.object(pm, "find_hermes_command", return_value=["/x/hermes", "acp"]):
            ok = pm.register_with_hermes(47821, run=fake_run, marker=self.marker)
        self.assertTrue(ok)
        argv, kwargs = calls[0]
        self.assertEqual(
            argv,
            ["/x/hermes", "config", "set", "mcp_servers.passport.url", pm._tools_url(47821)],
        )
        self.assertEqual(kwargs["timeout"], 60)
        self.assertFalse(kwargs["shell"])
        self.assertTrue(self.marker.exists())

    def test_changed_tools_get_a_new_address(self):
        before = pm._tools_url(47821)
        with mock.patch.object(pm, "TOOLS_VERSION", pm.TOOLS_VERSION + 1):
            self.assertNotEqual(pm._tools_url(47821), before)

    def test_marker_skip(self):
        self.marker.write_text(
            json.dumps({"version": pm.TOOLS_VERSION, "url": pm._tools_url(47821)}), encoding="utf-8"
        )
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return mock.Mock(returncode=0)

        with mock.patch.object(pm, "find_hermes_command", return_value=["/x/hermes", "acp"]):
            ok = pm.register_with_hermes(47821, run=fake_run, marker=self.marker)
        self.assertTrue(ok)
        self.assertEqual(calls, [])

    def test_nonzero_exit(self):
        def fake_run(argv, **kwargs):
            return mock.Mock(returncode=1)

        with mock.patch.object(pm, "find_hermes_command", return_value=["/x/hermes", "acp"]):
            ok = pm.register_with_hermes(47821, run=fake_run, marker=self.marker)
        self.assertFalse(ok)
        self.assertFalse(self.marker.exists())

    def test_no_hermes_command(self):
        with mock.patch.object(pm, "find_hermes_command", return_value=None):
            ok = pm.register_with_hermes(47821, run=mock.Mock(), marker=self.marker)
        self.assertFalse(ok)

    def test_run_raises(self):
        def fake_run(argv, **kwargs):
            raise OSError("boom")

        with mock.patch.object(pm, "find_hermes_command", return_value=["/x/hermes", "acp"]):
            ok = pm.register_with_hermes(47821, run=fake_run, marker=self.marker)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
