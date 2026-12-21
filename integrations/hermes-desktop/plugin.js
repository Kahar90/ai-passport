// Passport Voice — Hermes Desktop plugin (id: passport-voice).
//
// Links Passport's dictation to the focused local default-agent chat, or to an
// explicitly pinned chat. It writes only metadata (ids, profile, heartbeat)
// into the plugin data vault; it never reads chat content and never touches the
// network. Pinning and focus are separate files so a focus change can never
// move the pin:
//
//   data/target.json  {version:1, profile:'default', pinned:<storedSessionId>}
//   data/focus.json   {version:1, profile:'default', focused:<storedSessionId>, heartbeat:<ms>}
//
// bridge/hermes_target.py reads the same files on the Python side.

import { host, haptic } from '@hermes/plugin-sdk'
import { PALETTE_AREA, STATUSBAR_AREAS } from '@hermes/plugin-sdk'
import { useState, useEffect } from 'react'
import { jsx } from 'react/jsx-runtime'

export const PLUGIN_ID = 'passport-voice'
export const DATA_VAULT = 'data'
export const TARGET_FILE = 'target.json'
export const FOCUS_FILE = 'focus.json'
export const EXPECTED_PROFILE = 'default'
export const SCHEMA_VERSION = 1
export const FOCUS_MAX_AGE_MS = 15000
export const FOCUS_MAX_SKEW_MS = 60000
export const MAX_ID_LEN = 256
export const HEARTBEAT_MS = 4000

// --- pure helpers (exported for tests) -------------------------------------

export function isValidId(value) {
  if (typeof value !== 'string') return false
  if (value.length === 0 || value.length > MAX_ID_LEN) return false
  // Reject control characters: ids are opaque but must stay printable.
  for (const ch of value) {
    const code = ch.codePointAt(0)
    if (code < 0x20 || code === 0x7f) return false
  }
  return true
}

// A route is eligible only when it is the local default agent. Remote profiles
// (SSH / per-agent URL aliases) must never receive a handoff.
export function isEligibleRoute(route) {
  if (!route || typeof route !== 'object') return false
  if (route.profile !== EXPECTED_PROFILE) return false
  if (route.targetProfile !== undefined && route.targetProfile !== EXPECTED_PROFILE) {
    return false
  }
  if (route.mode !== undefined && route.mode !== 'local') return false
  return true
}

export function buildPinRecord(storedSessionId) {
  if (!isValidId(storedSessionId)) return null
  return { version: SCHEMA_VERSION, profile: EXPECTED_PROFILE, pinned: storedSessionId }
}

export function buildFocusRecord(storedSessionId, now) {
  if (!isValidId(storedSessionId)) return null
  if (typeof now !== 'number' || !Number.isFinite(now)) return null
  return {
    version: SCHEMA_VERSION,
    profile: EXPECTED_PROFILE,
    focused: storedSessionId,
    heartbeat: now
  }
}

// Validate a parsed target.json. Returns the pinned id or null.
export function validatePinRecord(record) {
  if (!record || typeof record !== 'object') return null
  if (record.version !== SCHEMA_VERSION) return null
  if (record.profile !== EXPECTED_PROFILE) return null
  if (!isValidId(record.pinned)) return null
  return record.pinned
}

// Whether a focus record is fresh enough to trust (bounded age and skew).
export function isFreshFocus(record, now) {
  if (!record || typeof record !== 'object') return false
  if (record.version !== SCHEMA_VERSION) return false
  if (record.profile !== EXPECTED_PROFILE) return false
  const beat = record.heartbeat
  if (typeof beat !== 'number' || !Number.isFinite(beat)) return false
  const age = now - beat
  if (age < -FOCUS_MAX_SKEW_MS) return false
  return age <= FOCUS_MAX_AGE_MS
}

export function validateFocusRecord(record, now) {
  if (!isFreshFocus(record, now)) return null
  if (!isValidId(record.focused)) return null
  return record.focused
}

// --- controller ------------------------------------------------------------

// Owns the pin and focus files. All writes go through one promise chain so two
// async writes can never interleave and corrupt a file.
export class PassportVoiceController {
  constructor(ctx, hostApi, opts = {}) {
    this.ctx = ctx
    this.host = hostApi
    this.now = opts.now || (() => Date.now())
    this.heartbeatMs = opts.heartbeatMs || HEARTBEAT_MS
    this._writeChain = Promise.resolve()
    this._timer = null
    // `undefined` means no focus file has been written or cleared yet, so the
    // first non-eligible refresh clears a stale record left by a previous run.
    this._lastFocus = undefined
    this._disposed = false
    this._statusListeners = new Set()
    this._state = { linked: false, pinned: null, focused: null, message: '' }
    this._unsubscribers = []
  }

  get state() {
    return this._state
  }

  subscribeStatus(fn) {
    this._statusListeners.add(fn)
    return () => this._statusListeners.delete(fn)
  }

  _emit(patch) {
    this._state = { ...this._state, ...patch }
    for (const fn of this._statusListeners) {
      try {
        fn(this._state)
      } catch {
        // A bad listener must not break the controller.
      }
    }
  }

  _enqueue(task) {
    const run = this._writeChain.then(task, task)
    // Swallow rejection on the chain so one failure doesn't poison the rest.
    this._writeChain = run.catch(() => {})
    return run
  }

  async _writeJson(name, record) {
    const res = await this.ctx.files.writeText(
      DATA_VAULT,
      name,
      JSON.stringify(record)
    )
    if (!res || res.ok === false) {
      throw new Error('write failed')
    }
    return res
  }

  async _readJson(name) {
    let res
    try {
      res = await this.ctx.files.readText(DATA_VAULT, name)
    } catch {
      return null
    }
    if (!res || res.ok === false || typeof res.text !== 'string') return null
    try {
      const parsed = JSON.parse(res.text)
      return parsed && typeof parsed === 'object' ? parsed : null
    } catch {
      return null
    }
  }

  async loadPin() {
    const record = await this._readJson(TARGET_FILE)
    const pinned = validatePinRecord(record)
    this._emit({ pinned, linked: Boolean(pinned) })
    return pinned
  }

  // The stored session id of the currently focused chat, if it is a local
  // default-agent chat. Returns null for drafts, remote profiles, or none.
  _currentEligibleFocus() {
    const focused = this.host.state.focusedStoredSessionId.get()
    if (!isValidId(focused)) return null
    const ownerAtom = this.host.state.focusedSessionOwner
    const owner = ownerAtom && typeof ownerAtom.get === 'function' ? ownerAtom.get() : null
    if (owner) {
      if (owner.connectionId !== 'local' || owner.profile !== EXPECTED_PROFILE) return null
      return focused
    }
    const profile = this.host.state.focusedSessionProfile.get()
    if (profile !== EXPECTED_PROFILE) return null
    return focused
  }

  // Pin the focused saved local default chat. Never called on focus changes.
  async linkCurrent() {
    const focused = this._currentEligibleFocus()
    if (!focused) {
      this._emit({ message: 'Open a saved local default chat to link.' })
      return false
    }
    const record = buildPinRecord(focused)
    if (!record) {
      this._emit({ message: 'That chat cannot be linked.' })
      return false
    }
    try {
      await this._enqueue(() => this._writeJson(TARGET_FILE, record))
    } catch {
      this._emit({ message: 'Could not save the link.' })
      return false
    }
    this._emit({ pinned: focused, linked: true, message: 'Linked this chat.' })
    haptic('tap')
    return true
  }

  async unlink() {
    try {
      await this._enqueue(() => this._writeJson(TARGET_FILE, null))
    } catch {
      this._emit({ message: 'Could not remove the link.' })
      return false
    }
    this._emit({ pinned: null, linked: false, message: 'Unlinked.' })
    haptic('tap')
    return true
  }

  // Refresh focus.json for the focused chat, or clear it when the focus is not
  // an eligible local default chat. This never touches the pin.
  async refreshFocus() {
    if (this._disposed) return
    const focused = this._currentEligibleFocus()
    if (!focused) {
      await this._clearFocus()
      return
    }
    const record = buildFocusRecord(focused, this.now())
    if (!record) {
      await this._clearFocus()
      return
    }
    try {
      await this._enqueue(() => this._writeJson(FOCUS_FILE, record))
      this._lastFocus = focused
      this._emit({ focused })
    } catch {
      // A failed heartbeat leaves the old (soon stale) record; fail closed.
    }
  }

  async _clearFocus() {
    if (this._lastFocus === null) {
      this._emit({ focused: null })
      return
    }
    try {
      await this._enqueue(() => this._writeJson(FOCUS_FILE, null))
    } catch {
      // Ignore: a stale record will age out on the Python side.
    }
    this._lastFocus = null
    this._emit({ focused: null })
  }

  start() {
    this._startHeartbeat()
    this._subscribeFocus()
    void this.loadPin()
  }

  _startHeartbeat() {
    if (this._timer) return
    void this.refreshFocus()
    this._timer = setInterval(() => {
      void this.refreshFocus()
    }, this.heartbeatMs)
    if (this._timer && typeof this._timer.unref === 'function') {
      this._timer.unref()
    }
  }

  _subscribeFocus() {
    const atom = this.host.state.focusedStoredSessionId
    if (atom && typeof atom.subscribe === 'function') {
      const unsub = atom.subscribe(() => {
        void this.refreshFocus()
      })
      if (typeof unsub === 'function') this._unsubscribers.push(unsub)
    }
  }

  async dispose() {
    if (this._disposed) return
    this._disposed = true
    if (this._timer) {
      clearInterval(this._timer)
      this._timer = null
    }
    for (const unsub of this._unsubscribers) {
      try {
        unsub()
      } catch {
        // ignore
      }
    }
    this._unsubscribers = []
    await this._clearFocus()
  }
}

// --- UI --------------------------------------------------------------------

function StatusChip({ controller }) {
  const [, force] = useState(0)
  useEffect(() => {
    return controller.subscribeStatus(() => force((n) => n + 1))
  }, [controller])
  const s = controller.state
  const label = s.linked ? 'Passport: linked' : 'Passport: not linked'
  return jsx('button', {
    type: 'button',
    title: s.message || label,
    className: 'px-1.5 text-[0.6875rem] text-(--ui-text-tertiary)',
    onClick: () => {
      haptic('tap')
      void (s.linked ? controller.unlink() : controller.linkCurrent())
    },
    children: label
  })
}

// --- plugin ----------------------------------------------------------------

export default {
  id: PLUGIN_ID,
  name: 'Passport Voice',
  defaultEnabled: false,
  register(ctx) {
    const controller = new PassportVoiceController(ctx, host)

    ctx.registerMany([
      {
        id: 'link',
        area: PALETTE_AREA,
        data: {
          id: 'passport-voice.link',
          label: 'Passport: Link this chat',
          keywords: ['passport', 'link', 'hermes', 'dictation'],
          run: () => void controller.linkCurrent()
        }
      },
      {
        id: 'unlink',
        area: PALETTE_AREA,
        data: {
          id: 'passport-voice.unlink',
          label: 'Passport: Unlink chat',
          keywords: ['passport', 'unlink', 'hermes', 'dictation'],
          run: () => void controller.unlink()
        }
      }
    ])

    ctx.register({
      id: 'status',
      area: STATUSBAR_AREAS.right,
      order: 140,
      render: () => jsx(StatusChip, { controller })
    })

    controller.start()

    // Dispose clears focus.json so a stale focus never outlives the plugin.
    return () => {
      void controller.dispose()
    }
  }
}
