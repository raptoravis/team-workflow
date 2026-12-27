import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import test from 'node:test'
import { sandboxRuntimeEvidence } from '../scripts/doki_qa.mjs'

const frontend = 'http://127.0.0.1:4321'
const proxy = 'http://127.0.0.1:4322'
const pack = 'playtest_sb_syntheticPrivatePack'
const playUrl = proxy + '/scripts/' + pack
const chunk = '/_next/static/chunks/app/%5Blocale%5D/(player)/%40modal/page.js'

function fixture() {
  const page = new EventEmitter()
  const main = {}
  page.mainFrame = () => main
  let bound
  const evidence = sandboxRuntimeEvidence(page, frontend, () => bound)
  return {
    page, evidence, bind: () => { bound = playUrl },
    navigate: (url, frame = main) =>
      page.emit('request', { url: () => url, frame: () => frame, isNavigationRequest: () => true }),
    response: (url, status) => page.emit('response', { url: () => url, status: () => status }),
    fail: (url, errorText) => page.emit('requestfailed', { url: () => url, failure: () => ({ errorText }) }),
    log: (url, body) => page.emit('console', {
      type: () => 'error', location: () => ({ url, lineNumber: 12 }), text: () => body,
    }),
    socket: (url, message) => {
      const socket = Object.assign(new EventEmitter(), { url: () => url })
      page.emit('websocket', socket)
      socket.emit('socketerror', message)
    },
  }
}

test('preserves preview request order, entry 404s, source paths and socket failures', () => {
  const qa = fixture()
  qa.bind()
  qa.navigate(playUrl, {})
  qa.navigate(playUrl)
  const entry = proxy + '/api/game/playtest-entry?packId=' + pack
  qa.response(entry, 404)
  qa.response(proxy + '/api/game/new?packId=' + pack, 200)
  qa.fail(frontend + chunk + '?secret=value#token', 'net::ERR_CONNECTION_RESET')
  const hmr = proxy.replace('http:', 'ws:') + '/_next/webpack-hmr?secret=value'
  qa.log(proxy + chunk + '#secret', "WebSocket connection to '" + hmr + "' failed: net::ERR_FAILED")
  qa.socket(hmr, 'Handshake failed')
  qa.navigate(playUrl)
  qa.response(entry, 200)

  const { events, dropped } = qa.evidence()
  assert.equal(dropped, 0)
  assert.deepEqual(events.map(row => [row.event, row.previewNavigation]), [
    ['navigation', 1], ['response', 1], ['response', 1], ['requestfailed', 1],
    ['console', 1], ['websocket-error', 1], ['navigation', 2], ['response', 2],
  ])
  assert.deepEqual(events[1], {
    event: 'response', previewNavigation: 1, origin: 'preview', category: 'game-api',
    path: '/api/game/playtest-entry', sandbox: 'current', status: 404,
  })
  assert.equal(events[2].status, 200)
  assert.equal(events[3].path, chunk)
  assert.equal(events[3].code, 'net::ERR_CONNECTION_RESET')
  assert.deepEqual(events[4].location, { origin: 'preview', category: 'next-static', path: chunk, line: 12 })
  assert.equal(events[4].resource.path, '/_next/webpack-hmr')
  assert.equal(events[4].code, 'net::ERR_FAILED')
  assert.equal(events[5].path, '/_next/webpack-hmr')
  assert.equal(events[7].status, 200)
  events[4].location.path = '/changed'
  assert.equal(qa.evidence().events[4].location.path, chunk)
})

test('keeps unknown errors visible and limits disclosure to the bound origins and public paths', () => {
  const qa = fixture()
  const secret = 'privateMarker'
  qa.fail(proxy + chunk, 'net::ERR_FAILED') // Preview is not bound yet.
  qa.bind()
  qa.fail('http://127.0.0.1:4323' + chunk, 'net::ERR_CONNECTION_REFUSED ' + secret)
  qa.fail(proxy + '/api/devices/' + secret, 'net::ERR_PRIVATE_MARKER')
  qa.fail(proxy + '/_next/static/chunks/name%40example.com.js', 'net::ERR_ABORTED')
  qa.fail(proxy + '/_next/static/chunks/' + secret + '%2Fother.js', 'net::ERR_ABORTED')
  qa.response(frontend + '/api/game/playtest-entry?packId=' + secret, 404)
  qa.log('http://user:' + secret + '@127.0.0.1:4321' + chunk,
    'Failed to load resource: ' + frontend + '/favicon.ico?device=' + secret + ' net::ERR_FAILED')
  qa.socket('ws://127.0.0.1:4323/_next/webpack-hmr?' + secret, secret)
  qa.page.emit('pageerror', new Error(secret))

  const { events } = qa.evidence()
  assert.equal(events.length, 9)
  assert.deepEqual(events.slice(0, 2).map(row => row.origin), ['unscoped', 'unscoped'])
  assert.ok(events.slice(0, 5).every(row => row.path === undefined))
  assert.equal(events[2].code, undefined)
  assert.equal(events[5].sandbox, 'other')
  assert.equal(events[6].location.origin, 'unscoped')
  assert.equal(events[6].resource.path, '/favicon.ico')
  assert.equal(events[7].origin, 'unscoped')
  assert.equal(events[8].category, 'uncaught-exception')
  const output = JSON.stringify(events)
  for (const value of [secret, pack, '127.0.0.1', 'example.com', 'ERR_PRIVATE_MARKER', 'Failed to load resource']) {
    assert.ok(!output.includes(value), value)
  }
})

test('reports overflow instead of silently losing events', () => {
  const qa = fixture()
  for (let i = 0; i < 202; i++) qa.page.emit('pageerror', new Error('private'))
  assert.equal(qa.evidence().events.length, 200)
  assert.equal(qa.evidence().dropped, 2)
})

