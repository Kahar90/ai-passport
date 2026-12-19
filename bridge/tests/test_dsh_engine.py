import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import dsh_engine as de
from bridge import task_controller as tc
from bridge.task_session import TaskUpdate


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

    def test_safety_constraints_detected(self):
        self.assertTrue(de.has_safety_constraints("Open Notepad without saving"))
        self.assertTrue(de.has_safety_constraints("Read only, do not change anything"))
        self.assertTrue(de.has_safety_constraints("Never open anything"))
        self.assertFalse(de.has_safety_constraints("Open Notepad and type hello"))
        self.assertFalse(
            de.has_safety_constraints(
                "Find two used rackets. Use one working browser tab. "
                "Open actual listings and put links in a new Notepad tab."
            )
        )


class RelayAndElicitationTests(unittest.TestCase):
    def test_relay_js_is_compact_stdio_relay_for_cua_mcp(self):
        js = de.build_relay_js(43210, "nonce-value")
        self.assertIn("--profile", js)
        self.assertIn("cua-mcp", js)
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
                [node, "-e", relay_js, child],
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
        self.assertIn("Allow for this session", js)
        self.assertIn("decline", js)
        self.assertNotIn("DSH_CUA_CONSENT", js)
        self.assertNotIn("Always allow", js)

    def test_elicitation_server_authenticates_and_accepts_only_session_allow(self):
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
                {"action": "accept", "content": {"decision": "Allow for this session"}},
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
                                "enum": ["Allow once", "Always allow", "Deny"],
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

    def test_requires_existing_confirmation_with_full_disclosure_before_spawn(self):
        runner, popen, updates, workspace = self._make(base_script())
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        confirm = next(u for u in updates if u.state == "confirm")
        disclosure = f"{confirm.title}\n{confirm.detail}".lower()
        self.assertIn("file", disclosure)
        self.assertIn("shell", disclosure)
        self.assertIn("built-in", disclosure)
        self.assertIn("restriction", disclosure)
        self.assertEqual(popen.calls, [])
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertEqual(len(popen.calls), 1)
        self.assertTrue(any(u.state == "done" for u in updates))

    def test_denial_before_spawn_emits_honest_partial_and_no_process(self):
        runner, popen, updates, workspace = self._make(base_script())
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(False)
        runner.join(timeout=4.0)
        self.assertEqual(popen.calls, [])
        final = updates[-1]
        self.assertEqual(final.state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates))

    def test_stop_while_blocked_at_initial_confirm_is_bounded_and_stale_safe(self):
        runner, popen, updates, workspace = self._make(base_script())
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        runner.stop()
        runner.join(timeout=2.0)
        self.assertFalse(runner._thread.is_alive())
        self.assertEqual([u.state for u in updates].count("stopped"), 1)
        self.assertEqual(popen.calls, [])
        runner.approve(True)
        self.assertEqual(popen.calls, [])
        self.assertEqual([u.state for u in updates].count("stopped"), 1)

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
            self.assertTrue(wait_state(updates, "confirm"))
            runner.approve(True)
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
            [FAKE_RUNTIME.node, FAKE_RUNTIME.bin_path, "--profile", "acp"],
        )
        if os.name == "nt":
            self.assertTrue(kwargs.get("creationflags", 0) & 0x08000000)
        self.assertIsNone(kwargs.get("startupinfo") or None)
        env = kwargs["env"]
        self.assertNotEqual(env.get("DSH_CUA_CONSENT"), "allow")
        self.assertNotIn("DSH_CUA_CONSENT", env)
        self.assertNotIn("DSH_CUA_WORKSPACE", env)
        self.assertNotIn("DSH_PERMISSION_MODE", env)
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
        servers = params["mcpServers"]
        self.assertEqual(len(servers), 1)
        desktop = servers[0]
        self.assertEqual(desktop["name"], "desktop")
        self.assertEqual(desktop["command"], os.path.abspath(FAKE_RUNTIME.node))
        self.assertEqual(desktop["env"], [])
        self.assertEqual(len(desktop["args"]), 3)
        self.assertEqual(desktop["args"][0], "-e")
        self.assertEqual(desktop["args"][2], os.path.abspath(FAKE_RUNTIME.bin_path))
        self.assertIn("cua-mcp", desktop["args"][1])
        self.assertIn("elicitation", desktop["args"][1])
        prompt = next(m for m in process.requests if m.get("method") == "session/prompt")
        prompt_text = prompt["params"]["prompt"][0]["text"]
        self.assertTrue(prompt_text.startswith(de.DSH_PROMPT_PREFIX))
        self.assertTrue(prompt_text.endswith("Open Notepad and type hello"))
        self.assertIn("native computer-use", prompt_text)
        self.assertIn("one dedicated working browser tab", prompt_text)
        self.assertIn("preexisting tabs", prompt_text)
        self.assertIn("do not switch to alternate tools", prompt_text.lower())
        self.assertIn("setValue", prompt_text)
        self.assertEqual(
            prompt["params"]["prompt"],
            [
                {
                    "type": "text",
                    "text": f"{de.DSH_PROMPT_PREFIX}\n\nOpen Notepad and type hello",
                }
            ],
        )
        self.assertTrue(process.stdin.closed)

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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
                self.assertTrue(wait_state(updates, "confirm"))
                runner.approve(True)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertEqual(taken, [False])

    def test_note_before_the_first_prompt_joins_the_goal(self):
        sent = []
        inner = base_script(text="Typed it.")

        def script(process, message):
            if message.get("method") == "session/prompt":
                sent.append(message["params"]["prompt"][0]["text"])
            inner(process, message)

        runner, popen, updates, workspace = self._make(script)
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        self.assertTrue(runner.add_note("Use a new tab"))
        self.assertEqual(updates[-1].state, "confirm")
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertEqual(len(sent), 1)
        self.assertIn("Open Notepad and type hello", sent[0])
        self.assertIn("Use a new tab", sent[0])
        self.assertEqual(updates[-1].state, "done")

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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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

    def test_out_of_time_reports_what_was_found_and_keeps_the_session(self):
        seen = {}
        resets = []
        runner, popen, updates, workspace = self._make(
            self._note_script(seen), timeout=0.3, on_session_reset=lambda: resets.append(True)
        )
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertTrue(seen["state"]["cancelled"])
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(updates[-1].title, "Bandung 2.5M, Surabaya 3.0M.")
        self.assertEqual(resets, [])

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

    def test_missing_stop_reason_is_partial(self):
        runner, popen, updates, workspace = self._make(
            base_script(text="Opened Notepad.", stop_reason=None)
        )
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
                self.assertTrue(wait_state(updates, "confirm"))
                runner.approve(True)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates))

        def silent_script(process, message):
            return None

        runner, popen, updates, workspace = self._make(silent_script, timeout=0.15)
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        self.assertTrue(
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates)) >= 2)
        )
        confirms = [u for u in updates if u.state == "confirm"]
        self.assertEqual(len(confirms), 2)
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
                                "toolCall": {"toolCallId": "c2"},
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        self.assertTrue(
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates)) >= 2)
        )
        runner.approve(True)
        self.assertTrue(
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates)) >= 3)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        self.assertTrue(
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates)) >= 2)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertEqual(updates[-1].state, "partial")
        self.assertEqual(updates_reset, [True])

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
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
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
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates)) >= 2)
        )
        confirms = [u for u in updates if u.state == "confirm"]
        self.assertIn("Notepad", f"{confirms[-1].title}\n{confirms[-1].detail}")
        runner.approve(True)
        thread.join(timeout=3.0)
        self.assertEqual(
            result_holder["result"],
            {"action": "accept", "content": {"decision": "Allow for this session"}},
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
        self.assertTrue(wait_state(updates2, "confirm"))
        runner2.approve(True)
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
            wait_for(lambda: sum(u.state == "confirm" for u in list(updates2)) >= 2)
        )
        runner2.approve(False)
        thread2.join(timeout=3.0)
        self.assertEqual(result_holder2["result"], {"action": "decline"})
        runner2.join(timeout=4.0)
        self.assertEqual(updates2[-1].state, "partial")
        self.assertFalse(any(u.state == "done" for u in updates2))
        process2 = popen2.processes[0]
        self.assertTrue(process2.killed or process2.terminated)

    def test_no_consent_files_written(self):
        runner, popen, updates, workspace = self._make(base_script())
        runner.start()
        self.assertTrue(wait_state(updates, "confirm"))
        runner.approve(True)
        runner.join(timeout=4.0)
        self.assertTrue(any(u.state == "done" for u in updates))
        for root in (workspace, os.getcwd()):
            names = []
            try:
                names = os.listdir(root)
            except OSError:
                pass
            self.assertNotIn("consent.json", names)


class FakeBuiltinRunner:
    instances = []

    def __init__(self, goal, **kwargs):
        self.goal = goal
        self.kwargs = kwargs
        self.started = 0
        self.stop_calls = 0
        self.approvals = []
        self.started_at = None
        FakeBuiltinRunner.instances.append(self)

    def start(self):
        self.started += 1

    def stop(self):
        self.stop_calls += 1

    def approve(self, allowed):
        self.approvals.append(allowed)

    def add_note(self, text):
        return True

    def resume(self):
        pass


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


class ControllerDshRoutingTests(unittest.TestCase):
    def setUp(self):
        FakeBuiltinRunner.instances = []
        FakeDshRunner.instances = []
        FakeDshRunner.auto_session = None
        FakeDshRunner.finish_on_start = None
        FakeDshRunner.fail_on_start = False
        FakeDshRunner.reset_on_error = False

    def _build(
        self,
        engine=None,
        runtime=FAKE_RUNTIME,
        runner_factory=None,
        workbench_factory=None,
        claude_runner_factory=None,
        doc_engine=None,
        claude_exe=None,
        consent=True,
        exe="minutes.exe",
        cua="cua-driver.exe",
    ):
        patches = [
            mock.patch.object(tc, "TaskRunner", FakeBuiltinRunner),
            mock.patch.object(tc, "DshTaskRunner", FakeDshRunner),
            mock.patch.object(tc, "find_dsh_runtime", lambda: runtime),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        controller = tc.TaskController(
            None,
            1.0,
            exe=exe,
            post=lambda work: work(),
            load_consent=lambda: consent,
            save_consent=lambda value: None,
            on_event=lambda name, number: None,
            panel_factory=lambda root, scale: None,
            runner_factory=runner_factory,
            cua_path=cua,
            workbench_factory=workbench_factory,
            doc_engine=doc_engine,
            task_engine=(lambda: engine) if engine is not None else None,
            claude_runner_factory=claude_runner_factory,
            claude_exe=claude_exe,
        )
        return controller

    def test_default_engine_keeps_builtin_runner(self):
        controller = self._build()
        controller.start("Open Notepad", False)
        self.assertEqual(len(FakeDshRunner.instances), 0)
        self.assertEqual(len(FakeBuiltinRunner.instances), 1)

    def test_dsh_setting_routes_foreground_ordinary_task_to_dsh(self):
        controller = self._build(engine="dsh")
        controller.start("Open Notepad and type hello", False)
        self.assertEqual(len(FakeDshRunner.instances), 1)
        self.assertEqual(FakeBuiltinRunner.instances, [])
        runner = FakeDshRunner.instances[0]
        self.assertIs(runner.kwargs["runtime"], FAKE_RUNTIME)
        self.assertIsNone(runner.kwargs.get("resume_session_id"))
        self.assertTrue(callable(runner.kwargs.get("on_update")))
        self.assertTrue(callable(runner.kwargs.get("on_session")))

    def test_background_stays_builtin(self):
        controller = self._build(engine="dsh")
        controller.start("Open Notepad", True)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(len(FakeBuiltinRunner.instances), 1)

    def test_document_workbench_stays_builtin_or_existing_document_route(self):
        class Workbench:
            active_doc = {"app": "excel"}
            selected_skills = None

        controller = self._build(
            engine="dsh",
            workbench_factory=lambda goal: Workbench(),
        )
        controller.start("Clean up this Excel workbook", False)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(len(FakeBuiltinRunner.instances), 1)

    def test_ordinary_desktop_with_non_document_workbench_can_use_dsh(self):
        class Workbench:
            active_doc = None
            selected_skills = None

        controller = self._build(
            engine="dsh",
            workbench_factory=lambda goal: Workbench(),
        )
        controller.start("Open Notepad", False)
        self.assertEqual(len(FakeDshRunner.instances), 1)
        self.assertEqual(FakeBuiltinRunner.instances, [])

    def test_injected_runner_factory_is_kept(self):
        injected = []

        def factory(goal, **kwargs):
            runner = FakeBuiltinRunner(goal, **kwargs)
            injected.append(runner)
            return runner

        controller = self._build(
            engine="dsh", runner_factory=factory
        )
        controller.start("Open Notepad", False)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(injected, FakeBuiltinRunner.instances)
        self.assertEqual(len(injected), 1)

    def test_explicit_negative_or_safety_constraint_stays_builtin(self):
        for goal in (
            "Open Notepad without saving anything",
            "Read only check the screen, do not change anything",
            "Never open any app",
        ):
            with self.subTest(goal=goal):
                FakeBuiltinRunner.instances = []
                FakeDshRunner.instances = []
                controller = self._build(engine="dsh")
                controller.start(goal, False)
                self.assertEqual(FakeDshRunner.instances, [])
                self.assertEqual(len(FakeBuiltinRunner.instances), 1)

    def test_single_browser_tab_qa_goal_routes_to_dsh(self):
        class Workbench:
            pass

        goal = (
            "Find two used HEAD Speed Pro rackets in Indonesia under two million "
            "rupiah each. Use one working browser tab. Open actual listings and put "
            "prices, seller ratings, and direct links in a new Notepad tab."
        )
        controller = self._build(
            engine="dsh",
            workbench_factory=lambda goal: Workbench(),
        )
        controller.start(goal, False)
        self.assertEqual(len(FakeDshRunner.instances), 1)
        self.assertEqual(FakeBuiltinRunner.instances, [])
        self.assertEqual(FakeDshRunner.instances[0].goal, goal)

    def test_new_dsh_start_omits_prior_builtin_context(self):
        controller = self._build(engine="dsh")
        controller.start("Run a background check", True)
        FakeBuiltinRunner.instances[0].kwargs["on_update"](
            TaskUpdate("done", "PRIOR BUILTIN RESULT", ())
        )
        controller.start("Open Notepad", False)
        dsh = FakeDshRunner.instances[0]
        self.assertNotIn("PRIOR BUILTIN RESULT", dsh.goal)
        self.assertNotIn("Run a background check", dsh.goal)

    def test_resume_not_blocked_by_negative_text_in_prior_result(self):
        controller = self._build(engine="dsh")
        controller.start("Open Notepad", False)
        first = FakeDshRunner.instances[0]
        first.kwargs["on_update"](
            TaskUpdate("done", "Do not save anything; opened Notepad.", ())
        )
        controller.add_note("Type hello")
        self.assertEqual(len(FakeDshRunner.instances), 2)
        self.assertEqual(FakeDshRunner.instances[1].kwargs.get("resume_session_id"), "sid-1")

    def test_followup_without_a_session_still_knows_the_earlier_request(self):
        controller = self._build(engine="dsh")
        controller.start("Find two used rackets", False)
        first = FakeDshRunner.instances[0]
        first.kwargs["on_session_reset"]()
        first.kwargs["on_update"](TaskUpdate("partial", "It stopped early", ()))
        controller.add_note("Keep going")
        second = FakeDshRunner.instances[1]
        self.assertIsNone(second.kwargs.get("resume_session_id"))
        self.assertIn("Find two used rackets", second.goal)

    def test_partial_result_keeps_the_session_unless_the_runner_drops_it(self):
        controller = self._build(engine="dsh")
        controller.start("Find two used rackets", False)
        FakeDshRunner.instances[0].kwargs["on_update"](
            TaskUpdate("partial", "Found one so far", ())
        )
        controller.add_note("Keep going")
        self.assertEqual(FakeDshRunner.instances[1].kwargs.get("resume_session_id"), "sid-1")

    def test_note_while_a_finished_run_closes_resumes_its_session(self):
        controller = self._build(engine="dsh")
        controller.start("Find two used rackets", False)
        first = FakeDshRunner.instances[0]
        with mock.patch.object(first, "stop", side_effect=first.kwargs["on_session_reset"]):
            controller.add_note("Cheaper ones")
        self.assertEqual(FakeDshRunner.instances[1].kwargs.get("resume_session_id"), "sid-1")

    def test_unavailable_runtime_stays_builtin(self):
        controller = self._build(engine="dsh", runtime=None)
        controller.start("Open Notepad", False)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(len(FakeBuiltinRunner.instances), 1)

    def test_no_fallback_replay_after_dispatch(self):
        FakeDshRunner.finish_on_start = "partial"
        FakeDshRunner.reset_on_error = True
        controller = self._build(engine="dsh")
        controller.start("Open Notepad", False)
        self.assertEqual(len(FakeDshRunner.instances), 1)
        self.assertEqual(FakeBuiltinRunner.instances, [])

        FakeDshRunner.instances = []
        FakeBuiltinRunner.instances = []
        FakeDshRunner.finish_on_start = None
        FakeDshRunner.fail_on_start = True
        controller = self._build(engine="dsh")
        controller.start("Open Notepad", False)
        self.assertEqual(len(FakeDshRunner.instances), 1)
        self.assertEqual(FakeBuiltinRunner.instances, [])

    def test_consent_still_required_before_dsh(self):
        controller = self._build(
            engine="dsh", consent=None
        )
        controller.start("Open Notepad", False)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(FakeBuiltinRunner.instances, [])
        self.assertEqual(controller._panel_state, "consent")

    def test_setup_requirements_still_require_exe_and_cua(self):
        controller = self._build(engine="dsh", cua="")
        self.assertFalse(controller.available())
        controller.start("Open Notepad", False)
        self.assertEqual(FakeDshRunner.instances, [])
        self.assertEqual(FakeBuiltinRunner.instances, [])

    def test_followup_resumes_then_stop_new_task_error_and_expiry_reset(self):
        controller = self._build(engine="dsh")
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

    def test_non_dsh_task_in_between_resets_dsh_session(self):
        controller = self._build(engine="dsh")
        controller.start("Open Notepad", False)
        first = FakeDshRunner.instances[0]
        first.kwargs["on_update"](TaskUpdate("done", "Opened Notepad.", ()))
        controller.start("Run in background", True)
        self.assertEqual(len(FakeBuiltinRunner.instances), 1)
        FakeBuiltinRunner.instances[0].kwargs["on_update"](
            TaskUpdate("done", "Ran in background.", ())
        )
        self.assertIsNone(controller._dsh_session_id)
        controller.start("Open Calculator", False)
        self.assertEqual(len(FakeDshRunner.instances), 2)
        self.assertIsNone(FakeDshRunner.instances[1].kwargs.get("resume_session_id"))

    def test_stale_runner_callback_after_terminal_is_ignored(self):
        controller = self._build(engine="dsh")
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
