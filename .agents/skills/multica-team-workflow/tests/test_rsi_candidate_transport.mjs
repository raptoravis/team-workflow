import test from 'node:test'
import assert from 'node:assert/strict'
import { attachFrontend, candidateHeaders, openWorks, permittedApi, playOriginal, returnToEditor } from '../scripts/doki_candidate.mjs'
import { fixtureMutationAllowed } from '../scripts/doki_fixture_qa.mjs'

test('QA reads keep only request representation headers', () => {
  const safe = { accept: 'application/json', 'x-doki-content-language': 'en' }
  assert.deepEqual(candidateHeaders({ ...safe, authorization: 'omit', cookie: 'omit',
    origin: 'omit', 'x-user': 'omit', referer: 'omit', host: 'omit' }), safe)
})
test('candidate navigation retries only a cold GET and distinguishes a missing card', async () => {
  let visits = 0
  const page = {
    goto: async (url, opts) => {
      assert.equal(url, 'http://127.0.0.1:8123/create/works')
      assert.equal(opts.waitUntil, 'domcontentloaded')
      if (!visits++) throw Object.assign(Error(), { name: 'TimeoutError' })
      return { ok: () => true }
    },
    url: () => 'http://127.0.0.1:8123/create/works',
    getByText: title => ({ first: () => ({ waitFor: async () => { assert.equal(title, 'original') } }) }),
  }
  await openWorks(page, 'http://127.0.0.1:8123', 'original')
  assert.equal(visits, 2)
  await assert.rejects(openWorks(page, 'http://127.0.0.1:8123', 'missing'), /draft not visible/)
  assert.equal(visits, 3)
  await assert.rejects(openWorks({ ...page, goto: async () => ({ ok: () => false }) },
    'http://127.0.0.1:8123', 'original'), /document failed/)
})

test('clicks the accessible Play button once and refuses an unrelated destination', async () => {
  const origin = 'http://127.0.0.1:8123'
  const destination = origin + '/create/playtest/v1?packId=original'
  let clicks = 0
  const button = { count: async () => 1, click: async () => { clicks++ } }
  const card = { getByRole: (role, options) => {
    assert.equal(role, 'button')
    assert.equal(options.name, 'Play Draft')
    return button
  }, locator: () => ({ count: async () => 0 }) }
  const page = { waitForURL: async matches => {
    assert.ok(matches(new URL(destination)))
    assert.ok(!matches(new URL(destination + '&packId=other')))
    assert.ok(!matches(new URL(destination.replace('original', 'other'))))
  } }
  await playOriginal(page, card, origin, 'original', 'Draft', 'v1')
  assert.equal(clicks, 1)
})

test('candidate API stays scoped to the reviewed pack without creation, replacement or billing', () => {
  const allow = (url, method = 'GET', body) => permittedApi(new URL(url, 'http://127.0.0.1:7000'), method, 'draft', 'v1', body)
  assert.ok(allow('/api/auth/me'))
  assert.ok(allow('/api/game/playtest-content?packId=playtest_v1'))
  assert.ok(!allow('/api/game/playtest-content?packId=playtest_v2'))
  assert.ok(!allow('/api/game/playtest-content?packId=draft'))
  assert.ok(allow('/api/game/new?packId=playtest_v1', 'POST', { confirm: false, includeBootstrap: true }))
  assert.ok(allow('/api/game/new?packId=playtest_v1', 'POST', { confirm: false, avatarId: 'avatar' }))
  assert.ok(!allow('/api/game/new?packId=playtest_v1', 'POST', { confirm: false, replace: true }))
  assert.ok(!allow('/api/game/new?packId=playtest_v1', 'POST', { confirm: true, includeBootstrap: true }))
  assert.ok(!allow('/api/game/save?packId=draft', 'DELETE'))
  assert.ok(!allow('/api/creator/packs/stream', 'POST'))
  assert.ok(!allow('/api/creator/packs/other/deck-preview'))
  assert.ok(!allow('/api/billing/checkout', 'POST'))
  assert.ok(!allow('/api/game/bootstrap?packId=draft&packId=other'))
})

test('the read-only bridge explicitly refuses the bound playtest journal without a backend request', async () => {
  const origin = 'http://127.0.0.1:7560'
  const handlers = {}
  const page = { on: (name, handler) => { handlers[name] = handler }, setDefaultTimeout: () => {} }
  const context = { newPage: async () => page, route: async (_, handler) => { handlers.request = handler } }
  let forwarded = 0
  const qa = await attachFrontend({ newContext: async () => context }, { fetch() { forwarded++ } }, {},
    'http://127.0.0.1:7559', { origin, tree: 'a'.repeat(40) }, 'mine', 'v1', async () => {}, 1)
  const send = (path, method = 'POST') => handlers.request({
    request: () => ({ url: () => origin + path, method: () => method, postDataJSON: () => ({}) }),
    fulfill: result => result, abort: reason => reason,
  })
  const result = await send('/api/game/journal?packId=playtest_v1')
  assert.equal(result.status, 403)
  assert.equal(result.headers['X-MTW-QA-Policy'], 'read-only')
  assert.deepEqual(JSON.parse(result.body), { detail: { code: 'mtw_qa_journal_denied' } })
  for (const path of ['journal?packId=playtest_other', 'journal?packId=playtest_v1&packId=other',
    'save?packId=playtest_v1', 'journal', 'action?packId=playtest_v1']) {
    assert.equal(await send('/api/game/' + path), 'blockedbyclient')
  }
  assert.equal(await send('/api/game/journal?packId=playtest_v1', 'DELETE'), 'blockedbyclient')
  assert.equal(forwarded, 0)
  await assert.rejects(qa.check(), /evidence incomplete/)
  for (const kind of ['image', 'video']) handlers.response({
    url: () => origin + '/ui/playtest-media', request: () => ({ method: () => 'GET' }),
    ok: () => true, headers: () => ({ 'content-type': kind + '/test' }),
  })
  assert.equal((await qa.check()).journalDenied, 1)
})

test('uses the actual toolbar menu and returns only to the bound editor', async () => {
  const origin = 'http://127.0.0.1:7360'
  const actions = []
  let open = false, interactive = false, overlay = '', listening = false, atEditor = false
  const menu = { isVisible: async () => true, evaluate: async () => open,
    locator: s => ({ press: async key => { assert.equal(key, 'Enter'); actions.push(s); open = true } }),
    getByRole: role => ({ waitFor: async () => {}, getAttribute: async () => '/create/deck/mine',
      click: async opts => {
        assert.ok(listening)
        assert.deepEqual(opts, { noWaitAfter: true, timeout: 20000 })
        actions.push(role)
        atEditor = true
      } }) }
  const mask = name => ({
    isVisible: async () => overlay === name, getByTestId: () => ({ isVisible: async () => false }),
    getByRole: () => ({ first: () => ({ isVisible: async () => false }) }),
    waitFor: async opts => {
      assert.equal(opts.state, 'hidden')
      overlay = name === 'frame' ? 'panel' : ''
      interactive = !overlay
    },
  })
  const page = {
    getByTestId: id => ({
      isVisible: async () => false,
      waitFor: async opts => { assert.equal(opts.state, id === 'world-layout' ? 'visible' : 'hidden') },
    }),
    locator: selector => ({ first: () => mask(selector.includes('conversation-frame') ? 'frame' : 'panel') }),
    waitForTimeout: async () => { overlay = 'frame' },
    keyboard: { press: async key => actions.push(key) },
    url: () => origin + (atEditor ? '/create/deck/mine' : '/create/playtest/v1?packId=mine'),
    getByRole: role => {
      if (role === 'button') return {}
      if (role === 'navigation') return { filter: () => ({ first: () => ({ waitFor: async () => assert.ok(atEditor) }) }) }
      assert.equal(role, 'complementary'); return {
      locator: s => { assert.equal(s, 'details'); return menu }, evaluate: async () => interactive,
    } },
    waitForURL: async (f, opts) => {
      assert.equal(opts.waitUntil, 'commit')
      assert.ok(opts.timeout >= 120000)
      listening = true
      assert.ok(f(new URL(origin + '/create/deck/mine')))
      assert.ok(!f(new URL(origin + '/create/deck/other')))
    },
  }
  await returnToEditor(page, origin, 'mine', 'v1')
  await assert.rejects(returnToEditor(page, origin, 'other', 'v1'), /original/)
  page.url = () => origin + '/create/playtest/v1?packId=mine&packId=other'
  await assert.rejects(returnToEditor(page, origin, 'mine', 'v1'), /original/)
  page.url = () => origin + '/create/playtest/v1?packId=mine'
  assert.deepEqual(actions, ['Escape', 'Escape', 'summary', 'link'])
  open = false
  atEditor = false
  menu.getByRole = () => ({waitFor: async () => {}, getAttribute: async () => '/create/deck/wrong'})
  await assert.rejects(returnToEditor(page, origin, 'mine', 'v1'), /return-link/)
  assert.deepEqual(actions, ['Escape', 'Escape', 'summary', 'link', 'summary'])
})

test('public fixture API cannot issue a direct save deletion', () => {
  assert.equal(fixtureMutationAllowed('/api/game/save', 'DELETE', 'synthetic'), false)
  assert.equal(fixtureMutationAllowed('/api/billing/checkout', 'POST', 'synthetic'), false)
})
