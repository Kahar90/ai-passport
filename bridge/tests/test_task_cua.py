import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import json
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from bridge.task_cua import CuaClient, CuaError, ToolResult, find_cua_driver


class QueueStream:
    def __init__(self):
        self._items = queue.Queue()

    def feed(self, data):
        self._items.put(data)

    def feed_eof(self):
        self._items.put(None)

    def readline(self):
        item = self._items.get()
        if item is None:
            return b""
        return item


class FakeStdin:
    def __init__(self, process):
        self.process = process
        self.closed = False
        self._buffer = b""

    def write(self, data):
        if self.closed:
            raise ValueError("stdin closed")
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._buffer += data
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if line.strip():
                self.process.receive_line(line)

    def flush(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self.process.stdin_closed()


class FakeDriverProcess:
    def __init__(self, responder=None):
        self.stdout = QueueStream()
        self.stdin = FakeStdin(self)
        self.responder = responder
        self.messages = []
        self.lock = threading.Lock()
        self.returncode = None
        self.killed = False
        self.waits = []

    def receive_line(self, line):
        message = json.loads(line.decode("utf-8"))
        with self.lock:
            self.messages.append(message)
        if self.responder is not None:
            reply = self.responder(message)
            if reply is not None:
                self.send(reply)

    def send(self, message):
        self.stdout.feed((json.dumps(message) + "\n").encode("utf-8"))

    def stdin_closed(self):
        if self.returncode is None:
            self.returncode = 0
        self.stdout.feed_eof()

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired("cua-driver", timeout)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()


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


def initialize_reply(message, tools=None, call=None):
    method = message.get("method")
    if "id" not in message:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "serverInfo": {"name": "fake", "version": "1"},
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {"tools": tools if tools is not None else []},
        }
    if method == "tools/call":
        if call is not None:
            return call(message)
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {"content": [], "isError": False},
        }
    return {"jsonrpc": "2.0", "id": message["id"], "result": {}}


def make_client(process, timeout=1.0):
    fake = FakePopen(process)
    client = CuaClient("cua-driver", popen=fake, timeout=timeout)
    return client, fake


class FindCuaDriverTests(unittest.TestCase):
    def test_prefers_localappdata_file_then_path_then_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}, clear=False):
                expected = os.path.join(
                    tmp,
                    "Programs",
                    "Cua",
                    "cua-driver",
                    "bin",
                    "cua-driver.exe",
                )
                with mock.patch(
                    "bridge.task_cua.shutil.which",
                    return_value=r"C:\tools\cua-driver.exe",
                ):
                    self.assertEqual(find_cua_driver(), r"C:\tools\cua-driver.exe")
                os.makedirs(os.path.dirname(expected), exist_ok=True)
                with open(expected, "wb") as handle:
                    handle.write(b"fake")
                with mock.patch(
                    "bridge.task_cua.shutil.which",
                    return_value=r"C:\tools\cua-driver.exe",
                ):
                    self.assertEqual(find_cua_driver(), expected)
                os.remove(expected)
                with mock.patch("bridge.task_cua.shutil.which", return_value=None):
                    self.assertIsNone(find_cua_driver())


class CuaClientTests(unittest.TestCase):
    def test_handshake_order_and_parameters(self):
        process = FakeDriverProcess(lambda message: initialize_reply(message))
        client, fake = make_client(process)
        client.start()
        self.addCleanup(client.close)
        methods = [message.get("method") for message in process.messages]
        self.assertEqual(methods, ["initialize", "notifications/initialized"])
        init = process.messages[0]
        self.assertEqual(init["jsonrpc"], "2.0")
        self.assertEqual(
            init["params"],
            {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "Passport", "version": "1"},
                "capabilities": {},
            },
        )
        notification = process.messages[1]
        self.assertNotIn("id", notification)
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv, ["cua-driver", "mcp"])
        self.assertEqual(kwargs["stdin"], subprocess.PIPE)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)

    def test_tools_and_call_result_mapping(self):
        raw_tools = [
            {
                "name": "click",
                "description": "Click",
                "inputSchema": {"type": "object"},
            }
        ]

        def reply_call(message):
            arguments = message["params"]["arguments"]
            if arguments.get("fail"):
                return {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32000, "message": "denied"},
                }
            return {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {
                    "content": [
                        {"type": "text", "text": "first"},
                        {
                            "type": "image",
                            "data": "AAAA",
                            "mimeType": "image/png",
                        },
                        {"type": "text", "text": "second"},
                        {
                            "type": "image",
                            "data": "BBBB",
                            "mimeType": "image/png",
                        },
                    ],
                    "isError": True,
                },
            }

        process = FakeDriverProcess(
            lambda message: initialize_reply(message, tools=raw_tools, call=reply_call)
        )
        client, fake = make_client(process)
        client.start()
        self.addCleanup(client.close)
        self.assertEqual(client.tools(), raw_tools)
        result = client.call("click", {"x": 1})
        self.assertEqual(
            result,
            ToolResult(
                text="first\nsecond",
                image=("image/png", "BBBB"),
                is_error=True,
            ),
        )
        call_message = [
            message
            for message in process.messages
            if message.get("method") == "tools/call"
        ][0]
        self.assertEqual(
            call_message["params"],
            {"name": "click", "arguments": {"x": 1}},
        )
        error_result = client.call("click", {"fail": True})
        self.assertEqual(
            error_result,
            ToolResult(text="denied", image=None, is_error=True),
        )

    def test_call_timeout_raises_cua_error(self):
        def slow_call(message):
            return None

        process = FakeDriverProcess(
            lambda message: initialize_reply(message, call=slow_call)
        )
        client, fake = make_client(process, timeout=0.05)
        client.start()
        self.addCleanup(client.close)
        with self.assertRaises(CuaError):
            client.call("slow", {}, timeout=0.05)

    def test_close_unblocks_pending_call_and_is_idempotent(self):
        started = threading.Event()

        def slow_call(message):
            started.set()
            return None

        process = FakeDriverProcess(
            lambda message: initialize_reply(message, call=slow_call)
        )
        client, fake = make_client(process, timeout=10.0)
        client.start()
        errors = []

        def worker():
            try:
                client.call("slow", {}, timeout=10.0)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(started.wait(1.0))
        began = time.monotonic()
        client.close()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CuaError)
        self.assertEqual(str(errors[0]), "closed")
        client.close()
        self.assertFalse(process.killed)
        self.assertEqual(len(process.waits), 1)

    def test_kill_ends_the_controller_mid_action(self):
        started = threading.Event()

        def slow_call(message):
            started.set()
            return None

        process = FakeDriverProcess(
            lambda message: initialize_reply(message, call=slow_call)
        )
        client, fake = make_client(process, timeout=10.0)
        client.start()
        errors = []
        thread = threading.Thread(
            target=lambda: errors.append(
                self.assertRaises(CuaError, client.call, "type_text", {}, timeout=10.0)
            )
        )
        thread.start()
        self.assertTrue(started.wait(1.0))
        client.kill()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(process.killed)
        client.close()

    def test_process_exit_unblocks_pending_call(self):
        started = threading.Event()

        def slow_call(message):
            started.set()
            return None

        process = FakeDriverProcess(
            lambda message: initialize_reply(message, call=slow_call)
        )
        client, fake = make_client(process, timeout=10.0)
        client.start()
        self.addCleanup(client.close)
        errors = []

        def worker():
            try:
                client.call("slow", {}, timeout=10.0)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(started.wait(1.0))
        process.stdin_closed()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CuaError)

    def test_environment_filters_secret_like_names(self):
        env = {
            "SAFE_VALUE": "ok",
            "DEEPSEEK_API_KEY": "a",
            "github_token": "b",
            "my_Secret": "c",
            "DB_PASSWORD": "d",
        }
        process = FakeDriverProcess(lambda message: initialize_reply(message))
        fake = FakePopen(process)
        with mock.patch.dict(os.environ, env, clear=True):
            client = CuaClient("C:\\Cua\\cua-driver.exe", popen=fake, timeout=1.0)
            client.start()
            self.addCleanup(client.close)
            _, kwargs = fake.calls[0]
            self.assertEqual(kwargs["env"], {"SAFE_VALUE": "ok"})
            if os.name == "nt":
                self.assertEqual(kwargs["creationflags"], 0x08000000)

    def test_launch_failure_raises_cua_error(self):
        fake = FakePopen(launch_exc=OSError("missing"))
        client = CuaClient("cua-driver", popen=fake, timeout=1.0)
        with self.assertRaises(CuaError):
            client.start()


if __name__ == "__main__":
    unittest.main()
