import assert from 'node:assert/strict'
import test from 'node:test'
import { issueSandboxAccess } from '../scripts/doki_qa.mjs'

test('records unverified revocation when the grant stays active after DELETE', async () => {
  const scopes = ['authoring:sandbox']
  const userCode = 'DK-ABCDEF'
  const deviceCode = 'dkd_' + 'd'.repeat(32)
  const tokenId = 'tok_' + 'e'.repeat(24)
  const accessToken = 'doki_pat_' + 't'.repeat(32)
  const tokenPrefix = accessToken.slice(0, 16)
  const cleanupCalls = []
  const evidence = []
  let name
  const api = async (route, method, data) => {
    switch (route) {
      case '/api/auth/cli/device/start':
        name = data.clientName
        return { userCode, deviceCode, scopes }
      case '/api/auth/cli/device/status?code=' + userCode:
        return { userCode, clientName: name, status: 'pending', membershipEligible: true, scopes }
      case '/api/auth/cli/device/approve':
        return { ok: true, userCode, tokenId, tokenPrefix, scopes }
      case '/api/auth/cli/device/poll':
        return { status: 'approved', user: { id: '7' }, accessToken, tokenPrefix, scopes }
      case '/api/auth/tokens':
        cleanupCalls.push(method)
        return { tokens: [{ name, id: tokenId, revokedAt: null }] }
      case '/api/auth/tokens/' + tokenId:
        cleanupCalls.push(method)
        return
      default:
        assert.fail('Unexpected account route')
    }
  }

  let exercised = false
  const run = issueSandboxAccess(api, async () => {}, 7, async () => {
    exercised = true
  }, row => evidence.push(row))

  await assert.rejects(run, /revocation could not be verified/)
  assert.equal(exercised, true)
  assert.deepEqual(cleanupCalls, ['GET', 'DELETE', 'GET'])
  assert.deepEqual(evidence, [{ phase: 'token-revocation-unverified' }])
})
