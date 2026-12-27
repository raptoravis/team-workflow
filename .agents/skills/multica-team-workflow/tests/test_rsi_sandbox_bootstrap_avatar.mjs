import test from 'node:test'
import assert from 'node:assert/strict'
import { sandboxReloadInitializer } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:4322'
const proxy = 'http://localhost:4323'
const sandboxId = 'sb_' + 'a'.repeat(32)
const packId = 'playtest_' + sandboxId
const query = '?packId=' + packId
const playUrl = proxy + '/scripts/' + packId
const avatarId = 'qa-avatar'

function request(data) {
  return {
    url: () => proxy + '/api/game/new' + query,
    method: () => 'POST',
    frame: () => ({ url: () => playUrl, parentFrame: () => null }),
    headers: () => ({ origin: proxy, 'content-type': 'application/json', authorization: 'arbitrary' }),
    postData: () => JSON.stringify(data),
  }
}

test('FreeRoam initialization can echo only the same sandbox bootstrap Avatar', async () => {
  const evidence = []
  const calls = []
  let live = true
  let closeOnBootstrap = false
  const initialize = sandboxReloadInitializer({
    origin, playUrl, sandboxId, token: 'test-pat', live: () => live, report: event => evidence.push(event),
    transport: async (url, options) => {
      assert.equal(options.headers.Authorization, 'Bearer test-pat')
      assert.equal(options.redirect, 'manual')
      calls.push(options.method)
      if (options.method === 'GET') {
        assert.equal(url, origin + '/api/game/bootstrap' + query)
        if (closeOnBootstrap) live = false
        return Response.json({ avatarId })
      }
      assert.equal(url, origin + '/api/game/new' + query)
      assert.deepEqual(JSON.parse(options.body), { confirm: true, avatarId })
      return Response.json({ hasSave: true, integrity: true })
    },
  })

  for (const data of [
    { confirm: true, avatarId: 'unbound-avatar' },
    { confirm: true, avatarId, packId: 'another-pack' },
    { confirm: true, avatarId: { id: avatarId } },
    { confirm: true, avatarId, character: { name: 'new identity' } },
    { confirm: true, avatarId, levelMode: 'platform' },
  ]) await assert.rejects(initialize(request(data)), /Invalid QA preview initialization body/)
  assert.deepEqual(calls, ['GET'])
  const result = await initialize(request({ confirm: true, avatarId }))
  assert.equal(result.status, 200)
  assert.deepEqual(JSON.parse(result.body), { hasSave: true, integrity: true })
  closeOnBootstrap = true
  await assert.rejects(initialize(request({ confirm: true, avatarId })), /Outside managed QA preview initialization scope/)
  assert.deepEqual(calls, ['GET', 'GET', 'POST', 'GET'])
  assert.doesNotMatch(JSON.stringify(evidence), /qa-avatar|unbound-avatar|test-pat/)
})

