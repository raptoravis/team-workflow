import assert from 'node:assert/strict'
import test from 'node:test'
import { sandboxReloadSession } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:4322'
const selector = 'a'.repeat(32)
const cookie = { name: '__Secure-doki-test', value: 'synthetic-session',
  secure: true, domain: '127.0.0.1', path: '/' }
const devicePath = '/api/auth/cli/device/'
const tokensPath = '/api/auth/tokens'
const userCode = 'DK-ABCDEF'
const deviceCode = 'dkd_' + 'd'.repeat(32)
const tokenId = 'tok_' + 'e'.repeat(24)
const accessToken = 'doki_pat_' + 't'.repeat(32)
const tokenPrefix = accessToken.slice(0, 16)
const scopes = ['authoring:sandbox']

for (const [name, cookies, sessionSelector, allowed] of [
  ['matching cookie and selector', [cookie], selector, true],
  ['missing cookie', [], selector, false],
  ['missing selector', [cookie], undefined, false],
  ['wrong selector', [cookie], 'b'.repeat(32), false],
]) {
  test('sandbox reload account API with ' + name, async () => {
    const requests = []
    let clientName, revokedAt
    const respond = (status, body) => ({ status: () => status, json: async () => body })
    const session = sandboxReloadSession({
      origin, sessionSelector, owner: 7, live: () => true, owned: () => true,
      verify: async () => {},
      client: {
        async storageState() { return { cookies } },
        async fetch(url, { headers, data }) {
          const path = url.slice(origin.length)
          requests.push(path)
          if (path === devicePath + 'start') {
            clientName = data.clientName
            return respond(200, { userCode, deviceCode, scopes })
          }
          if (headers.Cookie !== cookie.name + '=' + cookie.value ||
              headers.Authorization !== 'DokiSession ' + selector) return respond(401)
          if (path === devicePath + 'status?code=' + userCode) {
            return respond(200, { clientName, userCode, scopes, status: 'pending', membershipEligible: true })
          }
          if (path === devicePath + 'approve') {
            return respond(200, { ok: true, userCode, tokenId, scopes, tokenPrefix })
          }
          if (path === devicePath + 'poll') {
            return respond(200, { status: 'approved', user: { id: '7' }, accessToken, tokenPrefix, scopes })
          }
          if (path === tokensPath) {
            return respond(200, { tokens: [{ name: clientName, id: tokenId, revokedAt }] })
          }
          assert.equal(path, tokensPath + '/' + tokenId)
          revokedAt = 'revoked'
          return respond(204)
        },
        async dispose() {},
      },
      stageCli: () => ({ entry: 'synthetic', close() {} }),
      startWorker: () => ({
        ready: Promise.resolve(origin),
        async close() {},
      }),
    })
    try {
      if (allowed) {
        let exercised = false
        await session.run('.', () => { exercised = true })
        assert.equal(exercised, true)
        assert.equal(revokedAt, 'revoked')
      } else {
        await assert.rejects(session.run('.', assert.fail), /Local QA sandbox API HTTP 401/)
        assert.deepEqual(requests, [devicePath + 'start', devicePath + 'status?code=' + userCode])
      }
    } finally {
      await session.close()
    }
  })
}
