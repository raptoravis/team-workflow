import assert from 'node:assert/strict'
import test from 'node:test'
import { sandboxReloadFetch } from '../scripts/doki_qa.mjs'

test('scoped preview accepts Next route brackets without forwarding authentication', async () => {
  const origin = 'http://127.0.0.1:4322'
  const seen = []
  const request = sandboxReloadFetch({ origin, token: 'synthetic-pat', live: () => true, report: () => {},
    transport: async (url, options) => { seen.push({ url: String(url), options }); return new Response(null, { status: 200 }) },
  })
  for (const method of ['GET', 'HEAD']) {
    await request(origin + '/_next/static/chunks/app/%5Blocale%5D/page.js', {
      method, signal: new AbortController().signal, headers: { Authorization: 'synthetic-private', Cookie: 'synthetic-private' },
    })
  }
  assert.equal(seen.length, 2)
  for (const { options } of seen) {
    assert.equal(options.headers.has('authorization'), false)
    assert.equal(options.headers.has('cookie'), false)
  }
  for (const path of ['/_next/static/%2fprivate.js', '/_next/static/%5cprivate.js', '/_next/static/%252e/private.js', '/api/auth/me']) {
    await assert.rejects(request(origin + path, { method: 'GET', signal: new AbortController().signal }))
  }
  await assert.rejects(request('http://127.0.0.1:9999/_next/static/page.js', { method: 'GET', signal: new AbortController().signal }))
  await assert.rejects(request(origin + '/_next/static/page.js', { method: 'POST', signal: new AbortController().signal }))
  assert.equal(seen.length, 2)
})
