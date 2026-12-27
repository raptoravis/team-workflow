import assert from 'node:assert/strict'
import test from 'node:test'
import { sandboxReloadSession } from '../scripts/doki_qa.mjs'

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


test('preview assertion remains the original error after verified resource cleanup', async () => {
  const client = accountClient()
  const origin = 'http://127.0.0.1:4322'
  const assertion = new assert.AssertionError({ message: 'updated preview' })
  const session = sandboxReloadSession({
    origin, client, owner: 7, live: () => true, owned: () => true,
    verify: async () => {},
    stageCli: () => ({ entry: 'synthetic-cli', close() {} }),
    startWorker(_origin, _token, _entry, _dir, report) {
      report({ method: 'POST', status: 201, sandboxId })
      return {
        ready: Promise.resolve(origin),
        async close() {
          report({ phase: 'proxy-closed' })
          report({ method: 'DELETE', status: 204, sandboxId })
          report({ phase: 'worker-stopped' })
        },
      }
    },
  })
  try {
    await assert.rejects(session.run('.', async () => { throw assertion }), error => error === assertion)
  } finally {
    await session.close()
  }
  assert.deepEqual(session.evidence().filter(row => row.phase !== 'account-http' || row.method === 'DELETE').slice(-6), [
    { phase: 'proxy-closed' },
    { phase: 'sandbox-http', method: 'DELETE', route: sessions + '/:id', status: 204 },
    { phase: 'worker-stopped' },
    { phase: 'account-http', method: 'DELETE', route: tokens + '/:id', status: 204 },
    { phase: 'token-revoked', method: 'GET', route: tokens, status: 200 },
    { phase: 'context-disposed' },
  ])
  assert.equal(JSON.stringify(session.evidence()).includes(sandboxId), false)
})
