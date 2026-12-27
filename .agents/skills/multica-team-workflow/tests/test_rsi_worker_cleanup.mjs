import assert from 'node:assert/strict'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { sandboxReloadFetch, sandboxReloadSession } from '../scripts/doki_qa.mjs'

const sessions = '/api/authoring/v1/sandbox/sessions'
const sandboxId = 'sb_' + 'f'.repeat(32)
const tokens = '/api/auth/tokens'
const tokenId = 'tok_' + 'e'.repeat(24)
const device = '/api/auth/cli/device/'
const userCode = 'DK-ABCDEF'
const deviceCode = 'dkd_' + 'd'.repeat(32)
const token = 'doki_pat_' + 't'.repeat(32)
const tokenPrefix = token.slice(0, 16)
const scopes = ['authoring:sandbox']

function accountClient() {
  let name, revokedAt
  return {
    async storageState() { return { cookies: [] } },
    async fetch(url, { data, method }) {
      const { pathname } = new URL(url)
      const response = (status, body) => ({ status: () => status, json: async () => body })
      switch (pathname) {
        case device + 'start':
          name = data.clientName
          return response(200, { userCode, deviceCode, scopes })
        case device + 'status':
          return response(200, { userCode, clientName: name, status: 'pending', membershipEligible: true, scopes })
        case device + 'approve':
          return response(200, { ok: true, userCode, tokenId, tokenPrefix, scopes })
        case device + 'poll':
          return response(200, { status: 'approved', user: { id: '7' }, accessToken: token, tokenPrefix, scopes })
        case tokens:
          return response(200, { tokens: [{ name, id: tokenId, revokedAt }] })
        case tokens + '/' + tokenId:
          assert.equal(method, 'DELETE')
          revokedAt = 'revoked'
          return response(204)
        default:
          assert.fail('Unexpected account API route')
      }
    },
    async dispose() {},
  }
}

for (const scenario of [
  { label: 'reaps a worker with a referenced timer after confirmed cleanup', status: 204, timer: true },
  { label: 'rejects a failed DELETE even though the proxy closed', status: 503 },
  { label: 'rejects a failed proxy cleanup even after DELETE 204', status: 204, proxyFails: true },
  { label: 'reports TTL when the creation response is lost', status: 204, loseCreate: true },
]) {
  test(scenario.label, { timeout: 8000 }, async t => {
    const requests = []
    const server = createServer((req, res) => {
      requests.push([req.method, req.url])
      req.resume()
      if (req.method === 'POST' && req.url === sessions) {
        if (scenario.loseCreate) return res.destroy()
        res.writeHead(201, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ sandboxId, playtestPackId: 'playtest_' + sandboxId, mode: 'rules' }))
      } else {
        res.writeHead(scenario.status).end()
      }
    })
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    t.after(() => new Promise(resolve => server.close(resolve)))
    const origin = 'http://127.0.0.1:' + server.address().port
    const root = mkdtempSync(join(tmpdir(), 'mtw-cleanup-worker-'))
    t.after(() => rmSync(root, { recursive: true, force: true }))
    const entry = join(root, 'commands.mjs')
    writeFileSync(entry, [
      "import { createServer } from 'node:http'",
      'export async function cmdPlay(options) {',
      '  const body = new FormData()',
      "  body.set('mode', 'rules')",
      "  const url = options['api-url'] + " + JSON.stringify(sessions),
      "  await fetch(url, { method: 'POST', body })",
      "  const proxy = createServer((_req, res) => res.end('preview'))",
      "  await new Promise(resolve => proxy.listen(0, '127.0.0.1', resolve))",
      "  const playUrl = 'http://127.0.0.1:' + proxy.address().port",
      '  return { playUrl, async cleanup() {',
      '    await new Promise(resolve => proxy.close(resolve))',
      scenario.timer ? '    setInterval(() => {}, 60_000)' : '',
      scenario.proxyFails ? "    throw Error('Synthetic proxy cleanup failure')" : '',
      '  } }',
      '}',
    ].join('\n'))
    const session = sandboxReloadSession({
      origin, client: accountClient(), owner: 7, live: () => true, owned: () => true,
      verify: async () => {}, stageCli: () => ({ entry, close() {} }),
    })
    let preview
    const run = session.run(root, async ({ playUrl }) => {
      preview = playUrl
      assert.equal(await (await fetch(playUrl)).text(), 'preview')
    })
    try {
      if (scenario.timer) {
        assert.equal((await run).at(-1).status, 204)
      } else {
        await assert.rejects(run, /QA sandbox cleanup could not be verified/)
      }
    } finally {
      await session.close()
    }
    if (preview) await assert.rejects(fetch(preview))
    assert.deepEqual(requests, [
      ['POST', sessions],
      ...(scenario.loseCreate ? [] : [['DELETE', sessions + '/' + sandboxId]]),
    ])
    const evidence = session.evidence()
    assert.equal(evidence.some(row => row.phase === 'worker-stopped'), !!scenario.timer)
    assert.equal(evidence.some(row => row.phase === 'proxy-closed'), !scenario.proxyFails && !scenario.loseCreate)
    assert.equal(evidence.some(row => row.phase === 'cleanup-unverified'), !!scenario.proxyFails || scenario.status !== 204)
    assert.equal(evidence.some(row => row.phase === 'sandbox-create-unconfirmed-ttl'), !!scenario.loseCreate)
    assert.deepEqual(evidence.filter(row => row.method === 'DELETE'), [
      ...(scenario.loseCreate ? [] : [{ phase: 'sandbox-http', method: 'DELETE', route: sessions + '/:id', status: scenario.status }]),
      { phase: 'account-http', method: 'DELETE', route: tokens + '/:id', status: 204 },
    ])
    assert.deepEqual(evidence.slice(-2).map(row => row.phase), ['token-revoked', 'context-disposed'])
    for (const value of [sandboxId, token, tokenId, deviceCode, userCode]) {
      assert.equal(JSON.stringify(evidence).includes(value), false)
    }
  })
}

test('preview rejects raw dot segments before URL normalization', async () => {
  const origin = 'http://127.0.0.1:4322'
  const request = sandboxReloadFetch({
    origin, live: () => true, transport: assert.fail,
  })
  for (const segment of ['.', '..', '%2e', '.%2E', '%2e%2e']) {
    await assert.rejects(request(origin + '/_next/static/' + segment + '/%5Blocale%5D/page.js', {
      method: 'GET', signal: new AbortController().signal,
    }), /origin/)
  }
})

