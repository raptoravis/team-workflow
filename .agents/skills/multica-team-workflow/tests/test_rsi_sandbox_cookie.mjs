import assert from 'node:assert/strict'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { sandboxReloadSession } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:4322'
const device = '/api/auth/cli/device/'
const tokens = '/api/auth/tokens'
const userCode = 'DK-ABCDEF'
const deviceCode = 'dkd_' + 'd'.repeat(32)
const token = 'doki_pat_' + 't'.repeat(32)
const tokenId = 'tok_' + 'e'.repeat(24)
const scope = ['authoring:sandbox']
const selector = 'a'.repeat(32)
const cookies = [
  { name: '__Secure-doki-test', value: 'synthetic-session', secure: true, domain: '127.0.0.1', path: '/' },
  { name: 'dokiworlds_pass', value: 'synthetic-gate', domain: '127.0.0.1', path: '/' },
]

function fixture({ lostApproval = false, redirect = false, workerOptions = {} } = {}) {
  const managedOrigin = workerOptions.origin ?? origin
  const events = []
  let name, approved, revokedAt
  let connected = true
  const client = {
    async storageState() { return { cookies } },
    async fetch(url, options) {
      assert.equal(events.includes('dispose'), false)
      assert.equal(new URL(url).origin, managedOrigin)
      assert.equal(options.maxRedirects, 0)
      assert.equal(options.headers.Authorization, 'DokiSession ' + selector)
      const path = url.slice(managedOrigin.length)
      events.push(options.method + ' ' + path)
      const response = (status, data) => ({ status: () => status, json: async () => data })
      if (options.headers.Cookie !== '__Secure-doki-test=synthetic-session; dokiworlds_pass=synthetic-gate') {
        return response(401)
      }
      if (redirect) return response(302)
      if (path === device + 'start') {
        name = options.data.clientName
        return response(200, { userCode, deviceCode, scopes: scope })
      }
      if (path === device + 'status?code=' + userCode) {
        return response(200, { userCode, clientName: name, status: 'pending', membershipEligible: true, scopes: scope })
      }
      if (path === device + 'approve') {
        approved = true
        if (lostApproval) throw Error('Connection lost')
        return response(200, { ok: true, userCode, tokenId, tokenPrefix: token.slice(0, 16), scopes: scope })
      }
      if (path === device + 'poll') {
        return response(200, { status: 'approved', user: { id: '7' }, accessToken: token,
          tokenPrefix: token.slice(0, 16), scopes: scope })
      }
      if (path === tokens) return response(200, { tokens: approved ? [{ name, id: tokenId, revokedAt }] : [] })
      assert.equal(path, tokens + '/' + tokenId)
      assert.equal(options.method, 'DELETE')
      revokedAt = 'revoked'
      return response(204)
    },
    async dispose() { events.push('dispose') },
  }
  const session = sandboxReloadSession({
    origin, client, owner: 7, sessionSelector: selector, live: () => connected, owned: () => true, verify: async () => {},
    stageCli: () => ({ entry: 'synthetic', close: () => events.push('unstage') }),
    startWorker: (_origin, _token, _entry, _dir, report) => ({
      ready: Promise.resolve('http://127.0.0.1:4323'),
      async close() {
        events.push('stop worker')
        report({ method: 'DELETE', status: 204 })
      },
    }),
    ...workerOptions,
  })
  return { session, events, disconnect: () => { connected = false } }
}

function assertCleanup(events) {
  assert.deepEqual(events.slice(-5), [
    'GET ' + tokens, 'DELETE ' + tokens + '/' + tokenId, 'GET ' + tokens, 'unstage', 'dispose',
  ])
}

test('cookie and selector session exercises the sandbox and revokes before private context disposal', async () => {
  const { session, events } = fixture()
  const history = await session.run('.', ({ playUrl }) => assert.equal(playUrl, 'http://127.0.0.1:4323'))
  assert.equal(history[0].status, 204)
  await Promise.all([session.close(), session.close()])
  assertCleanup(events)
  await assert.rejects(session.run('.', assert.fail), /unavailable/)
})

test('browser disconnect during exercise stops the worker and revokes before disposal', async () => {
  const { session, events, disconnect } = fixture()
  let started
  const entered = new Promise(resolve => { started = resolve })
  const run = session.run('.', () => {
    started()
    return new Promise(() => {})
  })
  const failed = assert.rejects(run, /closed before exercise completed/)
  await entered
  disconnect()
  await Promise.all([session.close(), session.close(), failed])
  assert.ok(events.indexOf('stop worker') < events.indexOf('DELETE ' + tokens + '/' + tokenId))
  assertCleanup(events)
})

test('lost approval response still triggers paired-session inventory cleanup before disposal', async () => {
  const { session, events } = fixture({ lostApproval: true })
  await assert.rejects(session.run('.', assert.fail), /Local QA sandbox API unavailable/)
  await session.close()
  assertCleanup(events)
})

test('device API rejects redirects without proceeding to the next step', async () => {
  const { session, events } = fixture({ redirect: true })
  await assert.rejects(session.run('.', assert.fail), /HTTP 302/)
  await session.close()
  assert.deepEqual(events, ['POST ' + device + 'start', 'unstage', 'dispose'])
})


test('worker deletes a known sandbox when CLI startup throws before returning a controller', async t => {
  const sandboxId = 'sb_' + 'f'.repeat(32)
  const sessions = '/api/authoring/v1/sandbox/sessions'
  const requests = []
  const server = createServer((req, res) => {
    requests.push([req.method, req.url, req.headers.authorization])
    req.resume()
    if (req.method === 'POST' && req.url === sessions) {
      res.writeHead(201, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify({ sandboxId, playtestPackId: 'playtest_' + sandboxId, mode: 'rules' }))
    } else {
      res.writeHead(req.method === 'DELETE' && req.url === sessions + '/' + sandboxId ? 204 : 404).end()
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  t.after(() => new Promise(resolve => server.close(resolve)))
  const root = mkdtempSync(join(tmpdir(), 'mtw-cookie-worker-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const entry = join(root, 'commands.mjs')
  writeFileSync(entry, `export async function cmdPlay(options) {
    const body = new FormData()
    body.set('mode', 'rules')
    await fetch(options['api-url'] + '${sessions}', { method: 'POST', body })
    throw Error('Synthetic startup failure')
  }`)
  const { session, events } = fixture({ workerOptions: {
    origin: 'http://127.0.0.1:' + server.address().port,
    stageCli: () => ({ entry, close: () => events.push('unstage') }),
    startWorker: undefined,
  } })
  try {
    await assert.rejects(session.run('.', assert.fail), /QA CLI play failed/)
  } finally {
    await session.close()
  }
  assert.deepEqual(requests, [
    ['POST', sessions, 'Bearer ' + token],
    ['DELETE', sessions + '/' + sandboxId, 'Bearer ' + token],
  ])
  assertCleanup(events)
})
