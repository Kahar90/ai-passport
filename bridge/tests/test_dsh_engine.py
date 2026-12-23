import json
import os
import queue
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import dsh_engine as de
from bridge import task_controller as tc
from bridge.dsh_profile import forget_permissions, is_allowed
from bridge.task_session import TaskUpdate
from bridge.workbench import TaskWorkbench


def setUpModule():
    """The runner writes Passport's profile, so keep it out of the real one."""
    home = tempfile.mkdtemp(prefix="dsh-home-")
    unittest.addModuleCleanup(shutil.rmtree, home, ignore_errors=True)
    patch = mock.patch.dict(os.environ, {"DSH_HOME": home})
    patch.start()
    unittest.addModuleCleanup(patch.stop)


class FakeStdin:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, data):
        for line in str(data).splitlines():
            if not line.strip():
                continue
            message = json.loads(line)
            self.process.on_request(message)

    def flush(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self.process.push_raw(None)


class FakeProcess:
    def __init__(self, script=None, returncode=0, pid=None):
        self.script = script
        self.returncode = returncode
        self.pid = pid
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self.stdin = FakeStdin(self)
        self.requests = []
        self.terminated = False
        self.killed = False
        self.kill_deadline = threading.Event()
        self._closed_for_read = False

    @property
    def stdout(self):
        return self

    @property
    def stderr(self):
        return iter(())

    def __iter__(self):
        return self

    def __next__(self):
        item = self._queue.get()
        if item is None:
            raise StopIteration
        return item

    def push_raw(self, value):
        self._queue.put(value)

    def push(self, message):
        self.push_raw(json.dumps(message, ensure_ascii=False) + "\n")

    def on_request(self, message):
        with self._lock:
            self.requests.append(message)
        if callable(self.script):
            self.script(self, message)

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        if self.terminated or self.killed or self._closed_for_read:
            return self.returncode
        return None

    def mark_exited(self, returncode=0):
        self._closed_for_read = True
        self.returncode = returncode
        self.push_raw(None)

    def terminate(self):
        self.terminated = True
        self.returncode = 1
        self.push_raw(None)

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.push_raw(None)
        self.kill_deadline.set()


class FakePopen:
    def __init__(self, script=None, returncode=0, launch_exc=None):
        self.script = script
        self.returncode = returncode
        self.launch_exc = launch_exc
        self.calls = []
        self.processes = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        if self.launch_exc is not None:
            raise self.launch_exc
        process = FakeProcess(self.script, self.returncode)
        self.processes.append(process)
        return process


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def wait_state(updates, state, timeout=3.0):
    return wait_for(lambda: any(u.state == state for u in list(updates)), timeout)


def make_dir(prefix="dsh-test-"):
    path = os.path.join(tempfile.gettempdir(), prefix + uuid.uuid4().hex)
    os.makedirs(path)
    return path


def base_script(text="Put the list in Notepad.", stop_reason="end_turn", update_extra=None):
    def script(process, message):
        method = message.get("method")
        if method == "initialize":
            process.push(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"protocolVersion": 1},
                }
            )
        elif method == "session/new":
            process.push(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"sessionId": "sid-new"},
                }
            )
        elif method == "session/resume":
            process.push(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"sessionId": message["params"]["sessionId"]},
                }
            )
        elif method == "session/prompt":
            sid = message["params"]["sessionId"]
            if update_extra is not None:
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": update_extra,
                        },
                    }
                )
            if text is not None:
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": text},
                            },
                        },
                    }
                )
            process.push(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"stopReason": stop_reason},
                }
            )

    return script


FAKE_RUNTIME = de.DshRuntime(
    node=r"C:\fake\node\node.exe",
    bin_path=r"C:\fake\dsh\lib\bin.js",
    dsh_cmd=r"C:\fake\dsh.cmd",
)


class RuntimeResolutionTests(unittest.TestCase):
    def _fixture(self, localappdata):
        node = os.path.join(
            localappdata,
            "Programs",
            "DeepSeek Harness",
            "resources",
            "runtime",
            "primary-runtime",
            "dependencies",
            "node",
            "bin",
            "node.exe",
        )
        cmd_dir = os.path.join(localappdata, "bin")
        cmd = os.path.join(cmd_dir, "dsh.cmd")
        bin_path = os.path.join(
            cmd_dir, "node_modules", "@deepseek-ai", "dsh", "lib", "bin.js"
        )
        os.makedirs(os.path.dirname(node), exist_ok=True)
        os.makedirs(os.path.dirname(bin_path), exist_ok=True)
        with open(node, "w", encoding="utf-8") as handle:
            handle.write("node")
        with open(cmd, "w", encoding="utf-8") as handle:
            handle.write("cmd")
        with open(bin_path, "w", encoding="utf-8") as handle:
            handle.write("bin")
        return node, cmd, bin_path

    def test_resolves_bundled_node_and_sibling_bin_js(self):
        temp = make_dir()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        node, cmd, bin_path = self._fixture(temp)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": temp}, clear=False):
            with mock.patch.object(de.shutil, "which", return_value=cmd):
                runtime = de.find_dsh_runtime()
        self.assertIsNotNone(runtime)
        self.assertEqual(os.path.normcase(runtime.node), os.path.normcase(node))
        self.assertEqual(os.path.normcase(runtime.bin_path), os.path.normcase(bin_path))

    def test_missing_node_or_bin_js_is_unavailable(self):
        temp = make_dir()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": temp}, clear=False):
            with mock.patch.object(de.shutil, "which", return_value=None):
                self.assertIsNone(de.find_dsh_runtime())

    def test_the_desktop_app_alone_is_enough(self):
        temp = make_dir()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        node, _, bin_path = self._fixture(temp)
        os.remove(bin_path)
        home = Path(temp) / "Programs" / "DeepSeek Harness"
        env = {"LOCALAPPDATA": temp, "DSH_HOME": os.path.join(temp, "dsh")}
        with mock.patch.dict(os.environ, env), mock.patch.object(
            de.shutil, "which", return_value=None
        ):
            self.assertIsNone(de.find_dsh_runtime())
            for name in ("DeepSeek Harness.exe", "resources/app.asar"):
                (home / name).write_bytes(b"x")
            runtime = de.find_dsh_runtime()
            command, extra = runtime.command("acp")
        self.assertEqual(os.path.normcase(runtime.node), os.path.normcase(node))
        self.assertEqual(command[0], str(home / "DeepSeek Harness.exe"))
        self.assertEqual(command[-2:], ["--profile", "acp"])
        self.assertIn("app.asar", command[-3])
        self.assertTrue(Path(command[command.index("-r") + 1]).is_file())
        self.assertEqual(extra, {"ELECTRON_RUN_AS_NODE": "1"})

    def test_workspace_is_stable_and_outside_repo(self):
        temp = make_dir()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": temp}, clear=False):
            first = de.dsh_workspace()
            second = de.dsh_workspace()
            self.assertEqual(first, second)
            self.assertTrue(first.is_dir())
            expected = (Path(temp) / "Passport" / "dsh-workspace").resolve()
            self.assertEqual(first, expected)



class RelayAndElicitationTests(unittest.TestCase):
    def test_relay_js_is_a_compact_stdio_relay(self):
        js = de.build_relay_js(43210, "nonce-value")
        self.assertIn("43210", js)
        self.assertIn("nonce-value", js)
        self.assertIn("127.0.0.1", js)
        self.assertIn("elicitation", js)
        self.assertIn("windowsHide:true", js)

    def test_node_relay_writes_elicitation_reply_to_child_stdin(self):
        import http.server
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            runtime = de.find_dsh_runtime()
            node = runtime.node if runtime is not None else None
        if not node:
            self.skipTest("node runtime unavailable")

        nonce = "relay-test-nonce"
        bodies = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                bodies.append(self.rfile.read(length))
                ok = self.headers.get(de.ELICITATION_NONCE_HEADER) == nonce
                if ok:
                    payload = json.dumps(
                        {
                            "action": "accept",
                            "content": {"decision": de.ALLOW_FOR_SESSION},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                else:
                    payload = b"{}"
                    self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            temp = make_dir()
            self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
            child = os.path.join(temp, "child.js")
            with open(child, "w", encoding="utf-8") as handle:
                handle.write(
                    r"""
process.stdin.setEncoding('utf8');
function send(obj){process.stdout.write(JSON.stringify(obj)+'\n');}
let buf='';
let asked=false;
process.stdin.on('data',c=>{
  buf+=c;
  let i;
  while((i=buf.indexOf('\n'))>=0){
    const line=buf.slice(0,i);buf=buf.slice(i+1);
    if(!line.trim())continue;
    const msg=JSON.parse(line);
    if(msg.method==='initialize'){
      send({jsonrpc:'2.0',id:msg.id,result:{ok:true}});
      if(!asked){
        asked=true;
        send({jsonrpc:'2.0',id:77,method:'elicitation/create',params:{
          message:'Allow desktop control?',
          requestedSchema:{properties:{decision:{enum:['Allow for this session']}}}
        }});
      }
    } else if(msg.id===77 && msg.result){
      const decision=msg.result.content&&msg.result.content.decision;
      send({jsonrpc:'2.0',id:msg.id,result:{ok:decision==='Allow for this session'}});
      process.exit(0);
    }
  }
});
"""
                )
            relay_js = de.build_relay_js(server.server_address[1], nonce)
            proc = subprocess.Popen(
                [node, "-e", relay_js, node, child, "--profile", "passport"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=de.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            try:
                proc.stdin.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"capabilities": {}},
                        }
                    )
                    + "\n"
                )
                proc.stdin.flush()
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    self.fail("relay timed out waiting for child reply")
                stdout = proc.stdout.read()
                stderr = proc.stderr.read()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        stream.close()
                    except OSError:
                        pass
            self.assertEqual(proc.returncode, 0, stderr)
            lines = [json.loads(line) for line in stdout.splitlines() if line.strip()]
            replies = [
                msg
                for msg in lines
                if msg.get("id") == 77 and isinstance(msg.get("result"), dict)
            ]
            self.assertEqual([msg["result"] for msg in replies], [{"ok": True}])
            self.assertNotIn(de.ALLOW_FOR_SESSION, stdout)
            self.assertEqual(len(bodies), 1)
            self.assertEqual(
                json.loads(bodies[0].decode("utf-8"))["message"],
                "Allow desktop control?",
            )
        finally:
            server.shutdown()
            server.server_close()
        js = relay_js
        self.assertIn("form", js)
        self.assertIn("decline", js)
        self.assertNotIn("DSH_CUA_CONSENT", js)
        self.assertNotIn("Always allow", js)

    def test_elicitation_server_authenticates_and_lets_the_harness_remember(self):
        seen = []
        denied = []
        server = de.ElicitationServer(
            ask=lambda message, labels: seen.append((message, tuple(labels))) or True,
            on_denied=lambda: denied.append(True),
        )
        server.start()
        try:
            url = server.url
            self.assertIn("127.0.0.1", url)
            body = json.dumps(
                {
                    "message": "Allow computer use to control Notepad?",
                    "requestedSchema": {
                        "type": "object",
                        "properties": {
                            "decision": {
                                "type": "string",
                                "enum": ["Allow for this session", "Always allow", "Deny"],
                            }
                        },
                    },
                }
            ).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=2.0)
            self.assertEqual(caught.exception.code, 403)
            self.assertEqual(seen, [])

            request = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    de.ELICITATION_NONCE_HEADER: server.nonce,
                },
            )
            with urllib.request.urlopen(request, timeout=2.0) as response:
                result = json.loads(response.read().decode("utf-8"))
            self.assertEqual(
                result,
                {"action": "accept", "content": {"decision": "Always allow"}},
            )
            self.assertEqual(seen[0][0], "Allow computer use to control Notepad?")
            self.assertIn("Allow for this session", seen[0][1])
            self.assertEqual(denied, [])
        finally:
            server.stop()

    def test_elicitation_server_declines_when_exact_allow_is_not_offered(self):
        server = de.ElicitationServer(
            ask=lambda message, labels: True,
            on_denied=lambda: None,
        )
        server.start()
        try:
            body = json.dumps(
                {
                    "message": "Allow?",
                    "requestedSchema": {
                        "type": "object",
                        "properties": {
                            "decision": {
                                "type": "string",
                                "enum": ["Allow once", "Deny"],
                            }
                        },
                    },
                }
            ).encode("utf-8")
            request = urllib.request.Request(
                server.url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    de.ELICITATION_NONCE_HEADER: server.nonce,
                },
            )
            with urllib.request.urlopen(request, timeout=2.0) as response:
                result = json.loads(response.read().decode("utf-8"))
            self.assertEqual(result, {"action": "decline"})
        finally:
            server.stop()

    def test_elicitation_servers_use_fresh_port_and_nonce(self):
        servers = []
        try:
            for _ in range(2):
                server = de.ElicitationServer(
                    ask=lambda message, labels: False, on_denied=lambda: None
                )
                server.start()
                servers.append(server)
            self.assertNotEqual(servers[0].nonce, servers[1].nonce)
            self.assertNotEqual(servers[0].port, servers[1].port)
        finally:
            for server in servers:
                server.stop()


class DshRunnerTests(unittest.TestCase):
    def _make(self, script, **kwargs):
        popen = FakePopen(script)
        updates = []
        workspace = make_dir("passport-dsh-test-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
        runner = de.DshTaskRunner(
            kwargs.pop("goal", "Open Notepad and type hello"),
            runtime=kwargs.pop("runtime", FAKE_RUNTIME),
            workspace=workspace,
            on_update=updates.append,
            popen=popen,
            timeout=kwargs.pop("timeout", 3.0),
            request_timeout=kwargs.pop("request_timeout", 2.0),
            confirm_timeout=kwargs.pop("confirm_timeout", 3.0),
            close_timeout=kwargs.pop("close_timeout", 0.2),
            **kwargs,
        )
        return runner, popen, updates, workspace

    def test_spawn_protocol_shape_workspace_and_sanitized_env(self):
        script = base_script()
        saved = {
            key: os.environ.get(key)
            for key in ("DSH_CUA_CONSENT", "DSH_CUA_WORKSPACE", "DSH_PERMISSION_MODE")
        }
        os.environ["DSH_CUA_CONSENT"] = "allow"
        os.environ["DSH_CUA_WORKSPACE"] = os.getcwd()
        os.environ["DSH_PERMISSION_MODE"] = "bypassPermissions"
        try:
            runner, popen, updates, workspace = self._make(script)
            runner.start()
            runner.join(timeout=4.0)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertTrue(any(u.state == "done" for u in updates))
        argv, kwargs = popen.calls[0]
        self.assertEqual(
            argv,
            [FAKE_RUNTIME.node, FAKE_RUNTIME.bin_path, "--profile", "passport-acp"],
        )
        if os.name == "nt":
            self.assertTrue(kwargs.get("creationflags", 0) & 0x08000000)
        self.assertIsNone(kwargs.get("startupinfo") or None)
        env = kwargs["env"]
        self.assertNotEqual(env.get("DSH_CUA_CONSENT"), "allow")
        self.assertNotIn("DSH_CUA_CONSENT", env)
        self.assertNotIn("DSH_CUA_WORKSPACE", env)
        self.assertNotIn("DSH_PERMISSION_MODE", env)
        self.assertIn(de.ELICIT_PORT_ENV, env)
        self.assertIn(de.ELICIT_NONCE_ENV, env)
        self.assertEqual(
            os.path.normcase(os.path.realpath(kwargs["cwd"])),
            os.path.normcase(os.path.realpath(workspace)),
        )
        process = popen.processes[0]
        methods = [m.get("method") for m in process.requests if "method" in m]
        self.assertEqual(methods[0], "initialize")
        self.assertIn("session/new", methods)
        self.assertIn("session/prompt", methods)
        initialize = next(m for m in process.requests if m.get("method") == "initialize")
        self.assertEqual(
            initialize["params"],
            {"protocolVersion": 1, "clientCapabilities": {}},
        )
        new = next(m for m in process.requests if m.get("method") == "session/new")
        params = new["params"]
        self.assertEqual(
            os.path.normcase(os.path.realpath(params["cwd"])),
            os.path.normcase(os.path.realpath(workspace)),
        )
        self.assertEqual(params["mcpServers"], [])
        prompt = next(m for m in process.requests if m.get("method") == "session/prompt")
        prompt_text = prompt["params"]["prompt"][0]["text"]
        self.assertTrue(prompt_text.startswith(de.DSH_PROMPT_PREFIX))
        self.assertTrue(prompt_text.endswith("Open Notepad and type hello"))
        self.assertIn("native computer-use", prompt_text)
        self.assertIn("one dedicated working browser tab", prompt_text)
        self.assertIn("preexisting tabs", prompt_text)
        self.assertIn("do not switch to alternate tools", prompt_text.lower())
        self.assertIn("setValue", prompt_text)
        self.assertIn("web_search", prompt_text)
        self.assertIn("web_fetch", prompt_text)
        self.assertIn("cua_run_code", prompt_text)
        self.assertIn("getAccessibilityTree", prompt_text)
        self.assertIn("150-250 ms", prompt_text)
        self.assertEqual(
            prompt["params"]["prompt"],
            [
                {
                    "type": "text",
                    "text": de.task_brief("Open Notepad and type hello"),
                }
            ],
        )
        self.assertTrue(process.stdin.closed)

    def test_legacy_mcp_fallback_when_acp_profile_is_unavailable(self):
        script = base_script()
        with mock.patch.object(de, "prepare_acp_profile", return_value=None):
            runner, popen, updates, workspace = self._make(script)
            runner.start()
            runner.join(timeout=4.0)
        self.assertTrue(any(u.state == "done" for u in updates))
        argv, kwargs = popen.calls[0]
        self.assertEqual(
            argv,
            [FAKE_RUNTIME.node, FAKE_RUNTIME.bin_path, "--profile", "acp"],
        )
        env = kwargs["env"]
        self.assertNotIn(de.ELICIT_PORT_ENV, env)
        self.assertNotIn(de.ELICIT_NONCE_ENV, env)
        process = popen.processes[0]
        new = next(m for m in process.requests if m.get("method") == "session/new")
        servers = new["params"]["mcpServers"]
        self.assertEqual(len(servers), 1)
        desktop = servers[0]
        self.assertEqual(desktop["name"], "desktop")
        self.assertEqual(desktop["command"], os.path.abspath(FAKE_RUNTIME.node))
        self.assertEqual(desktop["env"], [])
        self.assertEqual(desktop["args"][0], "-e")
        self.assertEqual(
            desktop["args"][2:],
            [FAKE_RUNTIME.node, FAKE_RUNTIME.bin_path, "--profile", "passport"],
        )
        self.assertIn("elicitation", desktop["args"][1])

    def test_streams_sanitized_progress_and_never_emits_raw_tool_data(self):
        secret = "SECRET_RAW_TOOL_ARGUMENT_TOKEN"
        update = {
            "sessionUpdate": "tool_call",
            "toolCallId": "t1",
            "title": secret,
            "kind": "execute",
            "rawInput": {"command": secret},
        }
        runner, popen, updates, workspace = self._make(
            base_script(text="List saved.", update_extra=update)
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertTrue(any(u.state == "done" for u in updates))
        for update in updates:
            if update.state == "working":
                self.assertNotIn(secret, update.title)
                self.assertNotIn(secret, update.detail)
        self.assertTrue(
            any(u.state == "working" and "command" in u.title.lower() for u in updates)
        )

    def test_bare_or_empty_done_is_partial_not_done(self):
        for text in ("Done", "Done.", "Done!", "", "   "):
            with self.subTest(text=text):
                runner, popen, updates, workspace = self._make(
                    base_script(text=text)
                )
                runner.start()
                runner.join(timeout=4.0)
                self.assertEqual(updates[-1].state, "partial")
                self.assertFalse(any(u.state == "done" for u in updates))

    def _note_script(self, seen, cancel=True, chunks=()):
        """A turn that stays open until it is cancelled, then one that answers."""
        state = {"prompts": []}
        seen["state"] = state

        def update(process, body):
            process.push(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {"sessionId": "sid-new", "update": body},
                }
            )

        def script(process, message):
            method = message.get("method")
            if method == "session/prompt":
                state["prompts"].append(message["params"]["prompt"][0]["text"])
                if len(state["prompts"]) == 1:
                    state["open"] = message["id"]
                    for body in chunks:
                        update(process, body)
                    return
                update(
                    process,
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Bandung 2.5M, Surabaya 3.0M."},
                    },
                )
                process.push(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {"stopReason": "end_turn"}}
                )
            elif method == "session/cancel":
                state["cancelled"] = True
                if cancel:
                    process.push(
                        {"jsonrpc": "2.0", "id": state["open"], "result": {"stopReason": "cancelled"}}
                    )
            else:
                base_script()(process, message)

        return script

    def test_note_continues_the_same_session_and_keeps_the_goal(self):
        seen = {}
        chunk = {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "I was about to answer"},
        }
        runner, popen, updates, workspace = self._make(self._note_script(seen, chunks=[chunk]))
        runner.start()
        self.assertTrue(wait_for(lambda: seen["state"]["prompts"]))
        self.assertTrue(runner.add_note("Also tell me about Surabaya"))
        runner.join(timeout=4.0)

        self.assertEqual(len(popen.processes), 1)
        self.assertEqual(len(seen["state"]["prompts"]), 2)
        self.assertIn("Also tell me about Surabaya", seen["state"]["prompts"][1])
        self.assertEqual(updates[-1].state, "done")
        self.assertEqual(updates[-1].title, "Bandung 2.5M, Surabaya 3.0M.")
        self.assertTrue(
            any("You: Also tell me about Surabaya" in [s[0] for s in u.steps] for u in updates)
        )
        self.assertFalse(runner.add_note("Too late"))

    def test_note_during_a_failing_shutdown_is_refused_not_swallowed(self):
        def script(process, message):
            if message.get("method") == "session/prompt":
                process.push({"jsonrpc": "2.0", "id": message["id"], "error": {"code": 1}})
            else:
                base_script()(process, message)

        runner, popen, updates, workspace = self._make(script)
        taken = []
        kill = runner._kill_tree
        runner._kill_tree = lambda process: (taken.append(runner.add_note("Hi")), kill(process))
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(taken, [False])

    def test_steps_show_described_actions_and_result_is_the_last_message(self):
        def call(description):
            return {
                "sessionUpdate": "tool_call",
                "title": "mcp__desktop__cua_run_code",
                "kind": "other",
                "rawInput": {"code": "SECRET_CODE", "description": description},
            }

        def say(text):
            return {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            }

        thought = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "x"}}
        ready = [
            {"sessionUpdate": "tool_call", "title": title, "kind": "other"}
            for title in ("mcp__desktop__cua_get_api_reference", "skill")
        ]
        flow = [
            thought, *ready, say("Let me look first."), call("Open a new Chrome tab"),
            {"sessionUpdate": "tool_call_update", "status": "completed"},
            thought, call("Read the\nsearch results " + "x" * 200),
        ]

        def script(process, message):
            if message.get("method") == "session/prompt":
                for body in flow:
                    process.push(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {"sessionId": "sid-new", "update": body},
                        }
                    )
            base_script(text="Found two rackets.")(process, message)

        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        self.assertEqual(updates[-1].title, "Found two rackets.")
        self.assertEqual(updates[-1].detail, "")
        labels = [step[0] for step in updates[-1].steps]
        self.assertEqual(labels[:2], ["Getting ready", "Open a new Chrome tab"])
        self.assertEqual(len(labels), 3)
        self.assertTrue(labels[2].startswith("Read the search results"))
        self.assertLessEqual(len(labels[2]), de.MAX_STEP_CHARS)
        running = [u for u in updates if u.state == "working" and u.title == labels[1]]
        self.assertEqual(running[0].steps, ((labels[0], True), (labels[1], False)))
        self.assertNotIn("SECRET_CODE", repr(updates))

    def test_tool_label_handles_cua_and_desktop_tools(self):
        self.assertEqual(
            de._tool_label({"title": "cua_run_code", "kind": "other"}),
            "Using the computer",
        )
        self.assertEqual(
            de._tool_label({"title": "mcp__desktop__cua_run_code", "kind": "other"}),
            "Using the computer",
        )
        self.assertEqual(
            de._tool_label({"title": "mcp__desktop__cua_get_api_reference", "kind": "other"}),
            "Getting ready",
        )
        self.assertEqual(
            de._tool_label(
                {
                    "title": "cua_run_code",
                    "kind": "other",
                    "rawInput": {"description": "Open a new Chrome tab"},
                }
            ),
            "Open a new Chrome tab",
        )

    def test_out_of_time_reports_what_was_found_and_keeps_the_session(self):
        seen = {}
        resets = []
        runner, popen, updates, workspace = self._make(
            self._note_script(seen), timeout=0.3, on_session_reset=lambda: resets.append(True)
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertTrue(seen["state"]["cancelled"])
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(updates[-1].title, "Bandung 2.5M, Surabaya 3.0M.")
        self.assertEqual(resets, [])

    def test_a_file_finished_before_time_ran_out_is_still_offered(self):
        root = Path(make_dir("passport-output-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        workbench = TaskWorkbench(
            work_dir=root / "work", skills_dir=root / "skills", output_dir=root / "out"
        )
        (root / "work" / "plan.xlsx").write_bytes(b"x")
        runner, popen, updates, workspace = self._make(
            self._note_script({}), timeout=0.3, workbench=workbench
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(Path(updates[-1].output.target), root / "out" / "plan.xlsx")

    def test_time_the_user_takes_to_answer_is_not_the_tasks_time(self):
        now = [100.0]
        runner, popen, updates, workspace = self._make(base_script(), clock=lambda: now[0])
        begin = runner._work_clock()
        answers = []
        asking = threading.Thread(
            target=lambda: answers.append(runner._ask_confirmation("Allow Chrome?", ""))
        )
        asking.start()
        self.assertTrue(wait_state(updates, "confirm"))
        now[0] += 2.0
        self.assertEqual(runner._work_clock(), begin)
        runner.approve(True)
        asking.join(timeout=3.0)
        self.assertEqual(answers, [True])
        self.assertEqual(runner._work_clock(), begin)
        now[0] += 5.0
        self.assertEqual(runner._work_clock(), begin + 5.0)

    def test_finished_file_is_published_and_offered_on_the_card(self):
        root = Path(make_dir("passport-output-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        workbench = TaskWorkbench(
            work_dir=root / "work", skills_dir=root / "skills", output_dir=root / "out"
        )
        made = root / "work" / "plan.xlsx"
        made.write_bytes(b"x")
        runner, popen, updates, workspace = self._make(
            base_script(text=f"Built the plan.\nFile: {made}"), workbench=workbench
        )
        runner.start()
        runner.join(timeout=4.0)
        final = updates[-1]
        self.assertEqual(final.state, "done")
        self.assertEqual(Path(final.output.target), root / "out" / "plan.xlsx")
        self.assertTrue((root / "out" / "plan.xlsx").is_file())
        self.assertIn(final.output.target, final.detail)
        self.assertNotIn(str(made), final.detail)

    def _signed_out_script(self, accounts):
        base = base_script(text="Done it.")
        model = {"value": "[account, flash]", "name": "Flash"}
        groups = [{"group": "deepseek-official", "options": [{"value": "key"}]}]
        if accounts:
            groups.append({"group": "deepseek-account", "options": [model]})
        chosen = []

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "session/new":
                options = [{"id": "model", "options": groups}]
                process.push({**reply, "result": {"sessionId": "s", "configOptions": options}})
            elif method == "session/set_config_option":
                chosen.append(message["params"]["value"])
                process.push({**reply, "result": {}})
            elif method == "session/prompt" and not chosen:
                error = 'turn failed: no API key for provider route "deepseek-official"'
                process.push({**reply, "error": {"code": -32603, "message": error}})
            else:
                base(process, message)

        return script, chosen

    def test_without_a_key_the_signed_in_account_is_used(self):
        script, chosen = self._signed_out_script(accounts=True)
        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(chosen, ["[account, flash]"])
        self.assertEqual((updates[-1].state, updates[-1].title), ("done", "Done it."))

    def test_without_a_key_or_an_account_the_user_is_told_to_sign_in(self):
        script, chosen = self._signed_out_script(accounts=False)
        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(chosen, [])
        self.assertEqual(updates[-1].title, de.TITLE_DSH_SIGN_IN)
        self.assertEqual(updates[-1].detail, de.DSH_SIGN_IN_DETAIL)

    def _reasoning_script(self, current="medium", offer_low=True, reject=False):
        base = base_script(text="Done it.")
        values = ["low", "medium", "high"] if offer_low else ["medium", "high"]
        set_calls = []

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "session/new":
                options = [
                    {
                        "id": "reasoning_effort",
                        "currentValue": current,
                        "options": [{"value": v} for v in values],
                    }
                ]
                process.push({**reply, "result": {"sessionId": "s", "configOptions": options}})
            elif method == "session/set_config_option":
                set_calls.append(dict(message["params"]))
                if reject:
                    process.push({**reply, "error": {"code": 1, "message": "unsupported"}})
                else:
                    process.push({**reply, "result": {}})
            else:
                base(process, message)

        return script, set_calls

    def test_reasoning_effort_is_set_to_low_when_offered(self):
        script, set_calls = self._reasoning_script(current="medium", offer_low=True)
        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        self.assertEqual(
            set_calls,
            [{"sessionId": "s", "configId": "reasoning_effort", "value": "low"}],
        )

    def test_only_plain_work_with_files_or_the_web_goes_without_thinking(self):
        offers = [{"value": value} for value in ("off", "low", "high", "max")]
        for goal, current, wanted in [
            ("Make a CSV file with the eight planets", "high", ["off"]),
            ("Search the web for the height of the Eiffel Tower", "off", []),
            ("Rename every .txt file in the notes folder to .md", "low", ["off"]),
            ("Open Notepad and type hello", "off", ["low"]),
            ("Save this file as a PDF", "high", ["low"]),
            ("Delete the files in the notes folder", "low", []),
            ("Turn the volume down", "high", ["low"]),
        ]:
            with self.subTest(goal):
                runner = de.DshTaskRunner(goal, on_update=lambda update: None)
                sent = []
                runner._request_wait = lambda method, params, limit: sent.append(params["value"])
                runner._set_reasoning(
                    "s", [{"id": "reasoning_effort", "currentValue": current, "options": offers}]
                )
                self.assertEqual(sent, wanted)

    def test_the_screen_rules_come_from_the_app_and_a_broken_app_costs_nothing(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        runtime = SimpleNamespace(app=str(folder / "DeepSeek Harness.exe"))
        self.assertEqual(de.screen_rules(runtime), "")
        (folder / "resources").mkdir()
        archive = folder / "resources" / "app.asar"
        archive.write_bytes(b"broken")
        self.assertEqual(de.screen_rules(runtime), "")
        entry = {"size": 5, "offset": "3"}
        for part in reversed(de._RULES_FILE):
            entry = {"files": {part: entry}}
        head = json.dumps(entry).encode()
        archive.write_bytes(
            struct.pack("<4I", 4, len(head) + 8, len(head) + 4, len(head)) + head + b"xxxRULES"
        )
        self.assertEqual(de.screen_rules(runtime), "RULES")
        brief = de.task_brief("Open Notepad", rules="RULES")
        self.assertIn("RULES", brief)
        self.assertLess(brief.index("RULES"), brief.index("Open Notepad"))

    def test_web_searches_are_one_request_unless_the_user_chose_another(self):
        self.assertEqual(de._sanitized_env()["DSH_WEB_SEARCH_PROVIDER"], "deepseek-search-api")
        with mock.patch.dict(os.environ, {"DSH_WEB_SEARCH_PROVIDER": "mine"}):
            self.assertEqual(de._sanitized_env()["DSH_WEB_SEARCH_PROVIDER"], "mine")

    def test_reasoning_effort_already_low_is_not_reset(self):
        script, set_calls = self._reasoning_script(current="low", offer_low=True)
        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        self.assertEqual(set_calls, [])

    def test_reasoning_effort_not_offered_is_not_set(self):
        script, set_calls = self._reasoning_script(current="medium", offer_low=False)
        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        self.assertEqual(set_calls, [])

    def test_reasoning_effort_rejection_does_not_break_the_task(self):
        script, set_calls = self._reasoning_script(current="medium", reject=True)
        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        self.assertEqual(len(set_calls), 1)

    def test_malformed_config_options_never_break_the_task(self):
        for config_options in (
            None,
            [],
            "garbage",
            [{"id": "reasoning_effort"}],
            [{"id": "reasoning_effort", "options": "not-a-list"}],
            [{"id": "reasoning_effort", "currentValue": "low", "options": [{"value": "low"}]}],
        ):
            with self.subTest(config_options=config_options):
                base = base_script(text="Done it.")

                def script(process, message, config_options=config_options):
                    method = message.get("method")
                    reply = {"jsonrpc": "2.0", "id": message.get("id")}
                    if method == "session/new":
                        process.push(
                            {
                                **reply,
                                "result": {
                                    "sessionId": "s",
                                    "configOptions": config_options,
                                },
                            }
                        )
                    elif method == "session/set_config_option":
                        process.push({**reply, "result": {}})
                    else:
                        base(process, message)

                runner, popen, updates, workspace = self._make(script)
                runner.start()
                runner.join(timeout=4.0)
                self.assertEqual(updates[-1].state, "done")

    def test_reasoning_effort_reapplied_after_signed_in_model_switch(self):
        base = base_script(text="Done it.")
        model = {"value": "[account, flash]", "name": "Flash"}
        groups = [
            {"group": "deepseek-official", "options": [{"value": "key"}]},
            {"group": "deepseek-account", "options": [model]},
        ]
        set_calls = []

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "session/new":
                options = [
                    {"id": "model", "options": groups},
                    {
                        "id": "reasoning_effort",
                        "currentValue": "medium",
                        "options": [{"value": "low"}, {"value": "medium"}],
                    },
                ]
                process.push({**reply, "result": {"sessionId": "s", "configOptions": options}})
            elif method == "session/set_config_option":
                set_calls.append(dict(message["params"]))
                if message["params"]["configId"] == "model":
                    options = [
                        {
                            "id": "reasoning_effort",
                            "currentValue": "medium",
                            "options": [{"value": "low"}, {"value": "medium"}],
                        }
                    ]
                    process.push({**reply, "result": {"configOptions": options}})
                else:
                    process.push({**reply, "result": {}})
            elif method == "session/prompt" and not any(
                c["configId"] == "model" for c in set_calls
            ):
                error = 'turn failed: no API key for provider route "deepseek-official"'
                process.push({**reply, "error": {"code": -32603, "message": error}})
            else:
                base(process, message)

        runner, popen, updates, workspace = self._make(script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        reasoning = [c for c in set_calls if c["configId"] == "reasoning_effort"]
        self.assertEqual(len(reasoning), 2)
        self.assertTrue(all(c["value"] == "low" for c in reasoning))

    def test_missing_stop_reason_is_partial(self):
        runner, popen, updates, workspace = self._make(
            base_script(text="Opened Notepad.", stop_reason=None)
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates))

    def test_cancel_or_refusal_stop_reason_is_honest_partial(self):
        for reason in ("cancelled", "refusal"):
            with self.subTest(reason=reason):
                updates_reset = []
                runner, popen, updates, workspace = self._make(
                    base_script(text="I did something.", stop_reason=reason),
                    on_session_reset=lambda: updates_reset.append(True),
                )
                runner.start()
                runner.join(timeout=4.0)
                self.assertEqual(updates[-1].state, "partial")
                self.assertFalse(any(u.state == "done" for u in updates))
                self.assertEqual(updates_reset, [True])

    def test_failure_timeout_and_eof_are_partial_and_kill_child(self):
        def error_script(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": 1, "message": "SECRET_RAW_ERROR"},
                    }
                )

        runner, popen, updates, workspace = self._make(error_script)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertNotIn("SECRET_RAW_ERROR", updates[-1].title)
        self.assertNotIn("SECRET_RAW_ERROR", updates[-1].detail)
        process = popen.processes[0]
        self.assertTrue(process.killed or process.terminated)

    def test_nonzero_exit_after_reply_is_partial(self):
        popen = FakePopen(base_script(), returncode=1)
        updates = []
        workspace = make_dir("passport-dsh-test-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
        runner = de.DshTaskRunner(
            "Open Notepad and type hello",
            runtime=FAKE_RUNTIME,
            workspace=workspace,
            on_update=updates.append,
            popen=popen,
            timeout=3.0,
            close_timeout=0.2,
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates))

        def silent_script(process, message):
            return None

        runner, popen, updates, workspace = self._make(silent_script, timeout=0.15)
        runner.start()
        runner.join(timeout=3.0)
        self.assertTrue(wait_state(updates, "partial", timeout=1.0))
        self.assertEqual(updates[-1].state, "partial")
        self.assertIn("long", updates[-1].title.lower())
        process = popen.processes[0]
        self.assertTrue(process.killed or process.terminated)

    def test_stop_blocked_permission_prompt_kills_process_tree_and_ignores_stale_approve(self):
        state = {"prompt_id": None, "permission_id": None}

        def script(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {}}
                )
            elif method == "session/new":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"sessionId": "sid-perm"},
                    }
                )
            elif method == "session/prompt":
                state["prompt_id"] = message["id"]
                state["permission_id"] = 9001
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": state["permission_id"],
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "sid-perm",
                            "toolCall": {"toolCallId": "call-1"},
                            "options": [
                                {
                                    "optionId": "allow-once",
                                    "name": "Allow once",
                                    "kind": "allow_once",
                                },
                                {
                                    "optionId": "reject-once",
                                    "name": "Reject",
                                    "kind": "reject_once",
                                },
                            ],
                        },
                    }
                )

        killed = []
        runner, popen, updates, workspace = self._make(script)
        runner._kill_tree = lambda process: (killed.append(process), process.kill())
        runner.start()
        self.assertTrue(
            wait_for(lambda: any(u.state == "confirm" for u in list(updates)))
        )
        confirms = [u for u in updates if u.state == "confirm"]
        self.assertEqual(len(confirms), 1)
        runner.stop()
        runner.join(timeout=2.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertEqual(killed, [popen.processes[0]])
        self.assertEqual([u.state for u in updates].count("stopped"), 1)
        runner.approve(True)
        self.assertEqual([u.state for u in updates].count("stopped"), 1)
        self.assertFalse(any(u.state == "done" for u in updates))

    def test_acp_permission_is_one_shot_and_never_selects_persistent_option(self):
        state = {"prompt_id": None, "permissions": 0, "responses": []}

        def script(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif method == "session/new":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"sessionId": "sid-one"},
                    }
                )
            elif method == "session/prompt":
                state["prompt_id"] = message["id"]
                state["permissions"] = 1
                for call, action, reason in (
                    ("c1", "Read the diagram tool's help", "The sandbox blocked it."),
                    ("c2", "List the folder", ""),
                ):
                    process.push(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sid-one",
                                "update": {
                                    "sessionUpdate": "tool_call",
                                    "toolCallId": call,
                                    "title": "pwsh",
                                    "rawInput": {
                                        "description": action,
                                        "justification": reason,
                                    },
                                },
                            },
                        }
                    )
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": 7101,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "sid-one",
                            "toolCall": {"toolCallId": "c1"},
                            "options": [
                                {
                                    "optionId": "allow-always",
                                    "name": "Always allow",
                                    "kind": "allow_always",
                                },
                                {
                                    "optionId": "allow-once",
                                    "name": "Allow once",
                                    "kind": "allow_once",
                                },
                            ],
                        },
                    }
                )
            elif "id" in message and "method" not in message:
                state["responses"].append(message)
                if len(state["responses"]) == 1:
                    process.push(
                        {
                            "jsonrpc": "2.0",
                            "id": 7102,
                            "method": "session/request_permission",
                            "params": {
                                "sessionId": "sid-one",
                                "toolCall": {
                                    "toolCallId": "c2",
                                    "rawInput": {"justification": "It needs the network."},
                                },
                                "options": [
                                    {
                                        "optionId": "allow-once",
                                        "name": "Allow once",
                                        "kind": "allow_once",
                                    },
                                    {
                                        "optionId": "allow-always",
                                        "name": "Always allow",
                                        "kind": "allow_always",
                                    },
                                ],
                            },
                        }
                    )
                else:
                    process.push(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sid-one",
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "Finished."},
                                },
                            },
                        }
                    )
                    process.push(
                        {
                            "jsonrpc": "2.0",
                            "id": state["prompt_id"],
                            "result": {"stopReason": "end_turn"},
                        }
                    )

        runner, popen, updates, workspace = self._make(script)
        runner.start()
        self.assertTrue(
            wait_for(lambda: any(u.state == "confirm" for u in list(updates)))
        )
        runner.approve(True)
        self.assertTrue(
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates)) >= 2)
        )
        runner.approve(True)
        runner.join(timeout=4.0)
        process = popen.processes[0]
        responses = [
            m for m in process.requests if "id" in m and "method" not in m
        ]
        permission_responses = [
            m for m in responses if isinstance(m.get("result"), dict)
            and "outcome" in m["result"]
        ]
        self.assertEqual(len(permission_responses), 2)
        cards = [u.detail.splitlines()[0] for u in updates if u.state == "confirm"]
        self.assertEqual(
            cards,
            [
                "Read the diagram tool's help. The sandbox blocked it.",
                "List the folder. It needs the network.",
            ],
        )
        for response in permission_responses:
            outcome = response["result"]["outcome"]
            self.assertEqual(outcome["outcome"], "selected")
            self.assertEqual(outcome["optionId"], "allow-once")
            self.assertNotEqual(outcome["optionId"], "allow-always")
        self.assertTrue(any(u.state == "done" for u in updates))

    def test_permission_with_only_persistent_option_is_denied(self):
        def script(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif method == "session/new":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"sessionId": "sid-only"},
                    }
                )
            elif method == "session/prompt":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": 7201,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "sid-only",
                            "toolCall": {"toolCallId": "c1"},
                            "options": [
                                {
                                    "optionId": "allow-always",
                                    "name": "Always allow",
                                    "kind": "allow_always",
                                }
                            ],
                        },
                    }
                )

        runner, popen, updates, workspace = self._make(script)
        runner.start()
        self.assertTrue(
            wait_for(lambda: any(u.state == "confirm" for u in list(updates)))
        )
        runner.approve(True)
        runner.join(timeout=4.0)
        process = popen.processes[0]
        permission = next(
            m for m in process.requests if m.get("id") == 7201 and "method" not in m
        )
        self.assertEqual(permission["result"]["outcome"], {"outcome": "cancelled"})
        self.assertEqual(updates[-1].state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates))

    def test_followup_resume_and_error_reset_session(self):
        reset = []
        resumed = []
        runner, popen, updates, workspace = self._make(
            base_script(),
            resume_session_id="sid-existing",
            on_session=lambda sid: resumed.append(sid),
            on_session_reset=lambda: reset.append(True),
        )
        runner.start()
        runner.join(timeout=4.0)
        process = popen.processes[0]
        methods = [m.get("method") for m in process.requests if "method" in m]
        self.assertIn("session/resume", methods)
        self.assertNotIn("session/new", methods)
        resume = next(
            m for m in process.requests if m.get("method") == "session/resume"
        )
        self.assertEqual(resume["params"]["sessionId"], "sid-existing")
        self.assertEqual(resumed, ["sid-existing"])
        self.assertEqual(reset, [])

        updates_reset = []

        def fail_script(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif method == "session/new":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"sessionId": "sid-fail"},
                    }
                )
            elif method == "session/prompt":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": 1, "message": "boom"},
                    }
                )

        runner, popen, updates, workspace = self._make(
            fail_script, on_session_reset=lambda: updates_reset.append(True)
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(updates_reset, [True])

    def test_an_unanswered_app_question_ends_the_task_before_the_harness_gives_up(self):
        prompted = threading.Event()

        def script(process, message):
            if message.get("method") == "initialize":
                process.push({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif message.get("method") == "session/new":
                process.push(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {"sessionId": "sid"}}
                )
            elif message.get("method") == "session/prompt":
                prompted.set()

        self.assertLess(de.APP_CONFIRM_TIMEOUT, 60.0)
        with mock.patch.object(de, "APP_CONFIRM_TIMEOUT", 0.2):
            runner, popen, updates, workspace = self._make(script, confirm_timeout=30.0)
            runner.start()
            self.assertTrue(prompted.wait(timeout=3.0))
            server = runner._elicitation
            self.assertIs(server._ask("Allow computer use to read Notepad?", []), False)
            server._on_denied()
            runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(updates[-1].detail, de.DSH_UNANSWERED_DETAIL)

    def test_elicitation_flows_through_existing_confirmation_and_denies_partial(self):
        state = {"prompt_id": None, "sid": None}
        prompted = threading.Event()

        def script(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif method == "session/new":
                state["sid"] = "sid-cua"
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"sessionId": "sid-cua"},
                    }
                )
            elif method == "session/prompt":
                state["prompt_id"] = message["id"]
                prompted.set()

        runner, popen, updates, workspace = self._make(script)
        runner.start()
        self.assertTrue(prompted.wait(timeout=3.0))
        server = runner._elicitation
        self.assertIsNotNone(server)
        body = json.dumps(
            {
                "message": "Allow computer use to read Notepad?",
                "requestedSchema": {
                    "type": "object",
                    "properties": {
                        "decision": {
                            "type": "string",
                            "enum": ["Allow for this session", "Always allow", "Deny"],
                        }
                    },
                },
            }
        ).encode("utf-8")
        result_holder = {}

        def post(decision_nonce=None):
            request = urllib.request.Request(
                server.url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    de.ELICITATION_NONCE_HEADER: decision_nonce or server.nonce,
                },
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                result_holder["result"] = json.loads(response.read().decode("utf-8"))

        thread = threading.Thread(target=post, daemon=True)
        thread.start()
        self.assertTrue(
            wait_for(lambda: any(u.state == "confirm" for u in list(updates)))
        )
        confirms = [u for u in updates if u.state == "confirm"]
        self.assertIn("Notepad", f"{confirms[-1].title}\n{confirms[-1].detail}")
        runner.approve(True)
        thread.join(timeout=3.0)
        self.assertEqual(
            result_holder["result"],
            {"action": "accept", "content": {"decision": "Always allow"}},
        )
        process = popen.processes[0]
        process.push(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sid-cua",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Opened Notepad."},
                    },
                },
            }
        )
        process.push(
            {
                "jsonrpc": "2.0",
                "id": state["prompt_id"],
                "result": {"stopReason": "end_turn"},
            }
        )
        runner.join(timeout=4.0)
        self.assertTrue(any(u.state == "done" for u in updates))

        # Second run: denial produces honest partial and kills the process.
        state2 = {"prompt_id": None}
        prompted2 = threading.Event()

        def script2(process, message):
            method = message.get("method")
            if method == "initialize":
                process.push({"jsonrpc": "2.0", "id": message["id"], "result": {}})
            elif method == "session/new":
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {"sessionId": "sid-cua2"},
                    }
                )
            elif method == "session/prompt":
                state2["prompt_id"] = message["id"]
                prompted2.set()

        runner2, popen2, updates2, workspace2 = self._make(script2)
        runner2.start()
        self.assertTrue(prompted2.wait(timeout=3.0))
        server2 = runner2._elicitation
        result_holder2 = {}

        def post2():
            request = urllib.request.Request(
                server2.url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    de.ELICITATION_NONCE_HEADER: server2.nonce,
                },
            )
            with urllib.request.urlopen(request, timeout=5.0) as response:
                result_holder2["result"] = json.loads(response.read().decode("utf-8"))

        thread2 = threading.Thread(target=post2, daemon=True)
        thread2.start()
        self.assertTrue(
            wait_for(lambda: any(u.state == "confirm" for u in list(updates2)))
        )
        runner2.approve(False)
        thread2.join(timeout=3.0)
        self.assertEqual(result_holder2["result"], {"action": "decline"})
        runner2.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates2))
        process2 = popen2.processes[0]
        self.assertTrue(process2.killed or process2.terminated)

    def _help_script(self, replies, sent):
        """Answer each prompt with the next reply and keep what was asked."""

        def script(process, message):
            if message.get("method") == "session/prompt":
                sent.append(message["params"]["prompt"][0]["text"])
            base_script(text=replies[min(len(sent), len(replies)) - 1])(process, message)

        return script

    BLOCKED = "NEED_USER: Chrome shows a company notice. Read it and choose in Chrome."

    def test_a_blocked_task_asks_for_help_and_carries_on_after_continue(self):
        sent = []
        runner, popen, updates, workspace = self._make(
            self._help_script([self.BLOCKED, "The price is $2."], sent), timeout=1.0
        )
        runner.start()
        self.assertTrue(wait_state(updates, "waiting"))
        self.assertEqual(
            updates[-1].title, "Chrome shows a company notice. Read it and choose in Chrome."
        )
        # The user may take longer than a turn is allowed to.
        time.sleep(1.2)
        self.assertEqual(updates[-1].state, "waiting")
        self.assertEqual(len(sent), 1)
        runner.resume()
        runner.join(timeout=4.0)
        self.assertEqual(sent[1], de.DSH_CONTINUE_TEXT)
        self.assertEqual((updates[-1].state, updates[-1].title), ("done", "The price is $2."))
        self.assertEqual(len(popen.processes), 1)

    def test_a_spoken_answer_also_clears_a_blocked_task(self):
        sent = []
        runner, popen, updates, workspace = self._make(
            self._help_script([self.BLOCKED, self.BLOCKED, "Used the other site."], sent)
        )
        runner.start()
        self.assertTrue(wait_state(updates, "waiting"))
        self.assertTrue(runner.add_note("Skip it and use the other site"))
        self.assertTrue(wait_for(lambda: len(sent) == 2))
        self.assertIn("Skip it and use the other site", sent[1])
        self.assertNotIn(de.DSH_CONTINUE_TEXT, sent[1])
        # Still blocked, so it asks again.
        self.assertTrue(
            wait_for(lambda: [u.state for u in list(updates)].count("waiting") == 2)
        )
        runner.resume()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].title, "Used the other site.")

    def test_stop_ends_a_task_that_waits_for_help(self):
        runner, popen, updates, workspace = self._make(self._help_script([self.BLOCKED], []))
        runner.start()
        self.assertTrue(wait_state(updates, "waiting"))
        runner.stop()
        runner.join(timeout=2.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertEqual(updates[-1].state, "stopped")
        self.assertTrue(popen.processes[0].killed)

    def test_help_that_never_comes_ends_the_task_as_not_finished(self):
        resets = []
        runner, popen, updates, workspace = self._make(
            self._help_script([self.BLOCKED], []),
            help_timeout=0.1,
            on_session_reset=lambda: resets.append(True),
        )
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertIn("company notice", updates[-1].title)
        self.assertEqual(updates[-1].detail, de.DSH_NO_HELP_DETAIL)
        self.assertEqual(resets, [])

    def test_the_app_question_is_short_and_says_that_it_is_remembered(self):
        runner, popen, updates, workspace = self._make(base_script())
        asking = threading.Thread(
            target=runner._elicitation_question,
            args=(
                "Allow computer use to launch if needed, read, capture, and control Google "
                "Chrome?\n\nOnce allowed, the agent can view and operate this app. You can "
                "manage app permissions anytime in plugin settings.",
                ["Allow for this session", "Deny", "Always allow", "Always deny"],
            ),
        )
        asking.start()
        self.assertTrue(wait_state(updates, "confirm"))
        self.assertEqual(updates[-1].title, "Let Passport use Google Chrome?")
        self.assertEqual(
            updates[-1].detail,
            "Once allowed, the agent can view and operate this app.\n\n" + de.APP_REMEMBERED_NOTE,
        )
        runner.approve(True)
        asking.join(timeout=3.0)

    def test_the_passport_app_question_is_never_offered(self):
        self.addCleanup(forget_permissions)
        for name in ("Passport", "Passport.exe", "passport"):
            runner, popen, updates, workspace = self._make(base_script())
            question = (
                f"Allow computer use to launch if needed, read, capture, and control "
                f"{name}?\n\nOnce allowed, the agent can view and operate this app."
            )
            de.remember_allowed(question)
            self.assertTrue(is_allowed(question))
            self.assertIs(
                runner._elicitation_question(
                    question,
                    ["Allow for this session", "Deny", "Always allow", "Always deny"],
                ),
                False,
            )
            self.assertEqual([u.state for u in updates].count("confirm"), 0)
            forget_permissions()

    def test_another_app_question_still_asks(self):
        runner, popen, updates, workspace = self._make(base_script())
        answers = []
        asking = threading.Thread(
            target=lambda: answers.append(
                runner._elicitation_question(
                    "Allow computer use to launch if needed, read, capture, and control "
                    "Notepad?\n\nOnce allowed, the agent can view and operate this app.",
                    ["Allow for this session", "Deny", "Always allow", "Always deny"],
                )
            )
        )
        asking.start()
        self.assertTrue(wait_state(updates, "confirm"))
        self.assertEqual(updates[-1].title, "Let Passport use Notepad?")
        runner.approve(True)
        asking.join(timeout=3.0)
        self.assertEqual(answers, [True])

    def test_the_prompt_warns_about_input_that_does_not_arrive(self):
        self.assertIn("read the field back", de.DSH_PROMPT_PREFIX)
        self.assertIn("Never look at or control Passport's own windows", de.DSH_PROMPT_PREFIX)

    def test_an_answer_the_harness_forgets_is_remembered_by_passport(self):
        question = (
            "Allow the agent to directly control your keyboard and mouse?\n\n"
            "It may interrupt what you are doing. This permission applies only to this session."
        )
        labels = ["Allow for this session", "Deny"]
        self.addCleanup(forget_permissions)
        for expected in (1, 0):
            runner, popen, updates, workspace = self._make(base_script())
            answers = []
            asking = threading.Thread(
                target=lambda: answers.append(runner._elicitation_question(question, labels))
            )
            asking.start()
            if expected:
                self.assertTrue(wait_state(updates, "confirm"))
                self.assertIn("may interrupt", updates[-1].detail)
                self.assertNotIn("only to this session", updates[-1].detail)
                runner.approve(True)
            asking.join(timeout=3.0)
            self.assertEqual(answers, [True])
            self.assertEqual([u.state for u in updates].count("confirm"), expected)
        forget_permissions()
        self.assertFalse(is_allowed(question))

    def test_no_consent_files_written(self):
        runner, popen, updates, workspace = self._make(base_script())
        runner.start()
        runner.join(timeout=4.0)
        self.assertTrue(any(u.state == "done" for u in updates))
        for root in (workspace, os.getcwd()):
            names = []
            try:
                names = os.listdir(root)
            except OSError:
                pass
            self.assertNotIn("consent.json", names)


class DshWarmHostTests(unittest.TestCase):
    def _warm_script(self, state):
        base = base_script(text="Done it.")

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "initialize":
                state["initialized"] += 1
                process.push({**reply, "result": {"protocolVersion": 1}})
            elif method == "session/new":
                state["sessions"] += 1
                process.push({**reply, "result": {"sessionId": "sid-%d" % state["sessions"]}})
            elif method == "session/resume":
                process.push({**reply, "result": {"sessionId": message["params"]["sessionId"]}})
            elif method == "session/set_config_option":
                state["configs"].append(dict(message["params"]))
                process.push({**reply, "result": {}})
            elif method == "session/prompt":
                if state.get("fail_prompt"):
                    process.push({**reply, "error": {"code": 1, "message": "boom"}})
                else:
                    base(process, message)
            else:
                base(process, message)

        return script

    def _make_runner(self, host, workspace, **kwargs):
        updates = []
        runner = de.DshTaskRunner(
            kwargs.pop("goal", "Open Notepad and type hello"),
            runtime=FAKE_RUNTIME,
            workspace=workspace,
            on_update=updates.append,
            host=host,
            timeout=kwargs.pop("timeout", 3.0),
            request_timeout=kwargs.pop("request_timeout", 2.0),
            confirm_timeout=kwargs.pop("confirm_timeout", 3.0),
            close_timeout=kwargs.pop("close_timeout", 0.2),
            **kwargs,
        )
        return runner, updates

    def test_two_runs_spawn_and_initialize_once_and_reuse(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")

        second, updates2 = self._make_runner(host, workspace)
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")

        self.assertEqual(len(popen.processes), 1)
        self.assertEqual(state["initialized"], 1)
        self.assertEqual(state["sessions"], 2)
        self.assertFalse(popen.processes[0].stdin.closed)

    def test_second_run_skips_failed_signed_in_prompt(self):
        state = {"initialized": 0, "sessions": 0, "configs": [], "fail_prompt": True}
        model = {"value": "[account, flash]", "name": "Flash"}
        groups = [
            {"group": "deepseek-official", "options": [{"value": "key"}]},
            {"group": "deepseek-account", "options": [model]},
        ]
        base = base_script(text="Done it.")
        prompt_calls = {"n": 0}

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "initialize":
                state["initialized"] += 1
                process.push({**reply, "result": {"protocolVersion": 1}})
            elif method == "session/new":
                state["sessions"] += 1
                options = [{"id": "model", "options": groups}]
                process.push(
                    {**reply, "result": {"sessionId": "sid-%d" % state["sessions"], "configOptions": options}}
                )
            elif method == "session/set_config_option":
                state["configs"].append(dict(message["params"]))
                process.push({**reply, "result": {}})
            elif method == "session/prompt":
                prompt_calls["n"] += 1
                if prompt_calls["n"] == 1:
                    error = 'turn failed: no API key for provider route "deepseek-official"'
                    process.push({**reply, "error": {"code": -32603, "message": error}})
                else:
                    base(process, message)
            else:
                base(process, message)

        popen = FakePopen(script)
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")
        self.assertTrue(host.use_account_model)

        prompts_before = prompt_calls["n"]
        second, updates2 = self._make_runner(host, workspace)
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")
        # The second run switches the model before its first prompt, so no failing round-trip.
        self.assertEqual(prompt_calls["n"], prompts_before + 1)
        model_sets = [c for c in state["configs"] if c["configId"] == "model"]
        self.assertEqual(len(model_sets), 2)
        self.assertEqual(len(popen.processes), 1)

    def test_stop_kills_and_resets_the_warm_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "initialize":
                state["initialized"] += 1
                process.push({**reply, "result": {"protocolVersion": 1}})
            elif method == "session/new":
                state["sessions"] += 1
                process.push({**reply, "result": {"sessionId": "sid-%d" % state["sessions"]}})
            elif method == "session/prompt":
                pass
            else:
                base_script()(process, message)

        popen = FakePopen(script)
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        runner, updates = self._make_runner(host, workspace, timeout=0.3)
        runner.start()
        self.assertTrue(wait_for(lambda: state["sessions"] == 1, timeout=2.0))
        runner.stop()
        runner.join(timeout=2.0)
        self.assertFalse(host.running)
        self.assertTrue(popen.processes[0].killed or popen.processes[0].terminated)

    def test_failure_kills_and_resets_the_warm_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": [], "fail_prompt": True}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        runner, updates = self._make_runner(host, workspace)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertFalse(host.running)
        self.assertTrue(popen.processes[0].killed or popen.processes[0].terminated)

    def test_denial_kills_and_resets_the_warm_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        permission = {"id": None}

        def script(process, message):
            method = message.get("method")
            reply = {"jsonrpc": "2.0", "id": message.get("id")}
            if method == "initialize":
                state["initialized"] += 1
                process.push({**reply, "result": {"protocolVersion": 1}})
            elif method == "session/new":
                state["sessions"] += 1
                process.push({**reply, "result": {"sessionId": "sid-%d" % state["sessions"]}})
            elif method == "session/prompt":
                permission["id"] = 7001
                process.push(
                    {
                        "jsonrpc": "2.0",
                        "id": 7001,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "sid-1",
                            "options": [
                                {"optionId": "allow-once", "kind": "allow_once"},
                                {"optionId": "reject", "kind": "reject_once"},
                            ],
                        },
                    }
                )
            else:
                base_script()(process, message)

        popen = FakePopen(script)
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        runner, updates = self._make_runner(host, workspace, confirm_timeout=0.2)
        runner.start()
        self.assertTrue(wait_state(updates, "confirm", timeout=2.0))
        runner.approve(False)
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertFalse(host.running)

    def test_idle_timer_closes_the_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0.2, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        runner, updates = self._make_runner(host, workspace)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        self.assertTrue(host.running)
        self.assertTrue(wait_for(lambda: not host.running, timeout=2.0))

    def test_runtime_change_respawns_the_warm_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")

        other = de.DshRuntime(node=r"C:\other\node.exe", bin_path=r"C:\other\bin.js")
        second, updates2 = self._make_runner(host, workspace)
        second._runtime = other
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")
        self.assertEqual(len(popen.processes), 2)

    def test_no_runtime_is_partial_and_leaves_no_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        runner, updates = self._make_runner(host, workspace)
        runner._runtime = None
        with mock.patch.object(de, "find_dsh_runtime", return_value=None):
            runner.start()
            runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(popen.processes, [])
        self.assertFalse(host.running)

    def test_late_discard_from_stopped_runner_does_not_kill_next_process(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")

        second, updates2 = self._make_runner(host, workspace)
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")
        self.assertEqual(len(popen.processes), 1)

        # The first runner is long finished; its late discard must not touch the live process.
        host.discard(first)
        self.assertTrue(host.running)
        self.assertFalse(popen.processes[0].killed)

    def test_crashed_idle_process_is_respawned_not_reused(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")
        self.assertTrue(host.running)

        # The warm process dies while idle.
        popen.processes[0].mark_exited(returncode=1)

        second, updates2 = self._make_runner(host, workspace)
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")
        self.assertEqual(len(popen.processes), 2)

    def test_stale_session_updates_do_not_seed_the_next_task(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")

        # A stale update from the previous session is left in the shared queue.
        popen.processes[0].push(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sid-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "STALE_TEXT"},
                    },
                },
            }
        )

        second, updates2 = self._make_runner(host, workspace)
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")
        self.assertEqual(updates2[-1].title, "Done it.")
        self.assertNotIn("STALE_TEXT", repr(updates2))

    def test_close_uses_graceful_stdin_close_not_kill(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}
        popen = FakePopen(self._warm_script(state))
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        runner, updates = self._make_runner(host, workspace)
        runner.start()
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "done")
        process = popen.processes[0]
        host.close()
        self.assertTrue(process.stdin.closed)
        self.assertFalse(process.killed)
        self.assertFalse(host.running)

    def test_followup_reuses_active_warm_session_without_calling_session_resume(self):
        state = {"initialized": 0, "sessions": 0, "configs": []}

        def strict_script(process, message):
            if message.get("method") == "session/resume":
                sid = message.get("params", {}).get("sessionId")
                if state["sessions"] >= 1 and sid == "sid-1" and len(popen.processes) == 1:
                    process.push(
                        {
                            "jsonrpc": "2.0",
                            "id": message["id"],
                            "error": {"code": -32602, "message": f"session is already active: {sid}"},
                        }
                    )
                    return
            self._warm_script(state)(process, message)

        popen = FakePopen(strict_script)
        host = de.DshWarmHost(idle_timeout=0, popen=popen)
        self.addCleanup(host.close)
        workspace = make_dir("passport-warm-")
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)

        first, updates1 = self._make_runner(host, workspace)
        first.start()
        first.join(timeout=4.0)
        self.assertEqual(updates1[-1].state, "done")
        self.assertEqual(first.session_id, "sid-1")

        second, updates2 = self._make_runner(host, workspace, resume_session_id="sid-1")
        second.start()
        second.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "done")
        self.assertEqual(len(popen.processes), 1)
        methods = [m.get("method") for m in popen.processes[0].requests if "method" in m]
        self.assertNotIn("session/resume", methods)
        self.assertEqual(methods.count("session/prompt"), 2)
        ids = [m["id"] for m in popen.processes[0].requests if "id" in m]
        self.assertEqual(ids, sorted(set(ids)))

        # After closing the warm process, a fresh spawn must call session/resume again.
        host.close()
        third, updates3 = self._make_runner(host, workspace, resume_session_id="sid-1")
        third.start()
        third.join(timeout=4.0)
        self.assertEqual(updates3[-1].state, "done")
        self.assertEqual(len(popen.processes), 2)
        methods2 = [m.get("method") for m in popen.processes[1].requests if "method" in m]
        self.assertIn("session/resume", methods2)


class TaskBriefTests(unittest.TestCase):
    def _workbench(self, **kwargs):
        root = Path(make_dir("passport-brief-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        skill = root / "skills" / "my-deck"
        skill.mkdir(parents=True)
        return TaskWorkbench(
            work_dir=root / "work", skills_dir=root / "skills", output_dir=root / "out", **kwargs
        )

    def test_brief_carries_the_document_backup_skills_and_request(self):
        doc = SimpleNamespace(app="excel", path=r"C:\Files\sales.xlsx", name="sales.xlsx")
        workbench = self._workbench(
            active_doc=doc,
            excel_backup=SimpleNamespace(backup_path=r"C:\Files\backup.xlsx"),
            selected_skills=SimpleNamespace(
                primary=SimpleNamespace(name="my-deck"), available=None
            ),
        )
        brief = de.task_brief("Clean this up, but don't save it", workbench)
        for text in (
            doc.path, r"C:\Files\backup.xlsx", "my-deck", str(workbench.work_dir),
            "Keep original sheets unchanged",
        ):
            self.assertIn(text, brief)
        self.assertTrue(brief.endswith("Clean this up, but don't save it"))
        self.assertNotIn("read_skill", brief)
        self.assertNotIn("run_script", brief)

    def test_a_workbook_without_a_backup_does_not_send_the_agent_looking_for_one(self):
        doc = SimpleNamespace(app="excel", path=r"C:\Files\sales.xlsx", name="sales.xlsx")
        brief = de.task_brief("Add a total", self._workbench(active_doc=doc))
        self.assertIn(doc.path, brief)
        self.assertNotIn("Excel backup", brief)
        self.assertIn("Start from a copy of the active document", brief)

    def test_only_a_background_task_is_told_to_leave_the_focus_alone(self):
        self.assertIn(de.DSH_BACKGROUND_TEXT, de.task_brief("x", background=True))
        self.assertNotIn(de.DSH_BACKGROUND_TEXT, de.task_brief("x"))


class FakeDshRunner:
    instances = []
    auto_session = None
    finish_on_start = None
    fail_on_start = False
    reset_on_error = False

    def __init__(self, goal, **kwargs):
        self.goal = goal
        self.kwargs = kwargs
        self.started = 0
        self.stop_calls = 0
        self.approvals = []
        self._thread = None
        self._alive = False
        FakeDshRunner.instances.append(self)

    def start(self):
        self.started += 1
        if self.fail_on_start:
            raise RuntimeError("start failed")
        on_session = self.kwargs.get("on_session")
        if callable(on_session):
            on_session(self.auto_session or "sid-1")
        if self.finish_on_start is not None:
            self._alive = True
            state = self.finish_on_start
            if state != "done" and self.reset_on_error:
                reset = self.kwargs.get("on_session_reset")
                if callable(reset):
                    reset()
            self.kwargs["on_update"](TaskUpdate(state, "Fake final", ()))
            self._alive = False

    def stop(self):
        self.stop_calls += 1

    def approve(self, allowed):
        self.approvals.append(allowed)

    def add_note(self, text):
        return False

    def resume(self):
        pass

    def join(self, timeout=None):
        pass


class ControllerSessionTests(unittest.TestCase):
    def setUp(self):
        FakeDshRunner.instances = []
        FakeDshRunner.auto_session = None
        FakeDshRunner.finish_on_start = None
        FakeDshRunner.fail_on_start = False
        FakeDshRunner.reset_on_error = False

    def _build(self, runtime=FAKE_RUNTIME, workbench_factory=None, consent=True):
        return tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=lambda: consent,
            save_consent=lambda value: None,
            panel_factory=lambda root, scale: None,
            runner_factory=FakeDshRunner,
            find_runtime=lambda: runtime,
            workbench_factory=workbench_factory,
        )

    def test_every_kind_of_task_takes_the_same_route(self):
        class Workbench:
            active_doc = {"app": "excel"}

        workbench = Workbench()
        for goal, background in (
            ("Open Notepad and type hello", False),
            ("Open Notepad", True),
            ("Clean up this Excel workbook", False),
            ("Open Notepad without saving anything", False),
            ("Read only check the screen, do not change anything", False),
        ):
            with self.subTest(goal=goal, background=background):
                FakeDshRunner.instances = []
                controller = self._build(workbench_factory=lambda goal: workbench)
                controller.start(goal, background)
                self.assertEqual(len(FakeDshRunner.instances), 1)
                runner = FakeDshRunner.instances[0]
                self.assertEqual(runner.started, 1)
                self.assertEqual(runner.goal, goal)
                self.assertEqual(runner.kwargs["background"], background)
                self.assertIs(runner.kwargs["workbench"], workbench)
                self.assertIs(runner.kwargs["runtime"], FAKE_RUNTIME)

    def test_resume_not_blocked_by_negative_text_in_prior_result(self):
        controller = self._build()
        controller.start("Open Notepad", False)
        first = FakeDshRunner.instances[0]
        first.kwargs["on_update"](
            TaskUpdate("done", "Do not save anything; opened Notepad.", ())
        )
        controller.add_note("Type hello")
        self.assertEqual(len(FakeDshRunner.instances), 2)
        self.assertEqual(FakeDshRunner.instances[1].kwargs.get("resume_session_id"), "sid-1")

    def test_followup_without_a_session_still_knows_the_earlier_request(self):
        controller = self._build()
        controller.start("Find two used rackets", False)
        first = FakeDshRunner.instances[0]
        first.kwargs["on_session_reset"]()
        first.kwargs["on_update"](TaskUpdate("partial", "It stopped early", ()))
        controller.add_note("Keep going")
        second = FakeDshRunner.instances[1]
        self.assertIsNone(second.kwargs.get("resume_session_id"))
        self.assertIn("Find two used rackets", second.goal)

    def test_partial_result_keeps_the_session_unless_the_runner_drops_it(self):
        controller = self._build()
        controller.start("Find two used rackets", False)
        FakeDshRunner.instances[0].kwargs["on_update"](
            TaskUpdate("partial", "Found one so far", ())
        )
        controller.add_note("Keep going")
        self.assertEqual(FakeDshRunner.instances[1].kwargs.get("resume_session_id"), "sid-1")

    def test_note_while_a_finished_run_closes_resumes_its_session(self):
        controller = self._build()
        controller.start("Find two used rackets", False)
        first = FakeDshRunner.instances[0]
        with mock.patch.object(first, "stop", side_effect=first.kwargs["on_session_reset"]):
            controller.add_note("Cheaper ones")
        self.assertEqual(FakeDshRunner.instances[1].kwargs.get("resume_session_id"), "sid-1")

    def test_without_the_runtime_no_task_starts(self):
        controller = self._build(runtime=None)
        self.assertFalse(controller.available())
        self.assertFalse(controller.enabled())
        controller.start("Open Notepad", False)
        self.assertEqual(FakeDshRunner.instances, [])

    def test_a_failed_task_is_not_replayed(self):
        for setting in ({"finish_on_start": "partial"}, {"fail_on_start": True}):
            with self.subTest(setting=setting):
                FakeDshRunner.instances = []
                with mock.patch.multiple(FakeDshRunner, **setting):
                    self._build().start("Open Notepad", False)
                self.assertEqual(len(FakeDshRunner.instances), 1)

    def test_consent_still_required_before_a_task(self):
        controller = self._build(consent=None)
        controller.start("Open Notepad", False)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(controller._panel_state, "consent")

    def test_followup_resumes_then_stop_new_task_error_and_expiry_reset(self):
        controller = self._build()
        controller.start("Open Notepad", False)
        first = FakeDshRunner.instances[0]
        self.assertIsNone(first.kwargs.get("resume_session_id"))
        first.kwargs["on_update"](TaskUpdate("done", "Opened Notepad.", ()))
        controller.add_note("Now type a list")
        self.assertEqual(len(FakeDshRunner.instances), 2)
        second = FakeDshRunner.instances[1]
        self.assertEqual(second.kwargs.get("resume_session_id"), "sid-1")
        second.kwargs["on_update"](TaskUpdate("done", "Typed the list.", ()))

        controller.stop()
        controller.start("Open Calculator", False)
        third = FakeDshRunner.instances[2]
        self.assertIsNone(third.kwargs.get("resume_session_id"))
        third.kwargs["on_session_reset"]()
        third.kwargs["on_update"](
            TaskUpdate("partial", "DeepSeek Harness stopped before finishing", ())
        )
        controller.add_note("Now type 2+2")
        fourth = FakeDshRunner.instances[3]
        self.assertIsNone(fourth.kwargs.get("resume_session_id"))
        fourth.kwargs["on_update"](TaskUpdate("done", "Typed 2+2.", ()))

        # Expiry of the follow-up window starts a new session.
        with mock.patch.object(
            tc.time, "monotonic", return_value=time.monotonic() + tc.CONTEXT_SECONDS + 10
        ):
            controller.add_note("Now open Paint")
        fifth = FakeDshRunner.instances[4]
        self.assertIsNone(fifth.kwargs.get("resume_session_id"))

    def test_a_new_request_starts_a_new_session(self):
        controller = self._build()
        controller.start("Open Notepad", False)
        FakeDshRunner.instances[0].kwargs["on_update"](
            TaskUpdate("done", "Opened Notepad.", ())
        )
        controller.start("Open Calculator", False)
        self.assertIsNone(FakeDshRunner.instances[1].kwargs.get("resume_session_id"))

    def test_stale_runner_callback_after_terminal_is_ignored(self):
        controller = self._build()
        controller._panel_factory = lambda root, scale: None
        controller.start("Open Notepad", False)
        runner = FakeDshRunner.instances[0]
        runner.kwargs["on_update"](TaskUpdate("done", "Opened Notepad.", ()))
        self.assertFalse(controller.active)
        runner.kwargs["on_update"](TaskUpdate("working", "Late stale step", ()))
        self.assertFalse(controller.active)
        self.assertEqual(controller._last_state, "done")


if __name__ == "__main__":
    unittest.main()
