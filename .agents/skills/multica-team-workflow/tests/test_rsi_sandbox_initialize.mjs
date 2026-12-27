import test from 'node:test'
import assert from 'node:assert/strict'
import { sandboxReloadInitializer } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:4322'
const proxy = 'http://localhost:4323'
const sandboxId = 'sb_' + 'a'.repeat(32)
const pack = 'playtest_' + sandboxId
const playUrl = proxy + '/scripts/' + pack
const path = '/api/game/new?packId='
const url = proxy + path + pack

function request({ target = url, frame = playUrl, parent = null, method = 'POST',
  body = '{"confirm":false}', type = 'application/json' } = {}) {
  return {
    url: () => target, method: () => method, postData: () => body,
    frame: () => ({ url: () => frame, parentFrame: () => parent }),
    headers: () => ({
      origin: proxy, 'content-type': type, authorization: 'browser value',
      cookie: 'browser cookie', 'x-doki-content-language': 'en',
      'x-doki-sandbox-llm-key': 'browser value',
    }),
  }
}

test('managed preview initializes via its own sandbox PAT and returns the real JSON', async () => {
  const payload = { save: { hasSave: true }, entry: { packId: pack, saveSlot: 1 } }
  const evidence = []
  let calls = 0
  const initialize = sandboxReloadInitializer({
    origin, playUrl, sandboxId, token: 'private-pat', live: () => true, report: event => evidence.push(event),
    transport: async (target, options) => {
      calls++
      assert.equal(target, origin + path + pack)
      assert.equal(options.method, 'POST')
      assert.equal(options.redirect, 'manual')
      assert.deepEqual(options.headers, {
        Authorization: 'Bearer private-pat', Origin: origin, 'Content-Type': 'application/json',
        'Sec-Fetch-Site': 'same-origin', 'X-Doki-Content-Language': 'en',
      })
      assert.deepEqual(JSON.parse(options.body), { confirm: false, includeBootstrap: true })
      return Response.json(payload, { headers: { 'Set-Cookie': 'upstream cookie' } })
    },
  })
  const result = await initialize(request({ target: url + '&saveSlot=1', body: '{"confirm":false,"includeBootstrap":true}' }))
  assert.equal(calls, 1)
  assert.deepEqual(result, { status: 200, contentType: 'application/json', body: Buffer.from(JSON.stringify(payload)) })
  assert.deepEqual(evidence, [{ phase: 'preview-initialize', method: 'POST', route: '/api/game/new', status: 200 }])
})

test('preview writes require the current top-level player and exact route, pack, slot and JSON shape', async () => {
  let live = true
  const options = {
    origin, playUrl, sandboxId, token: 'private-pat', live: () => live, report() {},
    transport: () => assert.fail('Out-of-scope request reached upstream'),
  }
  const initialize = sandboxReloadInitializer(options)
  assert.throws(() => sandboxReloadInitializer({ ...options, origin: 'https://example.com' }))
  assert.throws(() => sandboxReloadInitializer({ ...options, playUrl: proxy + '/scripts/business' }))
  assert.equal(await initialize(request({ frame: proxy + '/' })), undefined)
  assert.equal(await initialize(request({ parent: {} })), undefined)
  for (const invalid of [
    { target: proxy + path + 'business' }, { target: proxy + path + 'playtest_sb_' + 'b'.repeat(32) },
    { target: url + '&packId=' + pack }, { target: url + '&saveSlot=2' }, { target: url + '#fragment' },
    { target: origin + path + pack }, { target: proxy + '/api/auth/cli/device/start' },
    { target: proxy + '/api/game/runtime-incidents?packId=' + pack },
    { target: proxy + '/api/director/turn?packId=' + pack }, { method: 'PUT' }, { type: 'text/plain' },
    { body: '{"packId":"business"}' }, { body: '{"levelMode":"platform"}' }, { body: '[]' },
    { body: '{"confirm":' }, { body: ' '.repeat(1025) },
  ]) {
    await assert.rejects(initialize(request(invalid)))
  }
  live = false
  await assert.rejects(initialize(request()))
})

test('preview initialization refuses upstream redirects', async () => {
  const initialize = sandboxReloadInitializer({
    origin, playUrl, sandboxId, token: 'private-pat', live: () => true, report() {},
    transport: async () => Response.redirect('https://example.com'),
  })
  await assert.rejects(initialize(request()), /response refused/)
})

