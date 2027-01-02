import test from 'node:test'
import assert from 'node:assert/strict'
import { loopbackCookieHeader, qaBrowserContextOptions, testReadService } from '../scripts/doki_qa.mjs'

const origin = 'http://127.0.0.1:31000'
const localeCookie = { name: 'NEXT_LOCALE', value: 'en', domain: '127.0.0.1', path: '/api' }
const sessionCookie = { name: '__Secure-qa-fixture', value: 'synthetic', domain: '127.0.0.1',
  path: '/api', secure: true, expires: -1 }
const loginState = { cookies: [localeCookie, sessionCookie], origins: [] }

test('home readiness observes a Traditional Chinese failure even with a healthy English path', async () => {
  const paths = ['/api/world/public-dice', '/api/home/recommendations?version=v3&limit=6',
    '/api/home/recommendations?version=v3&surface=starter']
  const options = qaBrowserContextOptions(loginState, origin, 'en', 'home_discovery')
  assert.equal(options.locale, 'zh-TW')
  assert.equal(options.extraHTTPHeaders['Accept-Language'], 'zh-TW')
  assert.equal(options.extraHTTPHeaders['X-Doki-Content-Language'], 'zh-TW')
  assert.equal(options.serviceWorkers, 'block')
  assert.equal(loginState.cookies[0].value, 'en')

  const sample = async (context, missing) => {
    const observed = []
    const ready = await testReadService('home_discovery', 'qa-fixture', async path => {
      const client = { storageState: async () => context.storageState }
      const cookie = await loopbackCookieHeader(client, origin, path, context.extraHTTPHeaders)
      assert.ok(cookie.split('; ').includes('__Secure-qa-fixture=synthetic'))
      const languageCookie = cookie.split('; ').filter(pair => pair.startsWith('NEXT_LOCALE='))
      observed.push([path, languageCookie])
      return { items: path === missing && languageCookie.includes('NEXT_LOCALE=zh-TW') ? [] : [{}],
        surface: path.includes('surface=starter') ? 'starter' : 'feed' }
    })
    return { ready, observed }
  }
  const english = qaBrowserContextOptions(loginState, origin, 'en')
  for (const missing of paths) assert.equal((await sample(english, missing)).ready, true)

  for (const missing of [undefined, ...paths]) {
    const { ready, observed } = await sample(options, missing)
    assert.deepEqual(observed, paths.map(path => [path, ['NEXT_LOCALE=zh-TW']]))
    assert.equal(ready, missing === undefined)
  }
})

test('only the managed home probe fixes the locale', () => {
  for (const kind of [undefined, 'save_read', 'story_load']) {
    assert.deepEqual(qaBrowserContextOptions(loginState, origin, 'en', kind), {
      storageState: loginState, locale: 'en', serviceWorkers: 'block',
    })
  }
  assert.throws(() => qaBrowserContextOptions(loginState, 'http://example.invalid', 'en', 'home_discovery'),
    /local QA origin/)
})
