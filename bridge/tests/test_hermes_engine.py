import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import hermes_engine as he


FAKE_SERVER = textwrap.dedent(
    """
    import json
    import os
    import sys

    home = os.environ.get("HERMES_HOME", "")
    resume_fail = os.environ.get("FAKE_RESUME_FAIL") == "1"
    counter_path = os.path.join(home, "counter.txt")
    try:
        with open(counter_path) as fh:
            counter = int(fh.read().strip() or "0")
    except Exception:
        counter = 0
    counter += 1
    try:
        with open(counter_path, "w") as fh:
            fh.write(str(counter))
    except Exception:
        pass

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    prompt_id = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            sid = "sess-%s-%d" % (os.path.basename(home.rstrip("/\\\\")), counter)
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
        elif method == "session/resume":
            if resume_fail:
                send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "no session"}})
            else:
                send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": msg["params"]["sessionId"]}})
        elif method == "session/prompt":
            sid = msg["params"]["sessionId"]
            blocks = msg["params"].get("prompt")
            if not isinstance(blocks, list) or not blocks or not isinstance(blocks[0], dict) or blocks[0].get("type") != "text":
                send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "prompt must be content blocks"}})
                continue
            if blocks[0].get("text") == "block":
                prompt_id = req_id
                continue
            for piece in ("hello ", "world"):
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"sessionId": sid,
                                 "update": {"sessionUpdate": "agent_message_chunk",
                                            "content": {"type": "text", "text": piece}}}})
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        elif method == "session/cancel":
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": msg["params"]["sessionId"],
                             "update": {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "partial"}}}})
            send({"jsonrpc": "2.0", "id": prompt_id, "error": {"code": "cancelled", "message": "cancelled"}})
    """
)


def _write_fake_server(directory):
    path = Path(directory) / "fake_hermes_acp.py"
    path.write_text(FAKE_SERVER, encoding="utf-8")
    return path


class FakeProcessFactory:
    """Spawns the fake ACP server as a real subprocess."""

    def __init__(self, script_path):
        self.script_path = str(script_path)
        self.spawned = []

    def __call__(self, cmd, **kwargs):
        import subprocess

        full = [sys.executable, self.script_path]
        env = dict(kwargs.pop("env", os.environ))
        process = subprocess.Popen(full, env=env, **kwargs)
        self.spawned.append(process)
        return process


class _HangingStdout:
    """A stdout whose ``readline`` blocks until released, then returns ""."""

    def __init__(self):
        import threading

        self._release = threading.Event()

    def readline(self):
        self._release.wait()
        return ""

    def release(self):
        self._release.set()


class _HangingStdin:
    def write(self, data):
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


class HangingProcess:
    """A fake process that never answers until released."""

    def __init__(self):
        self.stdout = _HangingStdout()
        self.stdin = _HangingStdin()
        self.pid = 0
        self.terminated = False
        self._returncode = None

    def poll(self):
        return self._returncode

    def terminate(self):
        self.terminated = True
        self._returncode = -15
        self.stdout.release()

    def kill(self):
        self.terminate()

    def wait(self, timeout=None):
        return self._returncode


class HangingFactory:
    def __init__(self):
        self.spawned = []

    def __call__(self, cmd, **kwargs):
        process = HangingProcess()
        self.spawned.append(process)
        return process


class HermesEngineTests(unittest.TestCase):
    def test_missing_provider_key_keeps_quick_ask_available(self):
        engine = he.HermesEngine(
            he.HermesConfig(enabled=True, executable=sys.executable),
            env_provider=lambda: {},
        )
        self.assertFalse(engine.available())

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hermes-test-"))
        self.addCleanup(self._cleanup)
        self.script = _write_fake_server(self.tmp)
        self.profiles = self.tmp / "profiles"
        self.factory = FakeProcessFactory(self.script)

    def _cleanup(self):
        import shutil

        for process in getattr(self.factory, "spawned", []):
            try:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _engine(self, enabled=True, **kwargs):
        kwargs.setdefault("timeout", 5.0)
        kwargs.setdefault("request_timeout", 5.0)
        config = he.HermesConfig(enabled=enabled, profiles_root=self.profiles, **kwargs)
        return he.HermesEngine(config, process_factory=self.factory)

    def test_disabled_by_default(self):
        engine = he.HermesEngine()
        self.assertFalse(engine.enabled)
        self.assertFalse(engine.available())
        with self.assertRaises(he.HermesUnavailableError):
            engine.ask("customer-a", "hi")

    def test_prompt_streams_and_persists(self):
        engine = self._engine()
        self.assertTrue(engine.available())
        chunks = []
        reply = engine.ask("customer-a", "hi", on_chunk=chunks.append)
        self.assertIsInstance(reply, he.HermesReply)
        self.assertEqual(reply.text, "hello world")
        self.assertEqual(chunks, ["hello ", "world"])
        self.assertEqual(reply.scope_id, "customer-a")
        self.assertEqual(reply.stop_reason, "end_turn")
        self.assertTrue(reply.session_id)
        saved = (self.profiles / "customer-a" / he.SESSION_ID_FILE).read_text(encoding="utf-8")
        self.assertEqual(saved, reply.session_id)
        engine.close()

    def test_timeout_raises_and_discards_process(self):
        import time

        factory = HangingFactory()
        config = he.HermesConfig(
            enabled=True,
            profiles_root=self.profiles,
            timeout=0.3,
            request_timeout=0.3,
        )
        engine = he.HermesEngine(config, process_factory=factory)
        begin = time.monotonic()
        with self.assertRaises(he.HermesError) as ctx:
            engine.ask("customer-a", "hi")
        elapsed = time.monotonic() - begin
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(elapsed, 1.5)
        self.assertEqual(len(factory.spawned), 1)
        self.assertTrue(factory.spawned[0].terminated)
        session = engine._sessions.get("customer-a")
        self.assertIsNotNone(session)
        self.assertIsNone(session._process)
        self.assertIsNone(session.session_id)
        engine.close()

    def test_resume_uses_saved_session(self):
        engine = self._engine()
        first = engine.ask("customer-a", "hi")
        engine.close()
        engine2 = self._engine()
        second = engine2.ask("customer-a", "again")
        self.assertEqual(first.session_id, second.session_id)
        engine2.close()

    def test_resume_error_falls_back_to_new(self):
        engine = self._engine()
        first = engine.ask("customer-a", "hi")
        engine.close()
        os.environ["FAKE_RESUME_FAIL"] = "1"
        try:
            engine2 = self._engine()
            second = engine2.ask("customer-a", "again")
        finally:
            del os.environ["FAKE_RESUME_FAIL"]
        self.assertNotEqual(first.session_id, second.session_id)
        engine2.close()

    def test_two_scopes_isolated(self):
        engine = self._engine()
        a = engine.ask("customer-a", "hi")
        b = engine.ask("customer-b", "hi")
        self.assertNotEqual(a.session_id, b.session_id)
        home_a = self.profiles / "customer-a"
        home_b = self.profiles / "customer-b"
        self.assertTrue(home_a.is_dir())
        self.assertTrue(home_b.is_dir())
        self.assertNotEqual(home_a, home_b)
        engine.close()

    def test_temporary_scope_removed_on_close(self):
        engine = self._engine()
        session = he.HermesSession(
            engine.config,
            "temp-scope",
            command=[sys.executable, "acp"],
            persistent=False,
            process_factory=self.factory,
        )
        home = session.home
        self.assertTrue(home.is_dir())
        self.assertFalse(str(home).startswith(str(self.profiles)))
        session.prompt("hi")
        readonly = home / "pack.idx"
        readonly.write_text("locked", encoding="utf-8")
        os.chmod(readonly, 0o444)
        session.close()
        self.assertFalse(home.exists())

    def test_cancel_raises_cancelled(self):
        import threading
        import time

        engine = self._engine()
        result = {}

        def run():
            try:
                engine.ask("customer-a", "block")
            except he.HermesCancelledError:
                result["cancelled"] = True
            except Exception as exc:
                result["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            session = engine._sessions.get("customer-a")
            if session is not None and session.session_id is not None:
                break
            time.sleep(0.02)
        engine.cancel("customer-a")
        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result.get("cancelled"), result)
        engine.close()

    def test_warm_starts_session_once(self):
        import time

        engine = self._engine()
        engine.warm("customer-a")
        engine.warm("customer-a")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not engine.ready("customer-a"):
            time.sleep(0.02)
        self.assertTrue(engine.ready("customer-a"))
        self.assertEqual(len(self.factory.spawned), 1)
        engine.close()

    def test_warm_on_ready_session_does_not_start_again(self):
        import time

        engine = self._engine()
        engine.warm("customer-a")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not engine.ready("customer-a"):
            time.sleep(0.02)
        self.assertTrue(engine.ready("customer-a"))
        session = engine._sessions["customer-a"]
        calls = []
        original = session._start_locked

        def counting_start():
            calls.append(1)
            return original()

        session._start_locked = counting_start
        engine.warm("customer-a")
        time.sleep(0.2)
        self.assertEqual(calls, [])
        self.assertEqual(len(self.factory.spawned), 1)
        engine.close()

    def test_ready_false_before_true_after(self):
        import time

        engine = self._engine()
        self.assertFalse(engine.ready("customer-a"))
        engine.warm("customer-a")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not engine.ready("customer-a"):
            time.sleep(0.02)
        self.assertTrue(engine.ready("customer-a"))
        engine.close()

    def test_ready_false_after_process_exits(self):
        import time

        engine = self._engine()
        engine.warm("customer-a")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not engine.ready("customer-a"):
            time.sleep(0.02)
        self.assertTrue(engine.ready("customer-a"))
        process = self.factory.spawned[0]
        process.terminate()
        process.wait(timeout=5)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and engine.ready("customer-a"):
            time.sleep(0.02)
        self.assertFalse(engine.ready("customer-a"))
        engine.close()

    def test_warm_disabled_does_nothing(self):
        import time

        engine = self._engine(enabled=False)
        engine.warm("customer-a")
        time.sleep(0.2)
        self.assertFalse(engine.ready("customer-a"))
        self.assertEqual(len(self.factory.spawned), 0)
        engine.close()

    def test_close_does_not_block_on_warming_session(self):
        import threading
        import time

        engine = self._engine()
        with engine._lock:
            session = engine._session_for("customer-a", True)
        started = threading.Event()
        release = threading.Event()

        def slow_start():
            started.set()
            release.wait(timeout=5.0)

        session._start_locked = slow_start
        warmer = threading.Thread(target=session.start_if_needed)
        warmer.start()
        self.assertTrue(started.wait(timeout=5.0))
        begin = time.monotonic()
        engine.reset_scope("customer-a")
        elapsed = time.monotonic() - begin
        self.assertLess(elapsed, 1.0)
        release.set()
        warmer.join(timeout=5.0)
        self.assertFalse(warmer.is_alive())
        engine.close()

    def test_warm_does_not_restart_when_prompt_already_started(self):
        import time

        engine = self._engine()
        first = engine.ask("customer-a", "hi")
        self.assertTrue(engine.ready("customer-a"))
        spawned_before = len(self.factory.spawned)
        engine.warm("customer-a")
        time.sleep(0.2)
        self.assertEqual(len(self.factory.spawned), spawned_before)
        saved = (self.profiles / "customer-a" / he.SESSION_ID_FILE).read_text(encoding="utf-8")
        self.assertEqual(saved, first.session_id)
        engine.close()

    def test_redact_secrets(self):
        text = "key sk-abcdef123456 and api_key: supersecretvalue"
        redacted = he.redact_secrets(text)
        self.assertNotIn("sk-abcdef123456", redacted)
        self.assertNotIn("supersecretvalue", redacted)

    def test_env_isolation_strips_providers(self):
        captured = {}

        def env_provider():
            return {
                "OPENAI_API_KEY": "x",
                "ANTHROPIC_API_KEY": "y",
                "HERMES_SECRET": "z",
                "DEEPSEEK_BASE": "w",
                "DEEPSEEK_API_KEY": "keep-me",
                "PATH": os.environ.get("PATH", ""),
            }

        config = he.HermesConfig(enabled=True, profiles_root=self.profiles)
        session = he.HermesSession(
            config,
            "customer-a",
            command=[sys.executable, "acp"],
            persistent=True,
            env_provider=env_provider,
            process_factory=self.factory,
        )
        env = session._child_env()
        captured.update(env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("HERMES_SECRET", env)
        self.assertNotIn("DEEPSEEK_BASE", env)
        self.assertEqual(env["DEEPSEEK_API_KEY"], "keep-me")
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["HERMES_NO_UPDATE_CHECK"], "1")
        self.assertEqual(env["HERMES_DISABLE_TELEMETRY"], "1")
        self.assertEqual(env["HERMES_HOME"], str(session.home))
        self.assertIn("HERMES_GATEWAY_LOCK_DIR", env)


class FindHermesCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hermes-cmd-"))
        self.addCleanup(self._cleanup)
        self.root = self.tmp / "hermes"
        (self.root / "bin").mkdir(parents=True)
        self.launcher = self.root / "bin" / "hermes.exe"
        self.launcher.write_text("", encoding="utf-8")

    def _cleanup(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_venv(self, install, env, mtime):
        env_dir = self.root / "installs" / install / "environments" / env
        python = env_dir / "venv" / "Scripts" / "python.exe"
        python.parent.mkdir(parents=True)
        python.write_text("", encoding="utf-8")
        marker = env_dir / "workspace" / "hermes_cli" / "__init__.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("", encoding="utf-8")
        os.utime(python, (mtime, mtime))
        return python

    def test_venv_found_returns_module_command(self):
        python = self._make_venv("i1", "e1", 1000.0)
        with mock.patch.object(he.shutil, "which", return_value=str(self.launcher)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(python), "-m", "hermes_cli.main", "acp"])

    def test_two_venvs_pick_newest(self):
        self._make_venv("i1", "e1", 1000.0)
        newest = self._make_venv("i2", "e2", 2000.0)
        with mock.patch.object(he.shutil, "which", return_value=str(self.launcher)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(newest), "-m", "hermes_cli.main", "acp"])

    def test_no_venv_falls_back_to_launcher(self):
        with mock.patch.object(he.shutil, "which", return_value=str(self.launcher)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(self.launcher), "acp"])

    def test_no_launcher_returns_none(self):
        with mock.patch.object(he.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "empty")}):
            command = he.find_hermes_command()
        self.assertIsNone(command)

    def test_localappdata_launcher_used(self):
        with mock.patch.object(he.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp)}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(self.launcher), "acp"])

    def test_desktop_alias_on_path_still_finds_local_venv(self):
        python = self._make_venv("i1", "e1", 1000.0)
        alias_dir = self.tmp / "Microsoft" / "WindowsApps"
        alias_dir.mkdir(parents=True)
        alias = alias_dir / "hermes.exe"
        alias.write_text("", encoding="utf-8")
        with mock.patch.object(he.shutil, "which", return_value=str(alias)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp)}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(python), "-m", "hermes_cli.main", "acp"])

    def test_desktop_alias_without_any_venv_uses_alias(self):
        alias_dir = self.tmp / "Microsoft" / "WindowsApps"
        alias_dir.mkdir(parents=True)
        alias = alias_dir / "hermes.exe"
        alias.write_text("", encoding="utf-8")
        with mock.patch.object(he.shutil, "which", return_value=str(alias)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp)}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(alias), "acp"])

    def test_configured_path_returns_path_command(self):
        configured = self.tmp / "custom-hermes.exe"
        configured.write_text("", encoding="utf-8")
        command = he.find_hermes_command(str(configured))
        self.assertEqual(command, [str(configured), "acp"])


if __name__ == "__main__":
    unittest.main()
