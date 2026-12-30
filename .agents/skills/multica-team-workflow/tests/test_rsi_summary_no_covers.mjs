import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { EventEmitter } from 'node:events'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { Server } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { openQA, qaEmail, qaRequestPath } from '../scripts/doki_qa.mjs'

test('qaRequestPath opts out of synchronous OSS cover loads for creator pack summaries', () => {
  assert.equal(qaRequestPath('/api/creator/packs/summary'), '/api/creator/packs/summary?include_covers=false')
  assert.equal(qaRequestPath('/api/creator/packs/summary', 'GET'), '/api/creator/packs/summary?include_covers=false')
  assert.equal(qaRequestPath('/api/creator/packs/summary', 'get'), '/api/creator/packs/summary?include_covers=false')
  assert.equal(
    qaRequestPath('/api/creator/packs/summary?include_covers=true', 'GET'),
    '/api/creator/packs/summary?include_covers=true',
  )
  assert.equal(
    qaRequestPath('/api/creator/packs/summary?limit=10', 'GET'),
    '/api/creator/packs/summary?limit=10',
  )
  assert.equal(qaRequestPath('/api/creator/packs/summary', 'POST'), '/api/creator/packs/summary')
  assert.equal(qaRequestPath('/api/studio/projects', 'GET'), '/api/studio/projects')
})

test('openQA story summary verification requests include_covers=false and attaches loopback cookies', async t => {
  const repo = mkdtempSync(join(tmpdir(), 'mtw-rsi-summary-repo-'))
  const lockDir = mkdtempSync(join(tmpdir(), 'mtw-rsi-summary-lock-'))
  const nonce = randomBytes(6).toString('hex')
  t.after(() => {
    rmSync(repo, { recursive: true, force: true })
    rmSync(lockDir, { recursive: true, force: true })
  })

  const modules = join(repo, 'frontend', 'node_modules')
  mkdirSync(modules, { recursive: true })
  writeFileSync(join(repo, 'frontend', 'package.json'), '{"name":"qa-summary-test"}')
  writeFileSync(join(modules, 'playwright.js'), 'module.exports = {}')
  const stub = createRequire(join(repo, 'frontend', 'package.json'))('playwright')

  const listen = Server.prototype.listen
  const redirected = slot => process.platform === 'win32'
    ? `\\\\.\\pipe\\mtw-rsi-summary-${nonce}-${slot}`
    : join(lockDir, `s-${slot}.sock`)
  t.mock.method(Server.prototype, 'listen', function (options, ready) {
    const match = options.path?.match(/mtw-doki-qa-[0-9a-f]{12}-([123])(?:\.sock)?$/)
    assert.ok(match, `unexpected slot lock path: ${options.path}`)
    return listen.call(this, { ...options, path: redirected(Number(match[1])) }, ready)
  })

  const sha = 'b'.repeat(40)
  const run = '11234567-1234-1234-1234-0123456789ab'
  const localOrigin = 'http://127.0.0.1:35179'
  const sessionId = 'e'.repeat(32)
  const sessionToken = 'dws_summary_token'
  const cookieName = `__Secure-doki_session_${sessionId}`
  const prevEnv = {
    E2E_GATE_PASSWORD: process.env.E2E_GATE_PASSWORD,
    E2E_AUTH_CODE: process.env.E2E_AUTH_CODE,
    MTW_DOKI_QA_ORIGIN: process.env.MTW_DOKI_QA_ORIGIN,
  }
  t.after(() => {
    for (const [k, v] of Object.entries(prevEnv)) {
      if (v === undefined) delete process.env[k]
      else process.env[k] = v
    }
  })
  process.env.E2E_GATE_PASSWORD = 'gate-local'
  process.env.E2E_AUTH_CODE = '042042'
  process.env.MTW_DOKI_QA_ORIGIN = localOrigin

  const summaryUrls = []
  const makeApiClient = jar => ({
    async storageState() {
      return { cookies: structuredClone(jar), origins: [] }
    },
    async fetch(url, opts = {}) {
      const parsed = new URL(url)
      const h = Object.fromEntries(Object.entries(opts.headers ?? {}).map(([k, v]) => [k.toLowerCase(), v]))
      if (parsed.pathname === '/api/deploy-info') {
        return { ok: () => true, status: () => 200, json: async () => ({ available: true, branch: 'dev', commit: sha }) }
      }
      if (parsed.pathname === '/api/auth/email/send-code') {
        return { ok: () => true, status: () => 200, json: async () => ({ ok: true }) }
      }
      if (parsed.pathname === '/api/auth/email/verify') {
        jar.push({
          name: cookieName, value: sessionToken, domain: '127.0.0.1', path: '/api',
          httpOnly: true, secure: true, sameSite: 'Strict', expires: -1,
        })
        return {
          ok: () => true, status: () => 200,
          json: async () => ({ session_id: sessionId, user: { id: '42', email: opts.data.email, permissions: [] } }),
        }
      }
      assert.equal(h['sec-fetch-site'], 'same-origin')
      assert.equal(h.authorization, `DokiSession ${sessionId}`)
      assert.match(h.cookie ?? '', new RegExp(`${cookieName}=${sessionToken}`))
      if (parsed.pathname === '/api/auth/me') {
        return { ok: () => true, status: () => 200, json: async () => ({ id: '42', email: qaEmail(1), permissions: [] }) }
      }
      if (parsed.pathname === '/api/billing/me') {
        return { ok: () => true, status: () => 200, json: async () => ({ creatorFirstStory: { status: 'available' }, liveChat: { trial: { remaining: 1 } } }) }
      }
      if (parsed.pathname === '/api/studio/projects') {
        return {
          ok: () => true, status: () => 200,
          json: async () => ({
            projects: [{
              packId: 'proj_zh',
              title: 'QA · 奪回我的週末',
              visibility: 'private',
              ownerUserId: '42',
              currentVersion: { status: 'draft' },
            }],
          }),
        }
      }
      if (parsed.pathname === '/api/creator/packs/summary') {
        summaryUrls.push(parsed.pathname + parsed.search)
        if (parsed.searchParams.get('include_covers') !== 'false') {
          throw Error('Simulated synchronous OSS cover timeout when include_covers is omitted')
        }
        return {
          ok: () => true,
          status: () => 200,
          json: async () => [{
            packId: 'proj_zh',
            title: 'QA · 奪回我的週末',
            versionKind: 'draft',
            published: false,
            authoringOnly: false,
          }],
        }
      }
      return { ok: () => false, status: () => 404, json: async () => ({}) }
    },
    async dispose() {},
  })

  stub.request = {
    newContext: async ({ storageState }) => makeApiClient(structuredClone(storageState?.cookies ?? [])),
  }
  stub.chromium = {
    launch: async () => Object.assign(new EventEmitter(), {
      newContext: async ({ storageState }) => ({
        request: makeApiClient(structuredClone(storageState?.cookies ?? [])),
        route: async () => {},
        newPage: async () => ({
          url: () => localOrigin + '/',
          goto: async () => ({ ok: () => true }),
        }),
      }),
      close: async () => {},
    }),
  }

  const qa = await openQA(repo, run, sha, { creator: false, locale: 'zh-TW' })
  try {
    const draft = await qa.story('zh')
    assert.deepEqual(draft, { packId: 'proj_zh', title: 'QA · 奪回我的週末' })
    assert.deepEqual(summaryUrls, ['/api/creator/packs/summary?include_covers=false'])
  } finally {
    await qa.browser.close()
  }
})
