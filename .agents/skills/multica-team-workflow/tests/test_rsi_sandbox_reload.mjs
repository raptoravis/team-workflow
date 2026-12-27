
import test from 'node:test'
import assert from 'node:assert/strict'
import { issueSandboxAccess, openQA, sandboxReloadFetch } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:4322'
const scope = ['authoring:sandbox']
const userCode = 'DK-ABCDEF'
const deviceCode = 'dkd_' + 'd'.repeat(32)
const accessToken = 'doki_pat_' + 't'.repeat(32)
const tokenPrefix = accessToken.slice(0, 16)
const tokenId = 'tok_' + 'e'.repeat(24)
const sandboxId = 'sb_' + 'f'.repeat(32)
const sessions = '/api/authoring/v1/sandbox/sessions'
const device = '/api/auth/cli/device/'

function fakeAuth({ status = {}, pickup = {}, lostApproval = false, invalidInventory = false } = {}) {
  const calls = []
  let name, approved, revoked
  const api = async (path, method, data) => {
    calls.push([method, path])
    if (path === device + 'start' && method === 'POST') {
      assert.deepEqual(data.scopes, scope)
      name = data.clientName
      return { userCode, deviceCode, scopes: scope }
    }
    if (path === device + 'status?code=' + userCode && method === 'GET') {
      return { userCode, clientName: name, status: 'pending', membershipEligible: true, scopes: scope, ...status }
    }
    if (path === device + 'approve' && method === 'POST') {
      assert.deepEqual(data, { userCode })
      approved = true
      if (lostApproval) throw Error('Lost response')
      return { ok: true, userCode, tokenId, tokenPrefix, scopes: scope }
    }
    if (path === device + 'poll' && method === 'POST') {
      assert.deepEqual(data, { deviceCode })
      return { status: 'approved', user: { id: '7' }, accessToken, tokenPrefix, scopes: scope, ...pickup }
    }
    if (path === '/api/auth/tokens' && method === 'GET') {
      const tokens = [
        { id: 'tok_' + 'a'.repeat(24), name: 'unrelated' },
        ...(approved ? [{ id: tokenId, name, revokedAt: revoked }] : []),
      ]
      return invalidInventory ? tokens : { tokens, membershipEligible: true }
    }
    assert.deepEqual([method, path], ['DELETE', '/api/auth/tokens/' + tokenId])
    revoked = 'revoked'
  }
  return { api, calls, revoked: () => revoked }
}

test('QA CLI cleanup rejects a bare token array before revoking any grant', async () => {
  const fake = fakeAuth({ invalidInventory: true })
  await assert.rejects(
    issueSandboxAccess(fake.api, async () => {}, 7, async () => {}),
    /Invalid QA token inventory/,
  )
  assert.equal(fake.calls.some(([method]) => method === 'DELETE'), false)
})

test('sandbox approval binds the issued device, exact scope and owner and revokes its grant', async () => {
  const fake = fakeAuth()
  let verified = 0
  const result = await issueSandboxAccess(fake.api, async () => { verified++ }, 7, async token => {
    assert.equal(token, accessToken)
    return 'preview finished'
  })
  assert.equal(result, 'preview finished')
  assert.equal(verified, 2)
  assert.equal(fake.revoked(), 'revoked')
})

test('changed device, expired status, missing membership or wider scope cannot be approved', async () => {
  for (const status of [
    { userCode: 'DK-UVWXYZ' }, { clientName: 'other' }, { status: 'expired' },
    { membershipEligible: false }, { scopes: [...scope, 'authoring:push'] },
  ]) {
    const fake = fakeAuth({ status })
    await assert.rejects(issueSandboxAccess(fake.api, async () => {}, 7, assert.fail), /ineligible or changed/)
    assert.equal(fake.calls.some(([, path]) => path === device + 'approve'), false)
  }
})

test('lost approval and mismatched account both revoke only the current grant', async () => {
  for (const options of [{ lostApproval: true }, { pickup: { user: { id: '99' } } }]) {
    const fake = fakeAuth(options)
    await assert.rejects(issueSandboxAccess(fake.api, async () => {}, 7, assert.fail), /Lost response|identity or scope/)
    assert.equal(fake.revoked(), 'revoked')
  }
  const fake = fakeAuth()
  await assert.rejects(issueSandboxAccess(fake.api, async () => { throw Error('Account lock lost') }, 7, assert.fail),
    /Account lock lost/)
  assert.deepEqual(fake.calls, [])
})

function bundle(mode = 'rules', packId) {
  const body = new FormData()
  body.set('mode', mode)
  if (packId) body.set('pack_id', packId)
  return body
}

test('scoped transport records create, same-sandbox PUT and DELETE while rejecting other writes', async () => {
  const observed = []
  const calls = []
  let live = true
  let closing = false
  const request = sandboxReloadFetch({
    origin, token: accessToken, live: () => live, closing: () => closing,
    report: row => observed.push(row),
    transport: async (url, options) => {
      calls.push([url.pathname, options.method, options.headers.get('Authorization')])
      assert.equal(options.redirect, 'manual')
      if (options.method === 'DELETE') return new Response(null, { status: 204 })
      return Response.json({ sandboxId, playtestPackId: 'playtest_' + sandboxId, mode: 'rules' },
        { status: options.method === 'POST' ? 201 : 200 })
    },
  })
  const real = origin + sessions + '/' + sandboxId
  const put = { method: 'PUT', body: bundle() }
  await assert.rejects(request(origin + sessions, { method: 'POST', body: bundle('platform') }), /write scope/)
  await assert.rejects(request(origin + sessions, { method: 'POST', body: bundle('rules', 'other') }), /write scope/)
  await assert.rejects(request(real, put), /write scope/)
  await request(origin + sessions, { method: 'POST', body: bundle() })
  await assert.rejects(request(origin + sessions, { method: 'POST', body: bundle() }), /write scope/)
  await assert.rejects(request(real + '/save', { method: 'DELETE' }), /write scope/)
  await assert.rejects(request(origin + sessions + '/sb_' + 'b'.repeat(32), put), /write scope/)
  await assert.rejects(request(real + '?extra=1', put), /write scope/)
  await assert.rejects(request(real, { method: 'DELETE', signal: new AbortController().signal }), /read scope/)
  for (const path of ['/api/auth/cli/device/approve', '/api/authoring/v1/drafts/push', '/api/billing/pay', '/api/ops/update']) {
    await assert.rejects(request(origin + path, { method: 'POST' }), /write scope/)
  }
  await request(real, put)
  closing = true
  await assert.rejects(request(real, put), /is closed/)
  await request(real, { method: 'DELETE' })
  live = false
  await assert.rejects(request(real, put), /is closed/)
  assert.deepEqual(calls.map(row => row[1]), ['POST', 'PUT', 'DELETE'])
  assert.ok(calls.every(row => row[2] === 'Bearer ' + accessToken))
  assert.deepEqual(observed.map(row => row.status), [201, 200, 204])
})

test('remote origin, redirects and backend errors fail closed', async () => {
  assert.throws(() => sandboxReloadFetch({ origin: 'https://dev.example' }), /loopback/)
  for (const status of [302, 403, 422]) {
    let calls = 0
    const request = sandboxReloadFetch({
      origin, token: accessToken, live: () => true, report() {},
      transport: async () => {
        calls++
        return new Response(null, { status, headers: { Location: 'https://other.example/' } })
      },
    })
    const opts = { method: 'POST', body: bundle() }
    await assert.rejects(request('http://127.0.0.1:8765' + sessions, opts), /origin/)
    await assert.rejects(request('https://other.example' + sessions, opts), /origin/)
    await assert.rejects(request(origin + sessions, opts), status === 302 ? /redirect/ : new RegExp('HTTP ' + status))
    assert.equal(calls, 1)
  }
})

test('sandbox reload opt-in rejects unrelated cases and non-creator contexts before starting a server', async () => {
  const run = '00000000-0000-0000-0000-000000000000'
  await assert.rejects(openQA('.', run, '', { sandboxReload: 'other', creator: true }), /managed local creator/)
  await assert.rejects(openQA('.', run, '', { sandboxReload: 'DOKI-207' }), /managed local creator/)
  await assert.rejects(openQA('.', run, 'a'.repeat(40), { sandboxReload: 'DOKI-207', creator: true }),
    /active QA claim|managed local creator/)
})
