import assert from 'node:assert/strict'
import test from 'node:test'
import { sandboxReloadFetch } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:4322'
const staticRoot = '/_next/static/'

test('Next app chunks preserve single URL encoding and strip credentials for GET and HEAD', async () => {
  const requests = []
  const request = sandboxReloadFetch({
    origin, token: 'synthetic-pat', live: () => true, report: () => {},
    transport: async (url, options) => {
      assert.equal(options.headers.has('authorization'), false)
      assert.equal(options.headers.has('cookie'), false)
      requests.push([options.method, url.pathname, url.search])
      return new Response(null, { status: 200 })
    },
  })
  const paths = [
    staticRoot + 'chunks/app/%5Blocale%5D/%28player%29/%40modal/%5B...slug%5D/page.js',
    staticRoot + 'chunks/app/[locale]/(player)/@modal/%E8%A9%A6%E7%8E%A9%20preview/page.js',
    staticRoot + 'chunks/app/%5blocale%5d/%28studio%29/%40panel/layout-43a1bc.js',
  ]
  for (const method of ['GET', 'HEAD']) {
    for (const path of paths) {
      const result = await request(origin + path + '?v=123', {
        method, signal: new AbortController().signal,
        headers: { Authorization: 'synthetic-private', Cookie: 'synthetic-private' },
      })
      assert.equal(result.status, 200)
      assert.deepEqual(requests.at(-1), [method, path, '?v=123'])
    }
  }
  assert.equal(requests.length, 6)
})

test('Next static encoding does not expand the existing proxy scope', async () => {
  const request = sandboxReloadFetch({ origin, live: () => true, transport: assert.fail })
  const signal = new AbortController().signal
  for (const segment of [
    'foo%2Fbar', 'foo%5cbar', '.%2E', '%2e', '%2528', '%00', '%0a', '%7f', '%C2%85',
    '%C0%AF', '%FF', 'broken%2',
  ]) {
    await assert.rejects(request(origin + staticRoot + segment + '/page.js', { signal }), /origin/)
  }
  const chunk = staticRoot + '%28player%29/page.js'
  await assert.rejects(request(origin + '/_next/%73tatic/%28player%29/page.js', { signal }), /origin/)
  await assert.rejects(request(origin + '/media/%28player%29/page.js', { signal }), /origin/)
  await assert.rejects(request('http://127.0.0.1:9999' + chunk, { signal }), /origin/)
  await assert.rejects(request(origin + chunk, { method: 'POST', signal }), /origin/)
  await assert.rejects(request(origin + chunk), /origin/)
})

