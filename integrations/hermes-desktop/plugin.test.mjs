// Tests for the Passport Voice desktop plugin. Runs with `node --test`.
//
// The plugin imports bare specifiers (@hermes/plugin-sdk, react,
// react/jsx-runtime) that only exist inside the Hermes Desktop host. We install
// a loader hook that resolves those to in-memory mocks so the real plugin.js is
// exercised here without the host.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { register } from 'node:module'

// --- mock module source ----------------------------------------------------

const MOCK_SDK = `
export const host = globalThis.__PASSPORT_TEST_HOST__
export const haptic = (...a) => { (globalThis.__PASSPORT_HAPTIC__ ||= []).push(a) }
export const useValue = (atom) => atom && atom.get ? atom.get() : undefined
export const PALETTE_AREA = 'palette'
export const STATUSBAR_AREAS = { left: 'statusBar.left', right: 'statusBar.right' }
`

const MOCK_REACT = `
export const useState = (init) => [typeof init === 'function' ? init() : init, () => {}]
export const useEffect = () => {}
`

const MOCK_JSX = `
export const jsx = (type, props) => ({ type, props })
export const jsxs = (type, props) => ({ type, props })
`

const loaderSource = `
const MOCKS = {
  '@hermes/plugin-sdk': ${JSON.stringify(MOCK_SDK)},
  'react': ${JSON.stringify(MOCK_REACT)},
  'react/jsx-runtime': ${JSON.stringify(MOCK_JSX)}
}
export async function resolve(specifier, context, next) {
  if (specifier in MOCKS) {
    return { url: 'mock:' + specifier, shortCircuit: true }
  }
  return next(specifier, context)
}
export async function load(url, context, next) {
  if (url.startsWith('mock:')) {
    const spec = url.slice('mock:'.length)
    return { format: 'module', source: MOCKS[spec], shortCircuit: true }
  }
  return next(url, context)
}
`

// Register the loader (in-memory data: URL module).
register('data:text/javascript,' + encodeURIComponent(loaderSource), import.meta.url)

// --- helpers ---------------------------------------------------------------

function makeAtom(value) {
  let v = value
  const subs = new Set()
  return {
    get: () => v,
    set: (next) => {
      v = next
      for (const fn of subs) fn(v)
    },
    subscribe: (fn) => {
      subs.add(fn)
      return () => subs.delete(fn)
    }
  }
}

function makeHost(initial = {}) {
  const profile = initial.profile ?? 'default'
  return {
    state: {
      focusedStoredSessionId: makeAtom(initial.focused ?? null),
      focusedSessionOwner: makeAtom(
        initial.owner ?? { connectionId: 'local', profile }
      ),
      focusedSessionProfile: makeAtom(profile),
      profile: makeAtom(profile)
    }
  }
}

function makeCtx() {
  const files = new Map()
  const writes = []
  const registrations = []
  const ctx = {
    source: 'plugin:passport-voice',
    files: {
      async writeText(vault, name, text) {
        writes.push({ vault, name, text })
        if (text === 'null') {
          files.delete(name)
          return { ok: true }
        }
        files.set(name, text)
        return { ok: true }
      },
      async readText(vault, name) {
        if (!files.has(name)) return { ok: false }
        return { ok: true, text: files.get(name) }
      }
    },
    register(c) {
      registrations.push(c)
      return () => {}
    },
    registerMany(cs) {
      for (const c of cs) registrations.push(c)
      return () => {}
    }
  }
  return { ctx, files, writes, registrations }
}

async function loadPlugin() {
  return import(new URL('./plugin.js', import.meta.url).href)
}

// --- tests -----------------------------------------------------------------

test('plugin declares id and is opt-in', async () => {
  globalThis.__PASSPORT_TEST_HOST__ = makeHost()
  const mod = await loadPlugin()
  assert.equal(mod.default.id, 'passport-voice')
  assert.equal(mod.default.defaultEnabled, false)
  assert.equal(typeof mod.default.register, 'function')
})

test('link writes a pin record for the focused local default chat', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host)
  const ok = await controller.linkCurrent()
  assert.equal(ok, true)
  const record = JSON.parse(files.get('target.json'))
  assert.deepEqual(record, { version: 1, profile: 'default', pinned: 'sess-abc' })
  assert.equal(controller.state.linked, true)
})

test('link refuses when no eligible focus', async () => {
  const host = makeHost({ focused: null, profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host)
  assert.equal(await controller.linkCurrent(), false)
  assert.equal(files.has('target.json'), false)
})

test('link rejects a remote profile focus', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'customer' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host)
  assert.equal(await controller.linkCurrent(), false)
  assert.equal(files.has('target.json'), false)
})

test('unlink clears the pin', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host)
  await controller.linkCurrent()
  assert.equal(files.has('target.json'), true)
  assert.equal(await controller.unlink(), true)
  assert.equal(files.has('target.json'), false)
  assert.equal(controller.state.linked, false)
})

test('focus publish writes focus.json and never touches the pin', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host, { now: () => 1000 })
  await controller.linkCurrent()
  const pinBefore = files.get('target.json')
  await controller.refreshFocus()
  assert.equal(files.get('target.json'), pinBefore)
  const focus = JSON.parse(files.get('focus.json'))
  assert.equal(focus.focused, 'sess-abc')
  assert.equal(focus.heartbeat, 1000)
})

test('focus switch republishes the new stored id', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host, { now: () => 2000 })
  await controller.refreshFocus()
  assert.equal(JSON.parse(files.get('focus.json')).focused, 'sess-abc')
  host.state.focusedStoredSessionId.set('sess-xyz')
  await controller.refreshFocus()
  assert.equal(JSON.parse(files.get('focus.json')).focused, 'sess-xyz')
})

test('noneligible focus clears focus.json', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host, { now: () => 3000 })
  await controller.refreshFocus()
  assert.equal(files.has('focus.json'), true)
  host.state.focusedSessionProfile.set('customer')
  host.state.focusedSessionOwner.set({ connectionId: 'local', profile: 'customer' })
  await controller.refreshFocus()
  assert.equal(files.has('focus.json'), false)
})

test('link rejects a focused chat on a remote connection', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  host.state.focusedSessionOwner.set({ connectionId: 'remote-1', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host)
  assert.equal(await controller.linkCurrent(), false)
  assert.equal(files.has('target.json'), false)
})

test('first noneligible refresh clears a stale focus record', async () => {
  const host = makeHost({ focused: null, profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  files.set(
    'focus.json',
    JSON.stringify({
      version: 1,
      profile: 'default',
      focused: 'sess-old',
      heartbeat: Date.now()
    })
  )
  const controller = new mod.PassportVoiceController(ctx, host)
  await controller.refreshFocus()
  assert.equal(files.has('focus.json'), false)
})

test('dispose clears focus.json', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx, files } = makeCtx()
  const controller = new mod.PassportVoiceController(ctx, host, { now: () => 4000 })
  await controller.refreshFocus()
  assert.equal(files.has('focus.json'), true)
  await controller.dispose()
  assert.equal(files.has('focus.json'), false)
})

test('writes are serialized through one chain', async () => {
  const host = makeHost({ focused: 'sess-abc', profile: 'default' })
  globalThis.__PASSPORT_TEST_HOST__ = host
  const mod = await loadPlugin()
  const { ctx } = makeCtx()
  let active = 0
  let maxActive = 0
  const origWrite = ctx.files.writeText
  ctx.files.writeText = async (...args) => {
    active += 1
    maxActive = Math.max(maxActive, active)
    await new Promise((r) => setTimeout(r, 5))
    active -= 1
    return origWrite(...args)
  }
  const controller = new mod.PassportVoiceController(ctx, host, { now: () => 5000 })
  await Promise.all([
    controller.linkCurrent(),
    controller.refreshFocus(),
    controller.refreshFocus()
  ])
  assert.equal(maxActive, 1)
})

test('validate helpers reject malformed records', async () => {
  globalThis.__PASSPORT_TEST_HOST__ = makeHost()
  const mod = await loadPlugin()
  assert.equal(mod.validatePinRecord(null), null)
  assert.equal(mod.validatePinRecord({ version: 2, profile: 'default', pinned: 'x' }), null)
  assert.equal(mod.validatePinRecord({ version: 1, profile: 'customer', pinned: 'x' }), null)
  assert.equal(mod.validatePinRecord({ version: 1, profile: 'default', pinned: '' }), null)
  assert.equal(mod.validatePinRecord({ version: 1, profile: 'default', pinned: 'x' }), 'x')
  assert.equal(mod.isEligibleRoute({ profile: 'default', mode: 'local' }), true)
  assert.equal(mod.isEligibleRoute({ profile: 'default', targetProfile: 'remote' }), false)
  assert.equal(mod.isEligibleRoute({ profile: 'customer' }), false)
})

test('isFreshFocus bounds age and future skew', async () => {
  globalThis.__PASSPORT_TEST_HOST__ = makeHost()
  const mod = await loadPlugin()
  const now = 100000
  const fresh = { version: 1, profile: 'default', focused: 's', heartbeat: now }
  assert.equal(mod.isFreshFocus(fresh, now), true)
  assert.equal(mod.isFreshFocus({ ...fresh, heartbeat: now - mod.FOCUS_MAX_AGE_MS - 1 }, now), false)
  assert.equal(mod.isFreshFocus({ ...fresh, heartbeat: now + mod.FOCUS_MAX_SKEW_MS + 1 }, now), false)
  assert.equal(mod.isFreshFocus({ ...fresh, heartbeat: 'x' }, now), false)
})
