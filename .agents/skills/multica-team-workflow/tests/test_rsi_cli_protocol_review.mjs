import test from 'node:test'
import assert from 'node:assert/strict'
import { issueSandboxAccess } from '../scripts/doki_qa.mjs'

// Match backend/app/auth/routes.py list_user_tokens, including its object envelope.
test('QA CLI cleanup consumes the real token inventory response envelope', async () => {
  let name
  let revoked = false
  const token = 'doki_pat_' + 'c'.repeat(32)
  const id = 'tok_' + 'b'.repeat(24)
  const scopes = ['authoring:sandbox']
  const api = async (path, method, body) => {
    if (path.endsWith('/start')) {
      name = body.clientName
      return { userCode: 'DK-ABC123', deviceCode: 'dkd_' + 'a'.repeat(32), scopes }
    }
    if (path.includes('/status?')) return { userCode: 'DK-ABC123', clientName: name, status: 'pending', membershipEligible: true, scopes }
    if (path.endsWith('/approve')) return { ok: true, userCode: 'DK-ABC123', tokenId: id, tokenPrefix: token.slice(0, 16), scopes }
    if (path.endsWith('/poll')) return { status: 'approved', user: { id: '7' }, accessToken: token, tokenPrefix: token.slice(0, 16), scopes }
    if (path === '/api/auth/tokens' && method === 'GET') return { tokens: [{ id, name, revokedAt: revoked ? 'now' : null }], membershipEligible: true }
    if (path === '/api/auth/tokens/' + id && method === 'DELETE') { revoked = true; return }
    assert.fail('Unexpected request')
  }
  assert.equal(await issueSandboxAccess(api, async () => {}, 7, async () => 'used'), 'used')
  assert.equal(revoked, true)
})
