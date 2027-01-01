// Real browser / HTTP access to the disposable, SHA-pinned prepared QA environment.
import { execFileSync } from 'node:child_process'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { acquireAccount, loopbackCookieHeader, saveSpaceGuard, qaPlaywright } from './doki_qa.mjs'

const saves = new Set(['offered-quests', 'full-slots'])
const cases = new Set(['handover-with-cards', 'deck-preview-cache-freshness', 'editor-account-switch', 'd20-formula', 'travel-preview', ...saves])

export function accountSwitchStorage(session) {
  if (!/^[0-9a-f]{32}$/.test(session?.session_id) || !session.user?.id || session.isolated !== true) {
    throw Error('Invalid synthetic account')
  }
  return [
    ['dokiworlds:session-snapshot', JSON.stringify({ sessionId: session.session_id, user: session.user })],
    ['dokiworlds:session-id', session.session_id],
    ['dokiworlds:user', JSON.stringify(session.user)],
  ]
}

export function preparedMutationAllowed(fixture, path, method, packId) {
  if (fixture === 'travel-preview') {
    return method === 'POST' && ['/api/game/action', '/api/director/turn/stream', '/api/director/warm',
      '/api/game/runtime-incidents', '/api/_verify/travel-preview'].includes(path)
  }
  // Account switching uses synthetic sessions through its private helper. The UI remains read-only.
  return fixture !== 'editor-account-switch' && fixtureMutationAllowed(path, method, packId)
}

export function fixtureMutationAllowed(path, method, packId) {
  if (!['POST', 'PUT', 'PATCH'].includes(method)) return false
  if (path.startsWith('/api/game/') || path.startsWith('/api/director/')) return true
  if (/^\/api\/_verify\/d20-formula\/(pass|fail)$/.test(path)) return method === 'POST'
  if (/^\/api\/_verify\/handover\/(current|wrong-node|wrong-status|exit|failure)$/.test(path)) return method === 'POST'
  const prefix = '/api/creator/packs/' + packId + '/'
  if (path.startsWith(prefix)) return method === 'PUT' &&
    /^(v3-framework|generated-fields\/[a-z_]+)$/.test(path.slice(prefix.length))
  return path === '/api/dsh/authoring/packs/' + packId + '/sync-content' && method === 'POST'
}

export async function openFixtureQA(repo, runId, sha, fixture) {
  if (!cases.has(fixture) || !/^[0-9a-f]{40}$/.test(sha)) throw Error('Unknown prepared QA fixture')
  const script = join(dirname(fileURLToPath(import.meta.url)), 'doki_fixture_server.py')
  const server = JSON.parse(execFileSync(process.env.MTW_PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
    [script, 'ensure', '--repo', resolve(repo), '--sha', sha],
    { encoding: 'utf8', windowsHide: true, timeout: 660000, stdio: ['ignore', 'pipe', 'pipe'] }))
  for (const endpoint of [server.origin, server.backend_a, server.backend_b]) {
    const url = new URL(endpoint)
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || !url.port || server.sha !== sha) {
      throw Error('Prepared fixtures require SHA-pinned loopback workers')
    }
  }
  const { chromium, request } = qaPlaywright(repo, {frontendPackage: server.frontend_package})
  const profile = server.accounts
  const account = await acquireAccount({ runId, profile, waitMs: profile?.wait_ms ?? 30000, pollMs: profile?.poll_ms ?? 2000 })
  let browser, loginClient
  try {
    loginClient = await request.newContext()
    const scenario = saves.has(fixture) || fixture === 'travel-preview' ? fixture : ''
    const login = await loginClient.post(server.origin + '/api/_verify/fixture-session?scenario=' + scenario)
    if (!login.ok()) throw Error('Prepared fixture login failed')
    let session = await login.json()
    if (session.scenario !== scenario || session.isolated !== true || !session.user?.id || !/^[0-9a-f]{32}$/.test(session.session_id)) {
      throw Error('Prepared QA identity mismatch')
    }
    const storage = await loginClient.storageState()
    storage.origins = [{ origin: server.origin, localStorage: [
      { name: 'dokiworlds:session-id', value: session.session_id },
      { name: 'dokiworlds:user', value: JSON.stringify(session.user) },
    ] }]
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] })
    const context = await browser.newContext({ storageState: storage, locale: profile?.locale ?? 'en', serviceWorkers: 'block' })
    const origin = server.origin
    const endpoints = { A: server.backend_a, B: server.backend_b }
    const packId = session.creator_pack
    const allowed = path => fixture === 'travel-preview'
      ? path.startsWith('/api/game/') || path.startsWith('/api/director/') ||
        path === '/api/auth/me' || path === '/api/_verify/travel-preview'
      : (fixture === 'editor-account-switch' && path === '/api/home') ||
      path.startsWith('/api/game/') || path.startsWith('/api/director/') || path === '/api/auth/me' ||
      /^\/api\/_verify\/handover\/(current|wrong-node|wrong-status|exit|failure)$/.test(path) ||
      (fixture === 'd20-formula' && /^\/api\/_verify\/d20-formula\/(pass|fail)$/.test(path)) ||
      path.startsWith('/api/creator/packs/' + packId + '/') ||
      path.startsWith('/api/dsh/authoring/packs/' + packId + '/')
    const requestFixture = async (path, options = {}, worker = 'A', cleanup = false) => {
      if (!endpoints[worker] || !allowed(path.split('?')[0])) throw Error('Outside prepared fixture scope')
      const method = (options.method || 'GET').toUpperCase()
      if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && !preparedMutationAllowed(fixture, path.split('?')[0], method, packId) &&
        !(cleanup && fixture === 'full-slots' && method === 'DELETE' && path.startsWith('/api/game/save?'))) {
        throw Error('Outside prepared fixture write scope')
      }
      const base = endpoints[worker]
      const headers = { Origin: base, 'Sec-Fetch-Site': 'same-origin', Authorization: 'DokiSession ' + session.session_id,
        ...options.headers }
      const cookie = await loopbackCookieHeader(context.request, base, path, headers)
      if (cookie) headers.Cookie = cookie
      return context.request.fetch(base + path, { ...options, headers, maxRedirects: 0 })
    }
    const api = (path, options, worker) => requestFixture(path, options, worker)
    const check = async () => {
      const pids = []
      for (const [name, base] of Object.entries(endpoints)) {
        const response = await context.request.get(base + '/api/_verify/meta')
        const meta = await response.json()
        if (!response.ok() || meta.head_sha !== sha || meta.run_id !== server.run_id ||
          response.headers()['x-mtw-qa-worker'] !== name) throw Error('Prepared fixture deployment mismatch')
        pids.push(meta.pid)
      }
      if (new Set(pids).size !== 2) throw Error('Separate backend processes required')
      const me = await api('/api/auth/me')
      const identity = me.ok() ? await me.json() : {}
      if (!me.ok() || identity.id !== session.user.id) throw Error('Prepared fixture owner changed (HTTP ' + me.status() + ')')
      return { sha, workers: pids.length, ownerVerified: true }
    }
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url())
      if (url.origin !== origin) return route.abort('blockedbyclient')
      if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method()) && !preparedMutationAllowed(fixture, url.pathname, req.method(), packId)) {
        return route.abort('blockedbyclient')
      }
      if (fixture === 'deck-preview-cache-freshness' && !['GET', 'HEAD', 'OPTIONS'].includes(req.method()) &&
        (url.pathname.startsWith('/api/creator/packs/' + packId + '/') ||
         url.pathname.startsWith('/api/dsh/authoring/packs/' + packId + '/'))) {
        const headers = { ...await req.allHeaders(), Origin: endpoints.B, 'Sec-Fetch-Site': 'same-origin' }
        delete headers.host
        const cookie = await loopbackCookieHeader(context.request, endpoints.B, url.pathname, headers)
        if (cookie) headers.cookie = cookie
        const response = await route.fetch({ url: endpoints.B + url.pathname + url.search, headers })
        return route.fulfill({ response })
      }
      return route.continue()
    })
    const page = await context.newPage()
    let switched = false
    const switchAccount = fixture !== 'editor-account-switch' ? undefined : async () => {
      if (switched) throw Error('Synthetic account switch already used')
      await check()
      const previous = session.user.id
      // Both identities are disposable SQLite users on the SHA-pinned loopback stack.
      const preparation = await request.newContext()
      const other = await context.newPage()
      try {
        const response = await preparation.post(origin + '/api/_verify/fixture-session')
        if (!response.ok()) throw Error('Synthetic account preparation failed')
        const next = await response.json()
        const entries = accountSwitchStorage(next)
        if (next.user.id === previous) throw Error('Distinct synthetic accounts required')
        // Finish first-login role initialization before the UI starts parallel reads.
        const headers = { Authorization: 'DokiSession ' + next.session_id, Origin: origin, 'Sec-Fetch-Site': 'same-origin' }
        const cookie = await loopbackCookieHeader(preparation, origin, '/api/auth/me', headers)
        if (cookie) headers.Cookie = cookie
        const identity = await preparation.get(origin + '/api/auth/me', { headers })
        if (!identity.ok() || (await identity.json()).id !== next.user.id) throw Error('Second synthetic identity unavailable')
        await other.goto(origin + server.deploy)
        // Queue reads across the short cookie/storage transition; old-account reads
        // are cancelled rather than sent with the second identity's cookies.
        let unlock
        const gate = new Promise(resolve => { unlock = resolve })
        const holdReads = async route => {
          await gate
          const authorization = route.request().headers().authorization
          if (authorization && authorization !== 'DokiSession ' + next.session_id) return route.abort('aborted')
          return route.fallback()
        }
        await context.route(origin + '/api/**', holdReads)
        try {
          switched = true
          await context.addCookies((await preparation.storageState()).cookies)
          // Cross-tab storage events exercise the product's real account-change cleanup.
          await other.evaluate(rows => { for (const [key, value] of rows) localStorage.setItem(key, value) }, entries)
          session = next
        } finally { unlock(); await context.unroute(origin + '/api/**', holdReads) }
      } finally { await other.close(); await preparation.dispose() }
      await check()
      const home = await api('/api/home')
      if (!home.ok()) throw Error('Second synthetic account home unavailable')
      const snapshot = await home.json()
      return { distinct: true, userId: session.user.id, home: snapshot }
    }
    const handover = async name => {
      await check()
      await context.addCookies([{ name: 'NEXT_LOCALE', value: 'zh-TW', url: origin }])
      const response = await api('/api/_verify/handover/' + name, { method: 'POST' })
      if (!response.ok()) throw Error('Handover fixture unavailable (HTTP ' + response.status() + ')')
      return response.json()
    }
    const d20Formula = fixture !== 'd20-formula' ? undefined : async outcome => {
      if (!['pass','fail'].includes(outcome)) throw Error('Unknown D20 fixture outcome')
      await check()
      await context.addCookies([{name:'NEXT_LOCALE',value:'zh-TW',url:origin}])
      const response = await api('/api/_verify/d20-formula/' + outcome, {method:'POST'})
      if (!response.ok()) throw Error('D20 fixture unavailable (HTTP ' + response.status() + ')')
      return response.json()
    }
    const travelPreview = fixture !== 'travel-preview' ? undefined : async () => {
      await check()
      await context.addCookies([{ name: 'NEXT_LOCALE', value: 'zh-TW', url: origin }])
      const response = await api('/api/_verify/travel-preview', { method: 'POST' })
      if (!response.ok()) throw Error('Travel fixture unavailable (HTTP ' + response.status() + ')')
      return response.json()
    }
    const close = browser.close.bind(browser)
    browser.close = async (...args) => { try { return await close(...args) } finally { account.release() } }
    browser.once('disconnected', () => account.release())
    await check()
    const ensureSaveSpace = fixture === 'full-slots' ? saveSpaceGuard(check, async (path, options) => {
      const response = await requestFixture(path, options, 'A', true)
      if (!response.ok()) throw Error('Fixture save operation refused ' + response.status())
      return response.json()
    }) : undefined
    return { slot: account.slot, origin, browser, context, page, check, ensureSaveSpace, saveLocales: server.save_locales,
      fixture: { kind: fixture, sha, creatorPack: packId, workers: endpoints, handover, switchAccount, d20Formula, travelPreview }, fixtureApi: api }
  } catch (error) {
    if (browser) await browser.close()
    account.release()
    throw error
  } finally {
    await loginClient?.dispose()
  }
}
