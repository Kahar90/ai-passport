"""Passport's own DeepSeek Harness profile: remembered permissions and the on-screen glow.

A profile of its own keeps what the user allowed for Passport out of the profiles that the
user, or another program, runs DeepSeek Harness with.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import List, Optional

PROFILE_NAME = "passport"
# The profile that ships with DeepSeek Harness. It works, but forgets and draws nothing.
STOCK_PROFILE = "cua-mcp"

# A single-process ACP profile: one DeepSeek Harness process runs the in-process Windows CUA
# instead of spawning a second process and relay_js on every task.
ACP_PROFILE_NAME = "passport-acp"
ELICIT_PORT_ENV = "PASSPORT_ELICIT_PORT"
ELICIT_NONCE_ENV = "PASSPORT_ELICIT_NONCE"

# Answers DeepSeek Harness's questions through Passport's own loopback server, so the user sees
# the same permission prompts and remembered grants as before.
_CONSENT_JS = r"""
export const name = 'passport-consent'

export function apply(ctx) {
  ctx.on('user-questions/request', async (request, next) => {
    const port = process.env.PASSPORT_ELICIT_PORT
    const nonce = process.env.PASSPORT_ELICIT_NONCE
    if (!port || !nonce) return next()
    const answers = []
    for (const q of request.questions ?? []) {
      const labels = (q.options ?? []).map(o => o.label).filter(x => typeof x === 'string')
      const message = q.detail ? q.question + '\n\n' + q.detail : q.question
      const body = {
        message,
        requestedSchema: {
          type: 'object',
          properties: { decision: { type: 'string', enum: labels } },
        },
      }
      const reply = await fetch('http://127.0.0.1:' + port + '/elicit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Passport-Nonce': nonce },
        body: JSON.stringify(body),
        signal: request.signal,
      })
      const result = await reply.json().catch(() => ({}))
      const decision = result?.content?.decision
      if (reply.ok && result.action === 'accept' && typeof decision === 'string' && labels.includes(decision)) {
        answers.push({ id: q.id, selected: [decision] })
      } else if (q.intent?.kind === 'approval' && q.intent?.reject) {
        answers.push({ id: q.id, selected: [q.intent.reject] })
      } else {
        throw new Error('the user did not answer')
      }
    }
    return { answers }
  })
}
"""

# DeepSeek Harness draws with a program that only its desktop app includes. This plugin runs
# that program from Passport's profile. Whatever goes wrong with it, the task goes on.
_GLOW_JS = r"""
import { spawn } from 'node:child_process'
import { dirname } from 'node:path'

const animator = __ANIMATOR__
const answerMs = 3000
const idleMs = 15000
const maxStarts = 3

export const name = 'passport-glow'

export function apply(ctx) {
  let child, idle, sequence = 0, starts = 0
  const owners = new Set(), waiting = new Map()

  function start() {
    if (++starts > maxStarts) throw new Error('the animator keeps stopping')
    const started = spawn(animator, [], {
      cwd: dirname(animator), stdio: ['pipe', 'pipe', 'ignore'], windowsHide: true,
    })
    const gone = () => {
      if (child !== started) return
      child = undefined
      for (const done of waiting.values()) done()
      waiting.clear()
    }
    started.on('error', gone).on('exit', gone)
    started.stdin.on('error', gone)
    let rest = ''
    started.stdout.setEncoding('utf8').on('data', chunk => {
      const lines = (rest + chunk).split('\n')
      rest = lines.pop()
      for (const line of lines) {
        try {
          const { id } = JSON.parse(line)
          waiting.get(id)?.()
          waiting.delete(id)
        } catch {}
      }
    })
    return started
  }

  function send(message) {
    return new Promise(done => {
      try {
        child ??= start()
        const id = ++sequence
        waiting.set(id, done)
        setTimeout(() => { if (waiting.delete(id)) done() }, answerMs).unref()
        child.stdin.write(JSON.stringify({ id, ...message }) + '\n')
      } catch { done() }
    })
  }

  function draw(owner, message) {
    owners.add(owner)
    clearTimeout(idle)
    idle = setTimeout(() => {
      for (const owner of owners) if (child) send({ method: 'clear', owner })
      owners.clear()
    }, idleMs)
    idle.unref()
    return send({ owner, ...message })
  }

  ctx.on('cua/operation-prepare', ({ sessionId, windowId, input }) => {
    if (input?.type !== 'pointer' || windowId === undefined) return
    const pointer = { x: input.x, y: input.y, gesture: input.gesture }
    return draw(sessionId, { method: 'point', window: windowId, pointer, timeoutMs: answerMs })
  })
  ctx.on('cua/operation-submit', ({ sessionId, target, finished }) => {
    Promise.resolve(finished).then(result => {
      const window = target?.windowId ?? result?.windowId
      if (window !== undefined) return draw(sessionId, { method: 'settle', window })
    }).catch(() => {})
  })
  ctx.effect(() => () => {
    clearTimeout(idle)
    child?.kill()
  }, 'passport-glow')
}
"""


# The desktop app's program runs as Node only while this variable is set.
APP_AS_NODE = "ELECTRON_RUN_AS_NODE"

# A program that inherits the variable breaks if it is built like the desktop app, as VS Code
# and Slack are. This keeps it away from everything that a task starts.
_APP_AS_NODE_JS = r"""
const cp = require('node:child_process')
const { syncBuiltinESMExports } = require('node:module')

const name = '__NAME__'
const own = file => typeof file === 'string' && file.toLowerCase() === process.execPath.toLowerCase()
// The app often starts itself through helpers, each of which takes its command after "--".
const starts = (args, at) => args[at - 1] === '--' && own(args[at])
if (!process.argv.some((_, at) => starts(process.argv, at))) delete process.env[name]

const spawn = cp.spawn
cp.spawn = function (file, args, options) {
  if (!own(file)) return spawn.apply(this, arguments)
  if (!Array.isArray(args)) { options = args; args = [] }
  // Only the first one: what a sandbox helper starts in turn may not read this file.
  const nested = args.findIndex((_, at) => starts(args, at))
  args = [...args]
  if (nested > 0) args.splice(nested + 1, 0, '-r', __filename)
  args.unshift('-r', __filename)
  const env = { ...(options?.env ?? process.env), [name]: '1' }
  const child = spawn.call(this, file, args, { ...options, env })
  if (nested > 0 && child.send) {
    // The first helper gets the environment for its command in a message.
    const send = child.send
    child.send = function (message, ...rest) {
      if (message?.type === 'start' && message.env) {
        message = { ...message, env: { ...message.env, [name]: '1' } }
      }
      return send.call(this, message, ...rest)
    }
  }
  return child
}
syncBuiltinESMExports()
"""


def profile_dir() -> Path:
    home = (os.environ.get("DSH_HOME") or "").strip()
    root = Path(os.path.expanduser(home)) if home else Path.home() / ".dsh"
    return root / "profiles" / PROFILE_NAME


def _storage_dir() -> Path:
    return profile_dir() / "storages"


def _questions_file() -> Path:
    return _storage_dir() / "passport_questions.json"


def _write(path: Path, text: str) -> None:
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except (OSError, UnicodeDecodeError):
        pass
    path.write_text(text, encoding="utf-8", newline="\n")


def prepare_app_as_node() -> str:
    """Write the script that the desktop app's program loads first, and return its path."""
    path = profile_dir() / "app-as-node.cjs"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, _APP_AS_NODE_JS.replace("__NAME__", APP_AS_NODE).lstrip())
    return str(path)


def prepare_profile(animator: str = "") -> str:
    """Write Passport's profile and return the name of the profile to run."""
    folder = profile_dir()
    patch = [
        "- id: storage-json",
        "  config:",
        f"    root: {json.dumps(str(_storage_dir()))}",
    ]
    try:
        _storage_dir().mkdir(parents=True, exist_ok=True)
        if animator:
            glow = folder / "glow.mjs"
            _write(glow, _GLOW_JS.replace("__ANIMATOR__", json.dumps(animator)).lstrip())
            patch += [
                "- insert:",
                "    - id: passport-glow",
                f"      name: {json.dumps(str(glow))}",
            ]
        manifest = {
            "name": f"dsh-profile-{PROFILE_NAME}",
            "private": True,
            "dependencies": {},
            "dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-cua-mcp"]}},
        }
        _write(folder / "package.json", json.dumps(manifest, indent=2) + "\n")
        _write(folder / "cordis.patch.yml", "\n".join(patch) + "\n")
    except OSError:
        return STOCK_PROFILE
    return PROFILE_NAME


def acp_profile_dir() -> Path:
    return profile_dir().parent / ACP_PROFILE_NAME


def prepare_acp_profile(animator: str = "") -> Optional[str]:
    """Write the single-process ACP profile and return its name, or None on OSError."""
    folder = acp_profile_dir()
    try:
        _storage_dir().mkdir(parents=True, exist_ok=True)
        folder.mkdir(parents=True, exist_ok=True)
        consent = folder / "consent.mjs"
        _write(consent, _CONSENT_JS.lstrip())
        patch = [
            "- id: storage-json",
            "  config:",
            f"    root: {json.dumps(str(_storage_dir()))}",
            "- insert:",
            "    - id: passport-computer-use",
            "      name: '@deepseek-ai/dsh-computer-use'",
            "    - id: passport-cua-windows",
            "      name: '@deepseek-ai/dsh-cua-windows'",
            "      disabled: !!js process.platform !== 'win32'",
            "      config:",
            "        agentPreset: ptc",
            "    - id: passport-consent",
            f"      name: {json.dumps(str(consent))}",
        ]
        if animator:
            glow = folder / "glow.mjs"
            _write(glow, _GLOW_JS.replace("__ANIMATOR__", json.dumps(animator)).lstrip())
            patch += [
                "    - id: passport-glow",
                f"      name: {json.dumps(str(glow))}",
            ]
        manifest = {
            "name": f"dsh-profile-{ACP_PROFILE_NAME}",
            "private": True,
            "dependencies": {},
            "dsh": {
                "profile": {
                    "bundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-acp-app"]
                }
            },
        }
        _write(folder / "package.json", json.dumps(manifest, indent=2) + "\n")
        _write(folder / "cordis.patch.yml", "\n".join(patch) + "\n")
    except OSError:
        return None
    return ACP_PROFILE_NAME


def _questions() -> List[str]:
    try:
        saved = json.loads(_questions_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in saved if isinstance(item, str)] if isinstance(saved, list) else []


def is_allowed(question: str) -> bool:
    """Whether the user already allowed something DeepSeek Harness cannot remember itself."""
    return question in _questions()


def remember_allowed(question: str) -> None:
    saved = _questions()
    if question in saved:
        return
    try:
        _storage_dir().mkdir(parents=True, exist_ok=True)
        _write(_questions_file(), json.dumps(saved + [question], ensure_ascii=False))
    except OSError:
        pass


def forget_permissions() -> None:
    """Ask again for every app. Raises OSError when the saved answers cannot be removed."""
    if _storage_dir().exists():
        shutil.rmtree(_storage_dir())
