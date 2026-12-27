import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import test from 'node:test'
import { sandboxReloadFetch, sandboxReloadInitializer } from '../scripts/doki_qa.mjs'

test('preview initialization and sandbox cleanup distinguish real upstream connection failures', async t => {
  const events = []
  const sandboxId = 'sb_' + 'a'.repeat(32)
  const packId = 'playtest_' + sandboxId
  const sessions = '/api/authoring/v1/sandbox/sessions'
  const route = '/api/game/new'
  const query = '?packId=' + packId
  const proxy = 'http://localhost:4323'
  const playUrl = proxy + '/scripts/' + packId
  const token = 'sentinel-not-for-evidence'
  const server = createServer(async (req, res) => {
    res.setHeader('Connection', 'close')
    const chunks = []
    for await (const chunk of req) chunks.push(chunk)
    if (req.headers.authorization !== 'Bearer ' + token || req.headers.cookie) {
      return res.writeHead(403).end()
    }
    if (req.url === sessions && req.method === 'POST') {
      return res.writeHead(201, { 'Content-Type': 'application/json' })
        .end(JSON.stringify({ sandboxId, playtestPackId: packId, mode: 'rules' }))
    }
    assert.equal(req.url, route + query)
    assert.equal(req.method, 'POST')
    assert.equal(req.headers.origin, origin)
    assert.equal(req.headers['sec-fetch-site'], 'same-origin')
    assert.deepEqual(JSON.parse(Buffer.concat(chunks)), { confirm: false, includeBootstrap: true })
    res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"save":{"hasSave":true}}')
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  t.after(() => new Promise(resolve => server.close(resolve)))
  const origin = 'http://127.0.0.1:' + server.address().port
  const settings = { origin, token, live: () => true, report: event => events.push(event) }
  const initialize = sandboxReloadInitializer({ ...settings, playUrl, sandboxId })
  const scopedFetch = sandboxReloadFetch({ ...settings, transport: fetch })
  const form = new FormData()
  form.set('mode', 'rules')
  assert.equal((await scopedFetch(origin + sessions, { method: 'POST', body: form })).status, 201)
  const request = (frameUrl, body) => ({
    frame: () => ({ url: () => frameUrl, parentFrame: () => null }),
    url: () => proxy + route + query,
    method: () => 'POST',
    headers: () => ({ 'content-type': 'application/json', origin: proxy, cookie: token }),
    postData: () => body,
  })
  const body = '{"confirm":false,"includeBootstrap":true}'
  assert.equal(await initialize(request(proxy + '/', body)), undefined)
  await assert.rejects(initialize(request(playUrl, JSON.stringify({ secret: token }))), /Invalid QA preview/)
  assert.deepEqual(JSON.parse((await initialize(request(playUrl, body))).body), { save: { hasSave: true } })

  await new Promise(resolve => {
    server.close(resolve)
    server.closeAllConnections()
  })
  await assert.rejects(initialize(request(playUrl, body)), /initialization unavailable/)
  await assert.rejects(scopedFetch(origin + sessions + '/' + sandboxId, { method: 'DELETE' }), /transport failed/)
  assert.deepEqual(events.slice(1).map(({ phase, reason, code }) => [phase, reason, code]), [
    ['preview-binding-rejected', 'top-frame', 'FRAME_MISMATCH'],
    ['preview-body-rejected', 'body-protocol', 'INVALID_BODY'],
    ['preview-initialize', undefined, undefined],
    ['preview-upstream-transport', 'connection-refused', 'ECONNREFUSED'],
    ['sandbox-write-transport', 'connection-refused', 'ECONNREFUSED'],
  ])
  assert.equal(JSON.stringify(events).includes(token), false)
})
