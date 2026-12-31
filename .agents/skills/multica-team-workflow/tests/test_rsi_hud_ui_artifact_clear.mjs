import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { EventEmitter } from 'node:events'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { Server } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import {
  isMutableDraftForUiClear,
  openQA,
  parseCreatorUiArtifactClear,
  qaEmail,
} from '../scripts/doki_qa.mjs'

function hudFixture(t) {
  const repo = mkdtempSync(join(tmpdir(), 'mtw-rsi-hud-clear-repo-'))
  const lockDir = mkdtempSync(join(tmpdir(), 'mtw-rsi-hud-clear-lock-'))
  const nonce = randomBytes(6).toString('hex')
  t.after(() => {
    rmSync(repo, { recursive: true, force: true })
    rmSync(lockDir, { recursive: true, force: true })
  })

  const modules = join(repo, 'frontend', 'node_modules')
  mkdirSync(modules, { recursive: true })
  writeFileSync(join(repo, 'frontend', 'package.json'), '{"name":"qa-hud-clear-test"}')
  writeFileSync(join(modules, 'playwright.js'), 'module.exports = {}')
  const stub = createRequire(join(repo, 'frontend', 'package.json'))('playwright')

  const listen = Server.prototype.listen
  const redirected = slot => process.platform === 'win32'
    ? `\\\\.\\pipe\\mtw-rsi-hud-clear-${nonce}-${slot}`
    : join(lockDir, `s-${slot}.sock`)
  t.mock.method(Server.prototype, 'listen', function (options, ready) {
    const match = options.path?.match(/mtw-doki-qa-[0-9a-f]{12}-([123])(?:\.sock)?$/)
    assert.ok(match, `unexpected slot lock path: ${options.path}`)
    return listen.call(this, { ...options, path: redirected(Number(match[1])) }, ready)
  })

  const sha = 'c'.repeat(40)
  const run = '22234567-1234-1234-1234-0123456789ab'
  const localOrigin = 'http://127.0.0.1:35181'
  const sessionId = 'f'.repeat(32)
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

  const fixture = {
    repo,
    run,
    sha,
    localOrigin,
    sessionId,
    summaryFetches: [],
    summaries: [
      {
        packId: 'proj_1111222233334444',
        versionId: 'pv_mutable_draft_1',
        visibility: 'private',
        published: false,
        versionKind: 'draft',
        title: 'QA V3 · The Rescue Window',
      },
      {
        packId: 'proj_baseline_en00001',
        versionId: 'pv_baseline_en_1',
        visibility: 'private',
        published: false,
        versionKind: 'draft',
        title: 'QA · Escape from Manhattan',
      },
      {
        packId: 'proj_baseline_zh00001',
        versionId: 'pv_baseline_zh_1',
        visibility: 'private',
        published: false,
        versionKind: 'draft',
        title: 'QA · 奪回我的週末',
      },
      {
        packId: 'proj_published_000001',
        versionId: 'pv_published_1',
        visibility: 'public',
        published: true,
        versionKind: 'published',
        title: 'Published Work',
      },
      {
        packId: 'proj_readonly_0000001',
        versionId: 'pv_readonly_1',
        visibility: 'private',
        published: false,
        versionKind: 'draft',
        canEdit: false,
        title: 'Viewer Only Draft',
      },
    ],
  }

  const makeApiClient = jar => ({
    async storageState() { return { cookies: structuredClone(jar), origins: [] } },
    async fetch(url, opts = {}) {
      const parsed = new URL(url)
      if (parsed.pathname === '/api/deploy-info') {
        return { ok: () => true, status: () => 200, json: async () => ({ available: true, branch: 'dev', commit: sha }) }
      }
      if (parsed.pathname === '/api/auth/email/send-code') {
        return { ok: () => true, status: () => 200, json: async () => ({ ok: true }) }
      }
      if (parsed.pathname === '/api/auth/email/verify') {
        return {
          ok: () => true, status: () => 200,
          json: async () => ({ session_id: sessionId, user: { id: '42', email: opts.data.email, permissions: [] } }),
        }
      }
      if (parsed.pathname === '/api/auth/me') {
        return { ok: () => true, status: () => 200, json: async () => ({ id: '42', email: qaEmail(1), permissions: [] }) }
      }
      if (parsed.pathname === '/api/billing/me') {
        return {
          ok: () => true, status: () => 200,
          json: async () => ({ creatorFirstStory: { status: 'available' }, liveChat: { trial: { remaining: 1 } } }),
        }
      }
      if (parsed.pathname === '/api/creator/packs/summary') {
        fixture.summaryFetches.push(parsed.pathname + parsed.search)
        return { ok: () => true, status: () => 200, json: async () => fixture.summaries }
      }
      return { ok: () => false, status: () => 404, json: async () => ({}) }
    },
    async dispose() {},
  })

  let routeHandler
  stub.request = {
    newContext: async ({ storageState }) => makeApiClient(structuredClone(storageState?.cookies ?? [])),
  }
  stub.chromium = {
    launch: async () => Object.assign(new EventEmitter(), {
      isConnected: () => true,
      newContext: async ({ storageState }) => ({
        request: makeApiClient(structuredClone(storageState?.cookies ?? [])),
        route: async (_pattern, handler) => { routeHandler = handler },
        newPage: async () => ({
          on() {},
          url: () => localOrigin + '/',
          goto: async () => ({ ok: () => true }),
        }),
      }),
      close: async () => {},
    }),
  }

  fixture.route = request => routeHandler(request)
  return fixture
}

test('parseCreatorUiArtifactClear validates exact route, auth header and ClearUiArtifactRequest body', () => {
  const sid = 'a'.repeat(32)
  const origin = 'http://127.0.0.1:35181'
  const okUrl = `${origin}/api/creator/packs/proj_1111222233334444/ui/artifact`
  const okAuth = { authorization: `DokiSession ${sid}` }

  assert.deepEqual(
    parseCreatorUiArtifactClear(okUrl, 'DELETE', okAuth, { versionId: 'pv_1', expectedHash: 'b'.repeat(64) }, sid),
    { packId: 'proj_1111222233334444', versionId: 'pv_1' },
  )
  assert.deepEqual(
    parseCreatorUiArtifactClear(okUrl, 'DELETE', okAuth, { versionId: 'pv_1', expectedHash: '' }, sid),
    { packId: 'proj_1111222233334444', versionId: 'pv_1' },
  )
  assert.deepEqual(
    parseCreatorUiArtifactClear(okUrl, 'DELETE', okAuth, { versionId: 'pv_1' }, sid),
    { packId: 'proj_1111222233334444', versionId: 'pv_1' },
  )

  for (const [url, method, headers, body] of [
    [`${origin}/api/creator/packs/proj_1`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [`${origin}/api/creator/packs/proj_1/generation`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [`${origin}/api/creator/packs/proj_1/versions/pv_1`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [`${origin}/api/creator/packs/proj_1/ui/artifact?extra=1`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [`${origin}/api/creator/packs/proj_1/ui/artifact/`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [`${origin}/api/creator/packs/proj_1/x/../ui/artifact`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [`${origin}/api/creator/packs/proj_1%2fui/ui/artifact`, 'DELETE', okAuth, { versionId: 'pv_1' }],
    [okUrl, 'POST', okAuth, { versionId: 'pv_1' }],
    [okUrl, 'DELETE', {}, { versionId: 'pv_1' }],
    [okUrl, 'DELETE', { authorization: 'DokiSession wrong' }, { versionId: 'pv_1' }],
    [okUrl, 'DELETE', okAuth, null],
    [okUrl, 'DELETE', okAuth, {}],
    [okUrl, 'DELETE', okAuth, { versionId: 'pv_1', extra: true }],
    [okUrl, 'DELETE', okAuth, { versionId: 'pv_1', expectedHash: 'x'.repeat(65) }],
    [okUrl, 'DELETE', okAuth, { versionId: '../pv_1' }],
  ]) {
    assert.equal(parseCreatorUiArtifactClear(url, method, headers, body, sid), null)
  }
})

test('isMutableDraftForUiClear permits only editable private non-baseline drafts matching versionId', () => {
  const summaries = {
    packs: [
      { packId: 'proj_ok', versionId: 'pv_ok', visibility: 'private', published: false, versionKind: 'draft', title: 'QA V3 · The Rescue Window' },
      { packId: 'proj_base_en', versionId: 'pv_en', visibility: 'private', published: false, versionKind: 'draft', title: 'QA · Escape from Manhattan' },
      { packId: 'proj_base_zh', versionId: 'pv_zh', visibility: 'private', published: false, versionKind: 'draft', title: 'QA · 奪回我的週末' },
      { packId: 'proj_pub', versionId: 'pv_pub', visibility: 'public', published: true, versionKind: 'published', title: 'Public' },
      { packId: 'proj_ro', versionId: 'pv_ro', visibility: 'private', published: false, versionKind: 'draft', canEdit: false, title: 'Readonly' },
    ],
  }
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_ok', 'pv_ok'), true)
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_ok', 'pv_other'), false)
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_base_en', 'pv_en'), false)
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_base_zh', 'pv_zh'), false)
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_pub', 'pv_pub'), false)
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_ro', 'pv_ro'), false)
  assert.equal(isMutableDraftForUiClear(summaries, 'proj_missing', 'pv_ok'), false)
})

test('openQA permits DELETE /api/creator/packs/:id/ui/artifact only on mutable drafts and keeps all other deletes blocked', async t => {
  const f = hudFixture(t)
  // Default creator:false mirrors QA instructions for non-generation creator workbench paths.
  const qa = await openQA(f.repo, f.run, f.sha, { creator: false, locale: 'en' })
  try {
    const authHeaders = { authorization: 'DokiSession ' + f.sessionId }
    const invoke = (url, method, { headers = authHeaders, body = undefined, badJson = false } = {}) => f.route({
      request: () => ({
        method: () => method,
        url: () => url,
        headers: () => headers,
        postDataJSON: () => {
          if (badJson) throw new SyntaxError('invalid json')
          return body
        },
      }),
      continue: () => 'continued',
      abort: why => why,
    })

    // Mutable V3 private draft HUD reset (with saved hash and staleHash/empty hash) succeeds.
    assert.equal(
      await invoke(`${f.localOrigin}/api/creator/packs/proj_1111222233334444/ui/artifact`, 'DELETE', {
        body: { versionId: 'pv_mutable_draft_1', expectedHash: 'd'.repeat(64) },
      }),
      'continued',
    )
    assert.equal(
      await invoke(`${f.localOrigin}/api/creator/packs/proj_1111222233334444/ui/artifact`, 'DELETE', {
        body: { versionId: 'pv_mutable_draft_1', expectedHash: '' },
      }),
      'continued',
    )
    assert.deepEqual(f.summaryFetches, [
      '/api/creator/packs/summary?include_covers=false',
      '/api/creator/packs/summary?include_covers=false',
    ])
    assert.equal(qa.blocked.length, 0)

    // Protected baselines, published packs, read-only drafts, stale versions, malformed payloads,
    // and every other DELETE or publish/fork route remain blocked.
    const denied = [
      [`${f.localOrigin}/api/creator/packs/proj_baseline_en00001/ui/artifact`, 'DELETE', { body: { versionId: 'pv_baseline_en_1', expectedHash: '' } }],
      [`${f.localOrigin}/api/creator/packs/proj_baseline_zh00001/ui/artifact`, 'DELETE', { body: { versionId: 'pv_baseline_zh_1', expectedHash: '' } }],
      [`${f.localOrigin}/api/creator/packs/proj_published_000001/ui/artifact`, 'DELETE', { body: { versionId: 'pv_published_1', expectedHash: '' } }],
      [`${f.localOrigin}/api/creator/packs/proj_readonly_0000001/ui/artifact`, 'DELETE', { body: { versionId: 'pv_readonly_1', expectedHash: '' } }],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444/ui/artifact`, 'DELETE', { body: { versionId: 'pv_wrong', expectedHash: '' } }],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444/ui/artifact`, 'DELETE', { headers: {}, body: { versionId: 'pv_mutable_draft_1' } }],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444/ui/artifact`, 'DELETE', { badJson: true }],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444`, 'DELETE', {}],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444/generation`, 'DELETE', {}],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444/versions/pv_mutable_draft_1`, 'DELETE', {}],
      [`${f.localOrigin}/api/creator/packs/proj_1111222233334444/publish`, 'POST', {}],
      [`${f.localOrigin}/api/studio/projects/proj_1111222233334444`, 'DELETE', {}],
    ]
    for (const [url, method, opts] of denied) {
      assert.equal(await invoke(url, method, opts), 'blockedbyclient', `expected block for ${method} ${url}`)
    }
    assert.equal(qa.blockedCounts.get('DELETE creator'), 10)
    assert.equal(qa.blockedCounts.get('POST creator'), 1)
    assert.equal(qa.blockedCounts.get('DELETE studio'), 1)
  } finally {
    await qa.browser.close()
  }
})
