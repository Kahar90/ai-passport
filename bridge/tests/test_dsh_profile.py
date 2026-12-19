import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import dsh_profile as dp
from bridge.dsh_engine import (
    ALLOW_ALWAYS,
    ALLOW_FOR_SESSION,
    CREATE_NO_WINDOW,
    ElicitationServer,
    find_dsh_runtime,
)

# Loads the plugin, plays one click on window 7, and prints how long the click was held back.
HOST_JS = r"""
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.argv[2]).href)
const on = {}, undo = []
plugin.apply({ on: (name, call) => { on[name] = call }, effect: make => { undo.push(make()) } })
const begin = Date.now()
await on['cua/operation-prepare']({ sessionId: 's', windowId: '7', input: { type: 'pointer', x: 1, y: 2, gesture: 'click' } })
on['cua/operation-submit']({ sessionId: 's', target: undefined, finished: Promise.resolve({ windowId: '7' }) })
on['cua/operation-submit']({ sessionId: 's', target: undefined, finished: Promise.reject(new Error('x')) })
await new Promise(done => setTimeout(done, 200))
undo.forEach(call => call())
console.log(JSON.stringify({ held: Date.now() - begin }))
"""

ANIMATOR_JS = r"""
const fs = require('fs')
process.stdin.setEncoding('utf8').on('data', text => {
  fs.appendFileSync(__dirname + '/seen.txt', text)
  for (const line of text.trim().split('\n')) console.log(JSON.stringify({ id: JSON.parse(line).id }))
})
"""

# Starts another program, itself, and itself through a helper, as DeepSeek Harness does.
APP_JS = r"""
const { spawn, spawnSync } = require('node:child_process')
const name = 'ELECTRON_RUN_AS_NODE'
const run = (args, options) => new Promise(done => {
  const child = spawn(process.execPath, args, { stdio: ['ignore', 'pipe', 'inherit', 'ipc'], ...options })
  let text = ''
  child.stdout.on('data', data => { text += data })
  child.on('close', () => done(text.trim()))
  if (args.includes('--')) child.send({ type: 'start', env: { PATH: 'x' } })
})
const helper = `process.once('message', m => {
  console.log(m.env['${name}'], process.argv.map(arg => arg === process.execPath ? 'app' : arg === '-r' ? arg : '').join(''))
  process.disconnect()
})`
;(async () => {
  const other = spawn('cmd.exe', ['/d', '/c', 'set'], { stdio: ['ignore', 'pipe', 'inherit'] })
  let env = ''
  other.stdout.on('data', data => { env += data })
  await new Promise(done => other.on('close', done))
  console.log(JSON.stringify({
    other: env.includes(name),
    itself: await run(['-e', `console.log('${name}' in process.env, process.execArgv[0])`]),
    helper: await run(['-e', helper, '--', process.execPath, 'x.js', 'y']),
    sandboxed: await run(['-e', helper, '--', process.execPath, 'x.js', '--', process.execPath]),
  }))
})()
"""


# Loads consent.mjs, points it at Passport's real ElicitationServer, and asks one approval question.
CONSENT_HOST_JS = r"""
import { pathToFileURL } from 'node:url'
const [pluginPath, port, nonce, labelsJson] = process.argv.slice(2)
process.env.PASSPORT_ELICIT_PORT = port
process.env.PASSPORT_ELICIT_NONCE = nonce
const labels = JSON.parse(labelsJson)
const plugin = await import(pathToFileURL(pluginPath).href)
const on = {}
plugin.apply({ on: (name, call) => { on[name] = call } })
const request = { questions: [{
  id: 'q1', question: 'Allow computer use to observe and control Calculator?', detail: 'Use the mouse',
  options: labels.map(label => ({ label })),
  intent: { kind: 'approval', reject: 'Deny' },
}] }
try {
  const answer = await on['user-questions/request'](request, () => ({ answers: 'next' }))
  console.log(JSON.stringify({ answer }))
} catch (error) {
  console.log(JSON.stringify({ error: String(error) }))
}
"""


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="dsh-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {"DSH_HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.folder = self.home / "profiles" / "passport"

    def test_programs_a_task_starts_do_not_turn_into_node(self):
        runtime = find_dsh_runtime()
        if runtime is None:
            self.skipTest("DeepSeek Harness is not installed")
        preload = dp.prepare_app_as_node()
        app = self.home / "app.js"
        app.write_text(APP_JS, encoding="utf-8")
        result = subprocess.run(
            [runtime.node, "-r", preload, str(app)],
            env={**os.environ, dp.APP_AS_NODE: "1"},
            capture_output=True, text=True, timeout=30, creationflags=CREATE_NO_WINDOW,
        )
        # Each helper gets the variable for the app behind it, and this file goes to the first.
        self.assertEqual(
            json.loads(result.stdout or "null"),
            {"other": False, "itself": "false -r", "helper": "1 appapp-r", "sandboxed": "1 appapp-rapp"},
            result.stderr,
        )

    def test_writes_a_profile_of_its_own_with_the_glow(self):
        self.assertEqual(dp.prepare_profile(r"C:\App\dsh-cua-animator.exe"), "passport")
        manifest = json.loads((self.folder / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["dsh"]["profile"]["bundles"], ["@deepseek-ai/dsh-cua-mcp"])
        patch = (self.folder / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn(json.dumps(str(self.folder / "glow.mjs")), patch)
        self.assertIn(json.dumps(str(self.folder / "storages")), patch)
        self.assertIn(
            json.dumps(r"C:\App\dsh-cua-animator.exe"),
            (self.folder / "glow.mjs").read_text(encoding="utf-8"),
        )
        self.assertEqual([p.name for p in (self.home / "profiles").iterdir()], ["passport"])

    def test_without_the_animator_the_profile_only_remembers(self):
        self.assertEqual(dp.prepare_profile(""), "passport")
        self.assertNotIn(
            "glow", (self.folder / "cordis.patch.yml").read_text(encoding="utf-8")
        )

    def test_a_folder_that_cannot_be_written_uses_the_stock_profile(self):
        (self.home / "profiles").write_text("in the way", encoding="utf-8")
        self.assertEqual(dp.prepare_profile(""), dp.STOCK_PROFILE)

    def test_forgetting_removes_every_saved_answer_and_nothing_else(self):
        dp.prepare_profile("")
        saved = self.folder / "storages" / "cua_permissions_1.json"
        saved.write_text("{}", encoding="utf-8")
        dp.remember_allowed("Use the mouse?")
        self.assertTrue(dp.is_allowed("Use the mouse?"))
        dp.forget_permissions()
        self.assertFalse(saved.exists())
        self.assertFalse(dp.is_allowed("Use the mouse?"))
        self.assertTrue((self.folder / "package.json").exists())
        dp.forget_permissions()

    def _click(self, animator_js=None):
        node = shutil.which("node") or getattr(find_dsh_runtime(), "node", None)
        if not node:
            self.skipTest("node runtime unavailable")
        dp.prepare_profile("ANIMATOR")
        plugin = self.folder / "glow.mjs"
        if animator_js is not None:
            animator = self.folder / "animator.cjs"
            animator.write_text(animator_js, encoding="utf-8")
            # Node stands in for the animator program, which is a Windows executable.
            text = plugin.read_text(encoding="utf-8")
            text = text.replace('"ANIMATOR"', json.dumps(str(animator)))
            text = text.replace("spawn(animator, []", "spawn(process.execPath, [animator]")
            plugin.write_text(text, encoding="utf-8")
        host = self.folder / "host.mjs"
        host.write_text(HOST_JS, encoding="utf-8")
        done = subprocess.run(
            [node, str(host), str(plugin)], capture_output=True, text=True, timeout=20,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["held"]

    def test_the_glow_shows_the_click_before_it_lands(self):
        self._click(ANIMATOR_JS)
        seen = [
            json.loads(line)
            for line in (self.folder / "seen.txt").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([(m["method"], m["window"]) for m in seen], [("point", "7"), ("settle", "7")])
        self.assertEqual(seen[0]["pointer"], {"x": 1, "y": 2, "gesture": "click"})

    def test_a_missing_animator_never_holds_back_a_click(self):
        self.assertLess(self._click(), 1500)

    def test_acp_profile_is_a_single_process_with_the_glow(self):
        self.assertEqual(dp.prepare_acp_profile(r"C:\App\dsh-cua-animator.exe"), dp.ACP_PROFILE_NAME)
        folder = self.home / "profiles" / "passport-acp"
        manifest = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(
            manifest["dsh"]["profile"]["bundles"],
            ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-acp-app"],
        )
        patch = (folder / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("passport-computer-use", patch)
        self.assertIn("passport-cua-windows", patch)
        self.assertIn("process.platform !== 'win32'", patch)
        self.assertIn("agentPreset: ptc", patch)
        self.assertIn(json.dumps(str(folder / "consent.mjs")), patch)
        self.assertIn(json.dumps(str(folder / "glow.mjs")), patch)
        self.assertIn(
            json.dumps(r"C:\App\dsh-cua-animator.exe"),
            (folder / "glow.mjs").read_text(encoding="utf-8"),
        )
        self.assertIn("passport-consent", (folder / "consent.mjs").read_text(encoding="utf-8"))

    def test_acp_profile_without_the_animator_has_no_glow(self):
        self.assertEqual(dp.prepare_acp_profile(""), dp.ACP_PROFILE_NAME)
        folder = self.home / "profiles" / "passport-acp"
        self.assertNotIn("glow", (folder / "cordis.patch.yml").read_text(encoding="utf-8"))
        self.assertFalse((folder / "glow.mjs").exists())

    def test_acp_profile_shares_the_storage_root(self):
        dp.prepare_acp_profile("")
        folder = self.home / "profiles" / "passport-acp"
        patch = (folder / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn(json.dumps(str(self.folder / "storages")), patch)

    def test_an_acp_folder_that_cannot_be_written_returns_none(self):
        (self.home / "profiles").write_text("in the way", encoding="utf-8")
        self.assertIsNone(dp.prepare_acp_profile(""))

    def _consent(self, decision, labels=None):
        node = shutil.which("node") or getattr(find_dsh_runtime(), "node", None)
        if not node:
            self.skipTest("node runtime unavailable")
        dp.prepare_acp_profile("")
        plugin = self.home / "profiles" / "passport-acp" / "consent.mjs"
        host = self.home / "consent-host.mjs"
        host.write_text(CONSENT_HOST_JS, encoding="utf-8")
        seen = []
        denied = []
        server = ElicitationServer(
            ask=lambda message, offered: (seen.append((message, offered)), decision)[1],
            on_denied=lambda: denied.append(True),
        )
        server.start()
        try:
            done = subprocess.run(
                [
                    node,
                    str(host),
                    str(plugin),
                    str(server.port),
                    server.nonce,
                    json.dumps(labels or [ALLOW_FOR_SESSION, ALLOW_ALWAYS, "Deny"]),
                ],
                capture_output=True, text=True, timeout=30,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        finally:
            server.stop()
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout), seen, denied

    def test_consent_accepts_the_users_choice(self):
        result, seen, denied = self._consent(True)
        self.assertEqual(
            result["answer"],
            {"answers": [{"id": "q1", "selected": [ALLOW_ALWAYS]}]},
        )
        self.assertEqual(len(seen), 1)
        self.assertIn("Calculator", seen[0][0])
        self.assertEqual(denied, [])

    def test_consent_declines_when_the_user_does_not_accept(self):
        result, seen, denied = self._consent(False)
        self.assertEqual(result["answer"], {"answers": [{"id": "q1", "selected": ["Deny"]}]})
        self.assertEqual(len(seen), 1)
        self.assertEqual(denied, [True])


if __name__ == "__main__":
    unittest.main()
