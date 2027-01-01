import test from 'node:test'
import assert from 'node:assert/strict'
import { fixtureMutationAllowed, preparedMutationAllowed, accountSwitchStorage } from '../scripts/doki_fixture_qa.mjs'
import { spawn } from 'node:child_process'
import { createHash, randomBytes } from 'node:crypto'
import { EventEmitter } from 'node:events'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { Server } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { runInNewContext } from 'node:vm'
import {
  qaPlaywright,
  importValidationBody,
  acquireAccount,
  isMutableDraftForUiClear,
  ensureLocalServer,
  ensureReviewDraft,
  ensureRouteRecap,
  ensureStory,
  fetchSameOriginRoute,
  freeDialogue,
  freeReceipt,
  freeRequest,
  freeReviewGuard,
  loopbackCookieHeader,
  openGuestQA,
  openQA,
  prepareFreeStory,
  posixLockDir,
  qaEmail,
  rtcHandshake,
  routeRecapEntry,
  saveSpaceGuard,
  slotLockPath,
  timeBindingProof,
  verifyDeployment,
  verifyHeaderCreateLogin,
} from '../scripts/doki_qa.mjs'

test('import validation creates repeated file parts and rejects path/header injection', async () => {
  const manifest = { id: 'isolated', scenes: [] }
  const body = importValidationBody(manifest, [
    {name:'cover.png',mimeType:'image/png',buffer:Buffer.from('first')},
    {name:'room.webm',mimeType:'video/webm',buffer:Buffer.from('second')},
  ])
  const response = new Response(body.data, {headers:body.headers})
  const form = await response.formData()
  assert.deepEqual(JSON.parse(await form.get('manifest').text()), manifest)
  assert.deepEqual(form.getAll('assets').map(file => file.name), ['cover.png', 'room.webm'])
  assert.equal(await form.getAll('assets')[1].text(), 'second')
  for (const name of ['../bad','bad"\r\nX-Injected: yes','..']) {
    assert.throws(() => importValidationBody(manifest,[{name,mimeType:'image/png',buffer:Buffer.from('x')}]), /Invalid synthetic asset/)
  }
  assert.throws(() => importValidationBody(manifest,[{name:'ok',mimeType:'image/png\r\nX:yes',buffer:Buffer.from('x')}]), /Invalid synthetic asset/)
  assert.throws(() => importValidationBody(manifest,[{name:'ok',mimeType:'image/png',buffer:Buffer.alloc(33*1024*1024)}]), /too large/)
})

test('account switch fixture denies all UI writes without broadening ordinary guards', () => {
  for (const path of ['/api/auth/logout', '/api/auth/email/verify', '/api/home/avatars',
    '/api/game/action', '/api/director/turn/stream', '/api/creator/packs/proj_fixture_owner/v3-framework']) {
    for (const method of ['POST', 'PUT', 'PATCH', 'DELETE']) {
      assert.equal(preparedMutationAllowed('editor-account-switch', path, method, 'proj_fixture_owner'), false)
    }
  }
  assert.equal(fixtureMutationAllowed('/api/auth/logout', 'POST', 'proj_fixture_owner'), false)
  assert.equal(preparedMutationAllowed('handover-with-cards', '/api/game/action', 'POST', 'proj_fixture_owner'), true)
})

test('travel fixture permits only its reset and real gameplay actions without granting other fixture or account writes', () => {
  for (const path of ['/api/_verify/travel-preview', '/api/game/action', '/api/director/turn/stream',
    '/api/director/warm', '/api/game/runtime-incidents']) {
    assert.equal(preparedMutationAllowed('travel-preview', path, 'POST', 'unused'), true)
    for (const method of ['PUT', 'PATCH', 'DELETE']) {
      assert.equal(preparedMutationAllowed('travel-preview', path, method, 'unused'), false)
    }
  }
  for (const path of ['/api/_verify/handover/current', '/api/_verify/d20-formula/pass', '/api/auth/logout',
    '/api/creator/packs/unused/v3-framework', '/api/billing/charges', '/api/game/save', '/api/game/new']) {
    assert.equal(preparedMutationAllowed('travel-preview', path, 'POST', 'unused'), false)
  }
  assert.equal(preparedMutationAllowed('handover-with-cards', '/api/_verify/travel-preview', 'POST', 'unused'), false)
})

test('account switch accepts only isolated identities and stores an atomic product snapshot first', () => {
  for (const session of [null, {}, { session_id: 'a'.repeat(32), user: { id: 1 } },
    { session_id: 'bad', user: { id: 1 }, isolated: true }]) {
    assert.throws(() => accountSwitchStorage(session), /Invalid synthetic account/)
  }
  const session = { session_id: 'a'.repeat(32), user: { id: 1 }, isolated: true }
  const rows = accountSwitchStorage(session)
  assert.equal(rows[0][0], 'dokiworlds:session-snapshot')
  assert.deepEqual(JSON.parse(rows[0][1]), { sessionId: session.session_id, user: session.user })
})

test('prepared fixture writes stay on synthetic game state and the owned draft, excluding publication and billing', () => {
  assert.equal(fixtureMutationAllowed('/api/_verify/d20-formula/pass','POST','fixture'),true)
  assert.equal(fixtureMutationAllowed('/api/_verify/d20-formula/fail','POST','fixture'),true)
  assert.equal(fixtureMutationAllowed('/api/_verify/d20-formula/pass','PUT','fixture'),false)
  assert.equal(fixtureMutationAllowed('/api/_verify/d20-formula/unknown','POST','fixture'),false)
  const pack = 'proj_fixture_owner'
  assert.equal(fixtureMutationAllowed('/api/creator/packs/' + pack + '/generated-fields/chapters', 'PUT', pack), true)
  assert.equal(fixtureMutationAllowed('/api/dsh/authoring/packs/' + pack + '/sync-content', 'POST', pack), true)
  for (const path of ['/api/creator/packs/' + pack + '/publish', '/api/billing/charges',
    '/api/creator/packs/another/generated-fields/chapters']) {
    assert.equal(fixtureMutationAllowed(path, 'PUT', pack), false)
    assert.equal(fixtureMutationAllowed(path, 'POST', pack), false)
  }
  assert.equal(fixtureMutationAllowed('/api/game/save', 'DELETE', pack), false)
})

test('prepared QA rejects unsupported fixtures and mixed live entitlements before opening a server', async () => {
  const run = '00000000-0000-4000-8000-000000000001'
  const sha = 'a'.repeat(40)
  await assert.rejects(openQA('/unused', run, sha, { fixture: 'unknown' }), /Unknown prepared QA fixture/)
  for (const options of [{ reconnect: {} }, { publishedStory: {} }, { freeStoryIssue: run }, { sandboxReload: 'DOKI-207' }]) {
    await assert.rejects(openQA('/unused', run, sha, { fixture: 'handover-with-cards', ...options }),
      /Prepared fixtures require their own isolated environment/)
  }
})

test('time binding proof stays separate from live evidence and rejects drift or a partial run', () => {
  const sha = 'a'.repeat(40)
  const proof = { passed: true, pytest: 5, evidence: 'isolated_executor_only' }
  const output = row => 'evidence /tmp/qa\ntime-binding backend 5\n' + JSON.stringify({
    passed: true, environment: 'isolated', version: { deployed_sha: sha }, cases: { 'time-binding': row },
  }) + '\n'
  assert.deepEqual(timeBindingProof(output(proof), sha),
    { sha, evidence: '/tmp/qa', checks: 5, scope: 'isolated_executor_only' })
  assert.throws(() => timeBindingProof(output(proof), 'b'.repeat(40)), /Invalid isolated/)
  for (const change of [{ pytest: 4 }, { passed: false }, { evidence: 'live' }]) {
    assert.throws(() => timeBindingProof(output({ ...proof, ...change }), sha), /Invalid isolated/)
  }
})

test('creator preparation only renews a spent first story and rechecks the same wallet', async () => {
  const spent = { status: 'used', packId: 'previous' }
  for (const status of ['available', 'held', 'none']) {
    assert.equal(await prepareFreeStory(async () => ({ status }), () => assert.fail('unexpected reset')), status)
  }
  let writes = 0
  const reset = action => {
    assert.equal(action, 'prepare')
    writes++
    return { status: 'reset' }
  }
  const reads = [spent, { status: 'available' }]
  assert.equal(await prepareFreeStory(async () => reads.shift(), reset), 'reset')
  assert.equal(writes, 1)
  assert.equal(reads.length, 0)
  assert.equal(await prepareFreeStory(async () => spent, () => ({ status: 'pending' })), 'pending')
  await assert.rejects(prepareFreeStory(async () => spent, reset), /could not be verified/)
  await assert.rejects(prepareFreeStory(async () => ({ status: 'used' }), reset), /Unknown/)
  assert.equal(writes, 2)
})

test('free story preparation rejects non-creator sessions and unmanaged origins before login', async t => {
  const run = '01234567-1234-1234-1234-0123456789ab'
  const opts = { freeStoryIssue: run }
  await assert.rejects(openQA('.', run, 'a'.repeat(40), opts), /managed local creator/)
  const saved = process.env.MTW_DOKI_QA_ORIGIN
  t.after(() => {
    if (saved === undefined) delete process.env.MTW_DOKI_QA_ORIGIN
    else process.env.MTW_DOKI_QA_ORIGIN = saved
  })
  for (const origin of ['https://dev.aimeng.ai', 'http://127.0.0.1:35178']) {
    process.env.MTW_DOKI_QA_ORIGIN = origin
    await assert.rejects(openQA('.', run, 'a'.repeat(40), { ...opts, creator: true }), /managed local creator/)
  }
})

test('guest and header login helpers require a run before opening a browser', async () => {
  for (const open of [openGuestQA, verifyHeaderCreateLogin]) {
    await assert.rejects(open('.', 'not-a-run', 'a'.repeat(40)), /Invalid QA Run UUID/)
  }
})

test('guest QA isolates only the local Google SDK and keeps the guest sign-in guard', async t => {
  const repo = mkdtempSync(join(tmpdir(), 'mtw-guest-'))
  t.after(() => rmSync(repo, { recursive: true, force: true }))
  const modules = join(repo, 'frontend', 'node_modules')
  mkdirSync(modules, { recursive: true })
  writeFileSync(join(modules, 'playwright.js'), 'module.exports = {}')
  const stub = createRequire(join(repo, 'frontend', 'package.json'))('playwright')
  const sha = 'b'.repeat(40)
  const run = '01234567-1234-1234-1234-0123456789ab'
  const localOrigin = 'http://127.0.0.1:35178'
  const { E2E_GATE_PASSWORD, E2E_AUTH_CODE, MTW_DOKI_QA_ORIGIN, MTW_DOKI_QA_PUBLIC_DEV } = process.env
  t.after(() => {
    for (const [key, value] of Object.entries({ E2E_GATE_PASSWORD, E2E_AUTH_CODE, MTW_DOKI_QA_ORIGIN, MTW_DOKI_QA_PUBLIC_DEV })) {
      if (value === undefined) delete process.env[key]
      else process.env[key] = value
    }
  })
  process.env.E2E_GATE_PASSWORD = 'test-gate'
  delete process.env.MTW_DOKI_QA_PUBLIC_DEV
  process.env.MTW_DOKI_QA_ORIGIN = localOrigin
  delete process.env.E2E_AUTH_CODE
  const routes = new Map()
  let closed = 0
  const context = {
    addCookies(cookies) {
      const url = new URL(process.env.MTW_DOKI_QA_ORIGIN)
      if (!process.env.E2E_GATE_PASSWORD && process.env.MTW_DOKI_QA_PUBLIC_DEV === '1') {
        assert.equal(url.origin, 'https://dev.aimeng.ai')
        assert.deepEqual(cookies, [])
        return
      }
      assert.deepEqual(
        cookies.map(c => [c.domain, c.name, c.value, c.secure]),
        [[url.hostname, 'dokiworlds_pass', 'test-gate', url.protocol === 'https:']],
      )
    },
    request: { async fetch(url) {
      assert.equal(url, process.env.MTW_DOKI_QA_ORIGIN + '/api/deploy-info')
      return { ok: () => true, json: async () => ({ branch: 'dev', commit: sha }) }
    } },
    newPage: () => ({ on() {}, goto: async () => null }),
    route(pattern, handler) { routes.set(pattern, handler) },
  }
  stub.chromium = { launch: async () => ({
    newContext(options) {
      assert.equal(options.storageState, undefined)
      assert.equal(options.baseURL, process.env.MTW_DOKI_QA_ORIGIN)
      routes.clear()
      return context
    },
    close() { closed++ },
  }) }
  const qa = await openGuestQA(repo, run, sha)
  assert.equal(qa.origin, localOrigin)
  await qa.browser.close()
  const guard = routes.get('**/api/auth/**')
  const route = method => guard({ request: () => ({ method: () => method }), continue: () => 'ok', abort: why => why })
  assert.equal(route('GET'), 'ok')
  assert.equal(route('POST'), 'blockedbyclient')
  const client = 'https://accounts.google.com/gsi/client'
  const matches = [...routes.keys()].find(pattern => typeof pattern === 'function')
  assert.ok(matches, 'expected local Google SDK route')
  const intercept = routes.get(matches)
  assert.ok(matches(new URL(client)))
  assert.ok(matches(new URL(client + '?hl=zh-TW')))
  for (const other of [client + '2', 'https://accounts.google.com/gsi/button',
    'https://accounts.google.com.example.org/gsi/client', localOrigin + '/gsi/client']) {
    assert.equal(matches(new URL(other)), false)
  }
  const request = (method, type) => intercept({
    request: () => ({ method: () => method, resourceType: () => type }),
    fulfill: response => response, fallback: () => 'pass',
  })
  assert.equal(await request('POST', 'script'), 'pass')
  assert.equal(await request('GET', 'fetch'), 'pass')
  const response = await request('GET', 'script')
  assert.equal(response.contentType, 'application/javascript')
  const window = {}
  runInNewContext(response.body, { window })
  const id = window.google.accounts.id
  id.initialize({ callback: () => assert.fail('unexpected Google login') })
  id.renderButton({}, { click_listener: () => assert.fail('unexpected click') })

  // The email-login check shares the local SDK stub but must be able to submit the form.
  await assert.rejects(verifyHeaderCreateLogin(repo, run, sha), /homepage unavailable/)
  assert.equal(routes.size, 1)
  assert.ok([...routes.keys()][0](new URL(client)))
  process.env.MTW_DOKI_QA_ORIGIN = 'https://dev.aimeng.ai'
  const remote = await openGuestQA(repo, run, sha)
  await remote.browser.close()
  assert.deepEqual([...routes.keys()], ['**/api/auth/**'])
  await assert.rejects(openGuestQA(repo, run, 'c'.repeat(40)), /deployment does not match/)
  delete process.env.E2E_GATE_PASSWORD
  mkdirSync(join(repo, 'scripts'))
  writeFileSync(join(repo, 'scripts', 'prepare-qa-identities.mjs'),
    `const gate = process.env.E2E_GATE_PASSWORD ?? '${randomBytes(8).toString('hex')}'`)
  await assert.rejects(openGuestQA(repo, run, sha), /Missing dev gate configuration/)
  assert.equal(closed, 5)
  process.env.MTW_DOKI_QA_PUBLIC_DEV = '1'
  const publicDev = await openGuestQA(repo, run, sha)
  assert.equal(publicDev.origin, 'https://dev.aimeng.ai')
  await publicDev.browser.close()
  assert.equal(closed, 6)
  process.env.E2E_GATE_PASSWORD = 'invalid gate'
  await assert.rejects(openGuestQA(repo, run, sha), /Missing dev gate configuration/)
  assert.equal(closed, 7)
})

test('ensureLocalServer restricts explicit origin override to loopback or dev host', t => {
  const prev = process.env.MTW_DOKI_QA_ORIGIN
  t.after(() => {
    if (prev === undefined) delete process.env.MTW_DOKI_QA_ORIGIN
    else process.env.MTW_DOKI_QA_ORIGIN = prev
  })
  process.env.MTW_DOKI_QA_ORIGIN = 'http://127.0.0.1:35179'
  assert.equal(ensureLocalServer(tmpdir(), 'a'.repeat(40)).origin, 'http://127.0.0.1:35179')
  assert.equal(
    rtcHandshake(new URL('https://webrtc2-ap-web-1.agora.io/api/v2/transpond/webrtc?v=2'), 'POST',
      { origin: 'http://127.0.0.1:35179' }, 'http://127.0.0.1:35179'),
    true,
  )
  process.env.MTW_DOKI_QA_ORIGIN = 'https://evil.example.com'
  assert.throws(() => ensureLocalServer('.', 'a'.repeat(40)), /Unsupported QA origin override/)
})

test('ensureLocalServer CLI bridge reuses live instance, releases on browser disconnect and surfaces server errors', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'mtw-cli-srv-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const srvRoot = join(dir, 'srv-root')
  const repo = join(dir, 'repo')
  const sha = 'e'.repeat(40)
  const snapshotFrontend = join(srvRoot, 'snapshots', sha, 'frontend')
  mkdirSync(srvRoot, { recursive: true })
  mkdirSync(join(repo, 'frontend'), { recursive: true })
  // Only the managed snapshot has dependencies; the read-only checkout must not need them.
  mkdirSync(join(snapshotFrontend, 'node_modules'), { recursive: true })
  writeFileSync(join(snapshotFrontend, 'package.json'), '{}')
  writeFileSync(join(snapshotFrontend, 'node_modules', 'playwright.js'), 'module.exports = {}')
  const stub = createRequire(join(snapshotFrontend, 'package.json'))('playwright')

  // Run the HTTP stub in a child process because ensureLocalServer uses synchronous execFileSync.
  const httpChild = spawn(
    process.execPath,
    [
      '--input-type=module',
      '-e',
      `import { createServer } from 'node:http';
       const sha = ${JSON.stringify(sha)};
       const srv = createServer((req, res) => {
         if (req.url === '/api/health') {
           res.writeHead(200, { 'Content-Type': 'application/json' });
           res.end('{"ok":true}');
           return;
         }
         if (req.url === '/api/deploy-info') {
           res.writeHead(200, { 'Content-Type': 'application/json' });
           res.end(JSON.stringify({ available: true, branch: 'dev', commit: sha }));
           return;
         }
         res.writeHead(404);
         res.end();
       });
       srv.listen(0, '127.0.0.1', () => console.log('PORT=' + srv.address().port));
       setTimeout(() => {}, 30000);`,
    ],
    { stdio: ['ignore', 'pipe', 'inherit'] },
  )
  t.after(() => { try { httpChild.kill('SIGKILL') } catch {} })
  const port = await new Promise((resolve, reject) => {
    httpChild.once('exit', code => reject(Error(`http stub exited early: ${code}`)))
    let buf = ''
    httpChild.stdout.on('data', chunk => {
      buf += String(chunk)
      const m = buf.match(/PORT=(\d+)/)
      if (m) resolve(Number(m[1]))
    })
  })
  const nowSec = Date.now() / 1000
  writeFileSync(join(srvRoot, 'state.json'), JSON.stringify({
    version: 1,
    latest_sha: sha,
    instances: {
      [sha]: {
        sha,
        supervisor_pid: process.pid,
        frontend_port: port,
        backend_port: port,
        snapshot_dir: join(srvRoot, 'snapshots', sha),
        started_at: nowSec,
        last_used_at: nowSec,
        leases: {},
      },
    },
  }))

  const prevOrigin = process.env.MTW_DOKI_QA_ORIGIN
  const prevDir = process.env.MTW_DOKI_LOCAL_SERVER_DIR
  const prevGate = process.env.E2E_GATE_PASSWORD
  t.after(() => {
    if (prevOrigin === undefined) delete process.env.MTW_DOKI_QA_ORIGIN
    else process.env.MTW_DOKI_QA_ORIGIN = prevOrigin
    if (prevDir === undefined) delete process.env.MTW_DOKI_LOCAL_SERVER_DIR
    else process.env.MTW_DOKI_LOCAL_SERVER_DIR = prevDir
    if (prevGate === undefined) delete process.env.E2E_GATE_PASSWORD
    else process.env.E2E_GATE_PASSWORD = prevGate
  })
  delete process.env.MTW_DOKI_QA_ORIGIN
  process.env.MTW_DOKI_LOCAL_SERVER_DIR = srvRoot
  delete process.env.E2E_GATE_PASSWORD

  const emitter = new EventEmitter()
  stub.chromium = {
    launch: async () => Object.assign(emitter, {
      newContext: ({ baseURL }) => ({
        addCookies() {},
        request: {
          async fetch(url) {
            assert.equal(url, `${baseURL}/api/deploy-info`)
            return { ok: () => true, json: async () => ({ available: true, branch: 'dev', commit: sha }) }
          },
        },
        newPage: async () => ({}),
        route: async () => {},
      }),
      close: async () => {},
    }),
  }

  const qa = await openGuestQA(repo, '01234567-1234-1234-1234-0123456789ab', sha)
  assert.equal(qa.origin, `http://127.0.0.1:${port}`)
  const activeState = JSON.parse(readFileSync(join(srvRoot, 'state.json'), 'utf8'))
  assert.equal(Object.keys(activeState.instances[sha].leases).length, 1)

  // Simulate abrupt Chromium crash ('disconnected' without browser.close()): lease must be released.
  emitter.emit('disconnected')
  const afterState = JSON.parse(readFileSync(join(srvRoot, 'state.json'), 'utf8'))
  assert.equal(Object.keys(afterState.instances[sha].leases).length, 0)

  // Cold-start outside a Git repository surfaces sanitized Local server error detail.
  assert.throws(
    () => ensureLocalServer(repo, 'f'.repeat(40)),
    /Local DokiWorlds server unavailable \(ValueError: Missing Git repository for local QA/,
  )
})

function saves() {
  return {
    quota: { used: 2, limit: 2 },
    capacity: { free: 2, purchased: 0, bundle: 0, membership: 0 },
    unresolvedSaveCount: 0,
    slots: [{ packId: 'new', slot: 1, status: 'ready', savedAt: '2026-12-21T01:00:00Z', deletionVersion: 'a'.repeat(64) }],
    otherLanguageSaves: [{ packId: 'old', slot: 2, savedAt: '2026-12-21T08:00:00+08:00', deletionVersion: 'b'.repeat(64) }],
  }
}

test('full free QA account removes only the oldest save across languages, then rechecks space', async () => {
  const data = saves()
  let checks = 0, writes = 0
  const ensure = saveSpaceGuard(() => checks++, (path, options) => {
    if (!options) {
      assert.equal(path, '/api/game/slots?allWorlds=true&includeOtherLanguageSaves=true')
      return structuredClone(data)
    }
    assert.equal(checks, 2)
    assert.equal(path, '/api/game/save?packId=old&saveSlot=2')
    assert.deepEqual(options, {method: 'DELETE', data: {confirm: true, deletionVersion: 'b'.repeat(64)}})
    writes++
    data.quota.used--
    data.otherLanguageSaves = []
    return { deleted: true, packId: 'old', slot: 2, quota: data.quota }
  })
  const result = await ensure()
  assert.equal(result.deleted, true)
  assert.equal(result.quota.used, 1)
  assert.equal((await ensure()).deleted, false)
  assert.equal(writes, 1)
})

test('no deletion on identity failure, partial, mixed, ambiguous or changed inventory', async () => {
  for (const change of [
    d => { d.capacity.purchased = 1 }, d => { d.unresolvedSaveCount++ },
    d => { d.otherLanguageSaves = [] }, d => { d.slots[0].savedAt = null },
    d => { d.slots[0].savedAt = '2026-12-21T00:00:00Z' },
    d => { d.slots[0].savedAt = '2026-12-20T00:00:00Z' },
    d => { d.otherLanguageSaves[0].deletionVersion = 'c'.repeat(64) },
    d => { d.quota.used = 1 }, d => { d.quota = null },
  ]) {
    let reads = 0, writes = 0
    const ensure = saveSpaceGuard(() => {}, (_, options) => {
      if (options) writes++
      const d = saves()
      if (++reads === 2) change(d)
      return d
    })
    await assert.rejects(ensure())
    assert.equal(writes, 0)
  }
  await assert.rejects(saveSpaceGuard(() => { throw Error('identity') }, assert.fail)(), /identity/)
})

test('concurrent calls, lost deletion replies and unchanged quota never cause a replay', async () => {
  for (const lost of [true, false]) {
    let writes = 0
    const ensure = saveSpaceGuard(() => {}, (_, options) => {
      if (!options) return saves()
      writes++
      if (lost) throw Error('lost')
      return { deleted: true, packId: 'old', slot: 2, quota: saves().quota }
    })
    await Promise.all([assert.rejects(ensure(), /lost|unconfirmed/), assert.rejects(ensure(), /pending/)])
    await assert.rejects(ensure(), /unconfirmed/)
    assert.equal(writes, 1)
  }
})

test('dialogue settlement requires a matching free receipt in this browser', () => {
  const body = {packId:'p1', feeSource:'launch', amountMax:0}
  const chargeId = 'ch_' + '1'.repeat(24)
  const receipt = {capability:'play.chat', amount:0, paidAmount:0, bonusAmount:0, chargeId,
    status:'reserved', feeSource:'launch', packId:'p1'}
  assert.ok(freeDialogue(receipt, body))
  for (const change of [{amount:1}, {paidAmount:1}, {feeSource:'paid'}, {packId:'p2'}, {capability:'other'}]) {
    assert.ok(!freeDialogue({...receipt, ...change}, body))
  }
  for (const verb of ['settle','release']) {
    const path = '/api/billing/charges/' + chargeId + '/' + verb
    assert.ok(!freeRequest(path, null, new Set([chargeId])))
    assert.ok(freeRequest(path, null, new Set(), new Set([chargeId])))
  }
})

test('only the dev RTC handshake can reach the four exact provider endpoints', () => {
  const headers = { origin: 'https://dev.aimeng.ai' }
  const url = 'https://webrtc2-2.ap.sd-rtn.com/api/v2/transpond/webrtc?v=2'
  for (const host of ['webrtc2-ap-web-1.agora.io', 'webrtc2-ap-web-3.agora.io',
    'webrtc2-2.ap.sd-rtn.com', 'webrtc2-4.ap.sd-rtn.com']) {
    assert.ok(rtcHandshake(new URL(url.replace('webrtc2-2.ap.sd-rtn.com', host)), 'POST', headers))
  }
  for (const other of [url + '&more=1', url.replace('https:', 'http:'), url.replace('.com', '.com.example'),
    url.replace('webrtc?', 'other?'), url.replace('.com', '.com:444')]) {
    assert.ok(!rtcHandshake(new URL(other), 'POST', headers))
  }
  assert.ok(!rtcHandshake(new URL(url), 'PUT', headers))
  const config = new URL('https://cds-ap-web-1.agora.io/api/v1?action=config')
  assert.ok(rtcHandshake(config, 'POST', headers))
  config.search = '?action=other'
  assert.ok(!rtcHandshake(config, 'POST', headers))
  assert.ok(!rtcHandshake(new URL(url), 'POST', {}))
  assert.ok(!rtcHandshake(new URL(url), 'POST', {...headers, authorization: 'unexpected'}))
})

test('a live trial requires a confirmed zero-cost reservation', () => {
  const receipt = {trial:true, hold:0, held:0, perMinute:0, charged:0, status:'reserved', chargeId:'ch_fef1'}
  assert.ok(freeReceipt(receipt))
  for (const change of [{trial:false}, {charged:1}, {held:1}, {status:'released'}, {perMinute:1}, {chargeId:''}]) {
    assert.ok(!freeReceipt({...receipt, ...change}))
  }
})

test('project story settings select the source and protect its gameplay draft', async () => {
  const catalog = { gameplay: { en: ['sample_en', 'Sample'] } }
  const draft = { ownerUserId: '42', packId: 'draft', title: 'QA · Sample', visibility: 'private',
    currentVersion: { status: 'draft' }, versionKind: 'draft', published: false, draftVersionId: '1' }
  let created = false
  const api = async (path, opts) => {
    if (path === '/api/studio/projects') return { projects: created ? [draft] : [] }
    if (path === '/api/plaza') return { market: [{ title: 'Sample', language: 'en', packId: 'sample_en', playable: true }] }
    if (path === '/api/creator/packs/summary') return [draft]
    assert.equal(path, '/api/studio/projects/fork')
    assert.deepEqual(opts.data, { templatePackId: 'sample_en', title: draft.title })
    created = true
  }
  assert.deepEqual(await ensureStory('en', 42, api, { catalog }), { packId: 'draft', title: 'QA · Sample' })
  assert.equal(isMutableDraftForUiClear([draft], 'draft', '1', catalog), false)
  await assert.rejects(ensureStory('zh', 42, api, { catalog }), /Unknown QA story source/)
})

test('both languages reuse one private draft even after a lost fork response', async () => {
  const projects = []
  let posts = 0
  let delayed = true
  const api = async (path, opts) => {
    if (path === '/api/studio/projects' && posts === 1 && delayed) {
      delayed = false
      return {projects:[]}
    }
    if (path === '/api/studio/projects') return { projects }
    if (path === '/api/plaza') return { market: [
      { title: 'Escape from Manhattan', language: 'en', packId: 'escape_manhattan_en', playable: true },
      { title: '奪回我的週末', language: 'zh-TW', packId: 'creator_6ff052c3fa29effcf2c215f7bf1cef3a', playable: true },
    ] }
    if (path === '/api/creator/packs/summary') {
      return projects.map(p => ({ ...p, published: false, versionKind: 'draft' }))
    }
    assert.equal(path, '/api/studio/projects/fork')
    assert.equal(opts.method, 'POST')
    projects.push({ packId: 'target-' + ++posts, title: opts.data.title, ownerUserId: '42',
      visibility: 'private', currentVersion: {status: 'draft'} })
    throw Error('lost response')
  }
  for (const locale of ['en', 'zh']) {
    const draft = await ensureStory(locale, 42, api)
    assert.deepEqual(await ensureStory(locale, 42, api), draft)
    await assert.rejects(ensureStory(locale, 99, api), /unsafe/)
  }
  projects[0].visibility = 'public'
  await assert.rejects(ensureStory('en', 42, api), /unsafe/)
  projects.push(projects[1])
  await assert.rejects(ensureStory('zh', 42, api), /Ambiguous/)
  await assert.rejects(ensureStory('ja', 42, api), /Unknown/)
  assert.equal(posts, 2)
})

test('route recap matches one private version, named parallel branches and an unused preview slot without writes', async () => {
  const packId = 'proj_' + 'a'.repeat(16)
  const versionId = 'pv_' + 'b'.repeat(32)
  const id = 'playtest_' + versionId
  const draft = {packId, title:'QA · The Rescue Window'}
  const entry = {sourcePackId:packId, packId:id, versionId}
  const slot = {packId:id, slot:6, status:'empty', canCreate:true}
  const node = {node_role:'objective', id:'start', objective:'Find proof', automatic_transitions:[
    {id:'a',to:'next',reason:'Follow the trail'}, {id:'b',to:'next',reason:'Ask the guard'},
  ]}
  const quest = {kind:'quest', id:'main', v3_native:true, giver_id:'giver', nodes:[node]}
  const next = {title:'Next',npc_ids:['giver'],room_ids:['tower'],npc_positions:[{npc_id:'giver',room_id:'tower'}]}
  const pack = {packId, manifest:{actionRulesVersion:3,story_chapters:{chapters:[
    {title:'First',recap:'Done',main_quest_ids:['main']}, next,
  ]}}, entities:[quest,{kind:'npc', id:'giver',name:'Guard'},{kind:'room',id:'tower',name:'Tower'}]}
  const calls = {
    ['/api/game/owner-playtest?packId='+packId]:{versionId,published:false},
    ['/api/game/playtest-content?packId='+id]:{pack,entry},
    ['/api/game/playtest-entry?packId='+id]:{...entry,listing:{quota:null,slots:[{...slot,slot:1,status:'ready'},slot]}},
  }
  const read = async (path, options) => {
    assert.equal(options, undefined)
    assert.ok(Object.hasOwn(calls,path))
    return calls[path]
  }
  const result = await routeRecapEntry(draft,read)
  assert.equal(result.path,'/create/playtest/'+versionId+'?packId='+packId+'&entry=works&saveSlot=6')
  assert.deepEqual(result.routes,[{id:'a',label:'Follow the trail'},{id:'b',label:'Ask the guard'}])
  assert.equal(result.npc,'Guard')
  assert.equal(result.nextRoom,'Tower')
  assert.equal(result.nextRoomId,'tower')
  assert.equal(result.npcId,'giver')
  let checks = 0
  for (const [lang,title] of [['en','QA · The Rescue Window'],['zh','QA · 奪回我的週末']]) {
    const project = {packId,title,ownerUserId:'42',visibility:'private',currentVersion:{status:'draft'}}
    calls['/api/studio/projects'] = {projects:[project]}
    calls['/api/creator/packs/summary'] = [{...project,versionKind:'draft',published:false}]
    assert.equal((await ensureRouteRecap(lang,42,read,()=>checks++)).title,title)
  }
  assert.equal(checks,2)
  await assert.rejects(ensureRouteRecap('fr',42,read,assert.fail),/Unknown/)
  const listing = calls['/api/game/playtest-entry?packId='+id].listing
  for (const [obj,change] of [
    [entry,{sourcePackId:'other'}], [pack,{packId:'other'}], [listing,{quota:{used:10,limit:10}}],
    [slot,{status:'ready'}], [slot,{canCreate:false}], [listing,{slots:[slot,slot]}],
    [quest,{v3_native:false}], [node.automatic_transitions[1],{to:'other'}],
    [next,{npc_positions:[]}], [next,{npc_ids:[]}], [next,{room_ids:[]}],
    [pack.manifest.story_chapters,{playable_chapter_count:1}],
    [node.automatic_transitions[1],{reason:'Follow the trail'}], [node.automatic_transitions[1],{status:'completed'}],
  ]) {
    const before = {...obj}
    Object.assign(obj,change)
    await assert.rejects(routeRecapEntry(draft,read))
    for (const key of Object.keys(change)) delete obj[key]
    Object.assign(obj,before)
  }
})

function reviewAccount(lang) {
  const en = lang === 'en'
  const source = { packId: en ? 'creator_13d69a1afb2207b2040338c460a2d401' : 'creator_c83880dffc6238ef53005de7f4bfc802',
    title: en ? 'The Rescue Window' : '孤燈疑潮', language: en ? 'en' : 'zh-TW', playable: true }
  const packId = 'proj_0123456789abcdef'
  const project = { packId, title: 'QA V3 · ' + source.title, visibility: 'private', ownerUserId: '42',
    currentVersion: { status: 'draft' } }
  const projects = []
  const frame = { baseline: 'token', editable: true, actionRulesVersion: 3, toolFramework: {
    tools: [{id:'original'}], lootPools: [{roomId:'room_1', stock: { [en ? 'tea_flask' : 'hot_soup']: 2 }}],
  } }
  const preview = { packId, canEdit: true, published: false, visibility: 'private', versionKind: 'draft',
    actionRulesVersion: 3, manifest: {} }
  const writes = []
  const api = async (path, options) => {
    if (options?.method) writes.push(options.method)
    if (path === '/api/studio/projects') return { projects }
    if (path === '/api/plaza') return { market: [source] }
    if (path === '/api/studio/projects/fork') {
      assert.deepEqual(options.data, { templatePackId: source.packId, title: project.title })
      projects.push(project)
      throw Error('lost fork response')
    }
    if (path === '/api/creator/packs/summary') return [{...project, versionKind:'draft', published:false}]
    if (path === '/api/creator/packs/' + packId + '/deck-preview') return preview
    assert.equal(path, '/api/creator/packs/' + packId + '/v3-framework')
    if (!options) return structuredClone(frame)
    assert.equal(options.data.baseline, 'token')
    frame.toolFramework = options.data.toolFramework
    preview.manifest = structuredClone(frame.toolFramework)
    throw Error('lost save response')
  }
  const prepare = (check = () => {}) => ensureReviewDraft(lang, 42, api, check)
  return { projects, project, preview, frame, writes, prepare }
}

test('review drafts compile linked editable tools once per language and survive lost responses', async () => {
  for (const lang of ['en', 'zh']) {
    const { prepare, frame, preview, writes } = reviewAccount(lang)
    const result = await prepare()
    assert.deepEqual(await prepare(), result)
    assert.equal(result.to, 'qa_supply_take')
    assert.equal(result.toolCount, 3)
    assert.equal(frame.toolFramework.tools[0].id, 'original')
    assert.equal(frame.toolFramework.tools[1].pressOnToolId, result.to)
    preview.manifest.tools[2].revealBeat = 'stale'
    await assert.rejects(prepare(), /partial fixture/)
    assert.deepEqual(writes, ['POST', 'PUT'])
  }
})

test('do not seed ambiguous, public, read-only, partial or stale drafts', async () => {
  for (const change of [
    d => d.projects.push(d.project), d => { d.project.ownerUserId = '7' },
    d => { d.project.visibility = 'public' }, d => { d.preview.published = true },
    d => { d.frame.editable = false }, d => { d.frame.baseline = '' },
    d => { d.frame.toolFramework.tools.push({id:'qa_supply_take'}) },
    d => { d.preview.canEdit = false }, d => { d.frame.toolFramework.lootPools = [] },
  ]) {
    const d = reviewAccount('en')
    d.projects.push(d.project)
    change(d)
    await assert.rejects(d.prepare())
    assert.deepEqual(d.writes, [])
  }
  const d = reviewAccount('zh')
  await assert.rejects(d.prepare(() => { throw Error('changed deployment') }), /changed deployment/)
  assert.deepEqual(d.writes, [])
})

test('text checkpoint requires this run, free entitlement, exact stage, pack and method', async () => {
  const key = '12345678-1234-1234-1234-123456789abc'
  const packId = 'creator_playtest_' + createHash('sha256').update('42:' + key).digest('hex').slice(0,32)
  const path = '/api/creator/packs/' + packId + '/generation-checkpoint'
  const row = {packId, status:'review', reviewStage:'story'}
  const body = {stage:'story', payload:{toolFramework:{}}}
  const waiver = {packId, status:'used'}
  const create = (w = waiver, entries = [row]) => freeReviewGuard(42, () => w, () => entries)
  const guard = create()
  await assert.rejects(guard.approve(path, 'PATCH', body))
  guard.arm(key)
  assert.throws(() => guard.arm(key))
  for (const args of [[path,'POST',body], [path + '/regenerate','PATCH',body],
    [path.replace(packId, 'other'),'PATCH',body], [path,'PATCH',{...body, stage:'cover'}],
    [path,'PATCH',{...body, regenerate:true}]]) await assert.rejects(guard.approve(...args))
  await guard.approve(path, 'PATCH', body)
  await assert.rejects(guard.approve(path, 'PATCH', body))
  for (const denied of [create(null), create({...waiver, packId:'other'}), create({...waiver,status:'available'}),
    create(waiver, []), create(waiver, [row,row]), create(waiver, [{...row,reviewStage:'source'}]),
    create(waiver, [{...row,status:'pending'}])]) {
    denied.arm(key)
    await assert.rejects(denied.approve(path,'PATCH',body))
  }
  // A failed server check rolls back the stage reservation so approval succeeds once ready.
  let current = { ...row, status: 'pending', reviewStage: null }
  const retrying = freeReviewGuard(42, () => waiver, () => [current])
  retrying.arm(key)
  await assert.rejects(retrying.approve(path, 'PATCH', body), /stage mismatch/)
  current = row
  await retrying.approve(path, 'PATCH', body)
})

test('free review resume allows text checkpoint continuation once per step and blocks retries or paid options', async () => {
  const key = '12345678-1234-1234-1234-123456789abc'
  const packId = 'creator_playtest_' + createHash('sha256').update('42:' + key).digest('hex').slice(0, 32)
  const path = '/api/creator/packs/' + packId + '/resume/stream'
  let entry = { packId, status: 'pending', resumable: true, reviewStage: null, error: null, checkpointStep: 'chapters' }
  const waiver = { packId, status: 'used' }
  const create = (w = waiver, getEntries = () => [entry]) => freeReviewGuard(42, () => w, getEntries)
  const guard = create()
  await assert.rejects(guard.resume(path, 'POST', { 'X-Doki-Start-Mode': 'continue_review' }, { autoApprove: false }))
  guard.arm(key)
  await guard.resume(path, 'POST', { 'X-Doki-Start-Mode': 'continue_review' }, { autoApprove: false, reviewPolicy: 'milestones' })
  // Second resume at the same checkpoint step is rejected to prevent retry loops.
  await assert.rejects(guard.resume(path, 'POST', { 'X-Doki-Start-Mode': 'continue_review' }, { autoApprove: false }))
  // Advancing to subsequent text checkpoints (with omitted X-Doki-Start-Mode or continue_review) is allowed.
  entry = { ...entry, checkpointStep: 'characters' }
  await guard.resume(path, 'POST', {}, { autoApprove: false })
  entry = { ...entry, checkpointStep: 'story' }
  await guard.resume(path, 'POST', { 'x-doki-start-mode': 'continue_review' }, null)

  // Concurrent resume calls are serialized/rejected while a verification is in flight.
  let releaseResume
  const slowResume = freeReviewGuard(
    42,
    () => new Promise(resolve => { releaseResume = () => resolve(waiver) }),
    () => [{ packId, status: 'pending', resumable: true, reviewStage: null, error: null, checkpointStep: 'chapters' }],
  )
  slowResume.arm(key)
  const firstResume = slowResume.resume(path, 'POST', {}, { autoApprove: false })
  await assert.rejects(slowResume.resume(path, 'POST', {}, { autoApprove: false }), /Paid retries/)
  releaseResume()
  await firstResume

  for (const args of [
    [path, 'GET', {}, {}],
    [path.replace('/resume/stream', '/resume'), 'POST', {}, {}],
    [path.replace(packId, 'other'), 'POST', {}, {}],
    [path, 'POST', { 'X-Doki-Start-Mode': 'restart_stage' }, { autoApprove: false }],
    [path, 'POST', { 'X-Card-Confirmation': 'tok-1' }, { autoApprove: false }],
    [path, 'POST', {}, { autoApprove: false, extra: 1 }],
    [path, 'POST', {}, { qaFaults: ['speech_retry_wait'] }],
    [path, 'POST', {}, { reviewPolicy: 'unknown' }],
  ]) {
    const fresh = create(waiver, () => [{ packId, status: 'pending', resumable: true, reviewStage: null, error: null, checkpointStep: 'chapters' }])
    fresh.arm(key)
    await assert.rejects(fresh.resume(...args), /Paid retries/)
  }

  for (const badRow of [
    { ...entry, status: 'failed', error: 'boom' },
    { ...entry, status: 'review', reviewStage: 'chapters' },
    { ...entry, resumable: false },
    { ...entry, error: 'partial' },
    { ...entry, checkpointStep: 'assembled' },
    { ...entry, checkpointStep: 'images' },
    { ...entry, checkpointStep: 'published' },
  ]) {
    const fresh = create(waiver, () => [badRow])
    fresh.arm(key)
    await assert.rejects(fresh.resume(path, 'POST', {}, { autoApprove: false }), /Paid retries/)
  }
})

test('free review adopt binds only a server-verified paused ephemeral playtest and blocks other packs', async () => {
  const packId = 'creator_playtest_' + 'a'.repeat(32)
  const waiver = { packId, status: 'used' }
  let entry = { packId, status: 'pending', resumable: true, reviewStage: null, error: null, checkpointStep: 'chapters' }
  const guard = freeReviewGuard(42, () => waiver, () => [entry])
  assert.equal(await guard.adopt(), packId)
  assert.throws(() => guard.arm('12345678-1234-1234-1234-123456789abc'))
  await guard.resume('/api/creator/packs/' + packId + '/resume/stream', 'POST', {}, { autoApprove: false })
  await assert.rejects(
    guard.resume('/api/creator/packs/creator_playtest_' + 'b'.repeat(32) + '/resume/stream', 'POST', {}, { autoApprove: false }),
    /Paid retries/,
  )
  entry = { packId, status: 'review', resumable: true, reviewStage: 'story', error: null, checkpointStep: 'story' }
  await guard.approve('/api/creator/packs/' + packId + '/generation-checkpoint', 'PATCH', { stage: 'story', payload: { toolFramework: {} } })

  // arm() cannot race with an in-flight adopt().
  let releaseAdopt
  const racing = freeReviewGuard(
    42,
    () => new Promise(resolve => { releaseAdopt = () => resolve(waiver) }),
    () => [{ packId, status: 'pending', resumable: true, reviewStage: null, error: null, checkpointStep: 'chapters' }],
  )
  const pendingAdopt = racing.adopt()
  assert.throws(() => racing.arm('12345678-1234-1234-1234-123456789abc'), /Invalid free story confirmation/)
  releaseAdopt()
  assert.equal(await pendingAdopt, packId)

  for (const [badWaiver, badEntries] of [
    [{ status: 'available' }, [entry]],
    [{ packId: 'proj_0123456789abcdef', status: 'used' }, [{ ...entry, packId: 'proj_0123456789abcdef' }]],
    [waiver, [{ ...entry, status: 'failed', error: 'err' }]],
    [waiver, [{ ...entry, status: 'review', reviewStage: 'cover', checkpointStep: 'images' }]],
    [waiver, [{ ...entry, status: 'pending', resumable: false, checkpointStep: 'chapters', reviewStage: null }]],
    [waiver, [{ ...entry, status: 'pending', checkpointStep: 'assembled', reviewStage: null }]],
  ]) {
    await assert.rejects(freeReviewGuard(42, () => badWaiver, () => badEntries).adopt())
  }
})

function testSlotPathFactory(t) {
  const tag = `mtw-doki-qa-test-${process.pid}-${randomBytes(4).toString('hex')}`
  if (process.platform === 'win32') return slot => `\\\\.\\pipe\\${tag}-${slot}`
  const dir = mkdtempSync(join(tmpdir(), 'mtw-slot-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  return slot => join(dir, `s${slot}.sock`)
}

test('slotLockPath uses OS IPC endpoints instead of TCP ports', () => {
  for (const slot of [1, 2, 3]) {
    assert.match(slotLockPath(slot, { platform: 'win32' }), new RegExp(`^\\\\\\\\\\.\\\\pipe\\\\mtw-doki-qa-[0-9a-f]{12}-${slot}$`))
    assert.match(slotLockPath(slot, { platform: 'linux', dir: '/tmp/mtw-test' }), new RegExp(`mtw-doki-qa-[0-9a-f]{12}-${slot}\\.sock$`))
  }
  for (const invalid of [0, 4, undefined, '1']) {
    assert.throws(() => slotLockPath(invalid), /Unknown QA account/)
  }
})

test('Python verifies the live account lock for the exact Run and request, including at reset', async t => {
  const lockPath = testSlotPathFactory(t)
  const account = await acquireAccount({ slot: 1, lockPath, runId: 'run', issue: 'issue' })
  t.after(() => account.release())
  const request = { run: 'run', issue: 'issue', action: 'prepare', user: '42', slot: 1, pid: process.pid,
    repo: 'QA 测试', sha: 'a'.repeat(40), lease: 'active' }
  const verify = input => new Promise((resolve, reject) => {
    const program = `
import json, os, sys
sys.path.insert(0, os.getcwd())
import doki_story
doki_story.slot_endpoint = lambda slot: sys.argv[1]
request = json.load(sys.stdin)
doki_story.verify_slot(request)
for change in (dict(run='different'), dict(lease='different'), dict(user='43'), dict(slot=2), dict(action='evidence')):
    try:
        doki_story.verify_slot(dict(request, **change))
    except ValueError:
        continue
    raise AssertionError("wrong request accepted")
doki_story.verify_slot(request)
`
    const child = spawn(process.env.MTW_PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
      ['-I', '-B', '-X', 'utf8', '-c', program, lockPath(1)],
      { cwd: new URL('../scripts/', import.meta.url), stdio: ['pipe', 'ignore', 'inherit'], timeout: 10000 })
    child.on('error', reject)
    child.stdin.on('error', reject)
    child.on('close', code => code === 0 ? resolve() : reject(Error('lock check failed: ' + code)))
    child.stdin.end(input)
  })
  await account.withStoryRequest(request, verify)
  for (const change of [{ slot: 2 }, { run: 'different' }, { issue: 'different' }, { pid: process.pid + 1 }]) {
    await assert.rejects(account.withStoryRequest({ ...request, ...change }, verify), /slot ownership/)
  }
  account.release()
  await assert.rejects(account.withStoryRequest(request, verify), /slot ownership/)
})

test('fixed dev emails are reused after release and never shared concurrently', async t => {
  // Retain real exclusive OS IPC locks without competing with live QA browsers on this machine.
  const listen = Server.prototype.listen
  const redirected = testSlotPathFactory(t)
  const expectedPattern = process.platform === 'win32'
    ? /^\\\\\.\\pipe\\mtw-doki-qa-[0-9a-f]{12}-([123])$/
    : /mtw-doki-qa-[0-9a-f]{12}-([123])\.sock$/
  t.mock.method(Server.prototype, 'listen', function (options, ready) {
    assert.equal(options.port, undefined)
    assert.equal(options.host, undefined)
    assert.equal(options.exclusive, true)
    const match = options.path?.match(expectedPattern)
    assert.ok(match, `unexpected slot lock path: ${options.path}`)
    return listen.call(this, { ...options, path: redirected(Number(match[1])) }, ready)
  })
  const pool = []
  try {
    for (let n = 0; n < 3; n++) pool.push(await acquireAccount())
    assert.equal(new Set(pool.map(a => a.email)).size, 3)
    await assert.rejects(acquireAccount, /busy/)
    const first = pool.shift()
    first.release()
    first.release() // idempotent double release
    pool.push(await acquireAccount())
    assert.equal(pool.at(-1).email, first.email)
    assert.match(first.email, /^qa-mtw-dev-.*@e2e\.dokiworlds\.local$/)
    for (const invalid of [undefined, 'personal@example.org', 4]) assert.throws(() => qaEmail(invalid))
  } finally {
    for (const slot of pool) slot.release()
  }
})

test('only free gameplay requests and the verified live trial can proceed', () => {
  const trials = new Set(['ch_fef1'])
  const allows = (path, body) => freeRequest('/api/billing/' + path, body, trials)
  assert.ok(allows('play-chat/quote'))
  assert.ok(allows('play-chat/reserve', {amountMax:0, feeSource:'launch'}))
  assert.ok(allows('live-chat/reserve', {expectedFree:true}))
  assert.ok(allows('live-chat/ch_fef1/settle'))
  assert.ok(!allows('live-chat/ch_dead/tick'))
  assert.ok(!allows('live-chat/reserve', {expectedFree:false}))
  assert.ok(!allows('play-chat/reserve', {amountMax:2, feeSource:'free'}))
  assert.ok(!allows('play-chat/reserve', {amountMax:0, feeSource:'diamond'}))
  assert.ok(!allows('topup'))
  assert.ok(!allows('orders'))
  assert.ok(!freeRequest('/api/ops/config', null, trials))
})

test('refuse to sign in on the wrong branch or build', () => {
  const sha = 'a'.repeat(40)
  const dev = {branch: 'dev', commit: sha.slice(0, 12)}
  verifyDeployment(dev, sha)
  for (const change of [{branch: 'master'}, {commit: 'a'}, {commit: 'b'.repeat(12)}]) {
    assert.throws(() => verifyDeployment({...dev, ...change}, sha))
  }
  assert.throws(() => verifyDeployment(dev, dev.commit))
})

test('reconnect waits only for the requested slot even when earlier slots are free', async t => {
  const lockPath = testSlotPathFactory(t)
  const held = await acquireAccount({ slot: 2, lockPath })
  t.after(() => held.release())
  assert.equal(held.slot, 2)
  assert.equal(held.email, qaEmail(2))
  await assert.rejects(acquireAccount({ slot: 2, lockPath }), /slot 2 is busy/)
  const other = await acquireAccount({ lockPath })
  assert.equal(other.slot, 1)
  other.release()
  setTimeout(() => held.release(), 60)
  const next = await acquireAccount({ slot: 2, waitMs: 1000, pollMs: 25, lockPath })
  t.after(() => next.release())
  assert.equal(next.slot, 2)
  assert.equal(next.email, held.email)
})

test('ordinary QA continuation narrows slot choice and cannot override special sessions', async () => {
  const open = options => openQA('.', '01234567-1234-1234-1234-0123456789ab', 'a'.repeat(40), options)
  for (const resumeSlot of [null, '1', 0, 4, 1.5]) {
    await assert.rejects(open({ resumeSlot }), /Unknown QA account/)
  }
  for (const key of ['creator', 'reconnect', 'publishedStory', 'freeStoryIssue', 'sandboxReload', 'fixture', 'candidate', 'originalSaveIssue']) {
    await assert.rejects(open({ resumeSlot: 2, [key]: true }), /Cannot mix ordinary QA continuation/)
  }
})

test('invalid reconnect options fail before locking accounts or opening the server', async () => {
  const packId = 'creator_playtest_' + 'a'.repeat(32)
  const open = options => openQA('.', '01234567-1234-1234-1234-0123456789ab', 'a'.repeat(40), options)
  for (const slot of [null, 0, -1, 1.5, 4, '2', true, [2]]) {
    await assert.rejects(acquireAccount({ slot, lockPath: () => assert.fail('unexpected lock') }), /Unknown QA account/)
    await assert.rejects(open({ reconnect: { slot, packId } }), /Unknown QA account/)
  }
  for (const reconnect of [null, {}, { packId }, { slot: 2 }, { slot: 2, packId: '../other' },
    { slot: 2, packId: [packId] }, { slot: 2, packId: packId + '/status' }]) {
    await assert.rejects(open({ reconnect }), /Invalid QA reconnect|Unknown QA account/)
  }
  await assert.rejects(open({ creator: true, reconnect: { slot: 2, packId } }), /Invalid QA reconnect/)
})

test('acquireAccount waits briefly and acquires a slot released within waitMs', async t => {
  const lockPath = testSlotPathFactory(t)
  const held = [
    await acquireAccount({ lockPath }),
    await acquireAccount({ lockPath }),
    await acquireAccount({ lockPath }),
  ]
  try {
    await assert.rejects(
      () => acquireAccount({ waitMs: 0, lockPath }),
      /All dedicated dev QA account slots are busy/,
    )
    setTimeout(() => held[1].release(), 60)
    const acquired = await acquireAccount({ waitMs: 800, pollMs: 25, lockPath })
    try {
      assert.equal(acquired.slot, held[1].slot)
    } finally {
      acquired.release()
    }
  } finally {
    for (const h of held) h.release()
  }
})

test('OS releases slot lock immediately when a holding process is killed', async t => {
  const lockPath = testSlotPathFactory(t)
  const slot1Path = lockPath(1)
  const child = spawn(
    process.execPath,
    [
      '--input-type=module',
      '-e',
      `import { createServer } from 'node:net';
       const s = createServer(sock => sock.destroy());
       s.listen({ path: ${JSON.stringify(slot1Path)}, exclusive: true }, () => console.log('LOCKED'));
       setTimeout(() => {}, 30000);`,
    ],
    { stdio: ['ignore', 'pipe', 'inherit'] },
  )
  t.after(() => { try { child.kill('SIGKILL') } catch {} })
  await new Promise((resolve, reject) => {
    child.once('exit', code => reject(Error(`child exited early: ${code}`)))
    child.stdout.on('data', chunk => {
      if (String(chunk).includes('LOCKED')) resolve()
    })
  })
  const other = await acquireAccount({ lockPath })
  try {
    assert.equal(other.slot, 2)
  } finally {
    other.release()
  }
  child.kill('SIGKILL')
  await new Promise(resolve => child.once('exit', resolve))
  const reclaimed = await acquireAccount({ waitMs: 500, pollMs: 25, lockPath })
  try {
    assert.equal(reclaimed.slot, 1)
  } finally {
    reclaimed.release()
  }
})

test('posixLockDir falls back to short /tmp directory when TMPDIR approaches Unix socket SUN_PATH limit', t => {
  const shortBase = mkdtempSync(join(tmpdir(), 'qa-s-'))
  const fallbackBase = mkdtempSync(join(tmpdir(), 'qa-f-'))
  t.after(() => {
    rmSync(shortBase, { recursive: true, force: true })
    rmSync(fallbackBase, { recursive: true, force: true })
  })
  const shortDir = posixLockDir({ baseTmp: shortBase, fallbackTmp: fallbackBase, maxBytes: 512 })
  assert.ok(shortDir.startsWith(shortBase))
  const longBase = join(shortBase, 'very_long_macos_tmpdir_segment_'.repeat(4))
  const fallbackDir = posixLockDir({ baseTmp: longBase, fallbackTmp: fallbackBase })
  assert.ok(fallbackDir.startsWith(fallbackBase))
  assert.ok(fallbackDir.includes('mtw-doki-qa-'))
})

test('loopbackCookieHeader merges matching __Secure- and gate cookies only on loopback HTTP paths', async () => {
  const origin = 'http://127.0.0.1:35178'
  const cookies = [
    { name: 'dokiworlds_pass', value: 'gate', domain: '127.0.0.1', path: '/', secure: false, expires: -1 },
    { name: '__Secure-doki_session_abc', value: 'tok-live', domain: '127.0.0.1', path: '/api', secure: true, expires: -1 },
    { name: '__Secure-expired', value: 'tok-old', domain: '127.0.0.1', path: '/api', secure: true, expires: 100 },
    { name: '__Secure-other-host', value: 'tok-bad', domain: 'dev.aimeng.ai', path: '/api', secure: true, expires: -1 },
  ]
  const client = { async storageState() { return { cookies } } }

  // Remote HTTPS lets Playwright send secure cookies natively.
  assert.equal(await loopbackCookieHeader(client, 'https://dev.aimeng.ai', '/api/auth/me', {}, 500), null)
  // Non-/api path has no matching secure cookie; avoid leaking /api session cookie.
  assert.equal(await loopbackCookieHeader(client, origin, '/create/works', {}, 500), null)
  assert.equal(await loopbackCookieHeader(client, origin, '/apiv2/other', {}, 500), null)
  // Cross-origin path smuggling is refused.
  assert.equal(await loopbackCookieHeader(client, origin, 'https://evil.example/api/auth/me', {}, 500), null)
  // Matching /api path (including query string) orders longer path first and skips expired/other-host cookies.
  assert.equal(
    await loopbackCookieHeader(client, origin, '/api/billing/me?includeCatalog=false', {}, 500),
    '__Secure-doki_session_abc=tok-live; dokiworlds_pass=gate',
  )
  // Caller-supplied Cookie entries take precedence without duplicate names.
  assert.equal(
    await loopbackCookieHeader(client, origin, '/api/auth/me', { cookie: 'dokiworlds_pass=override; extra=1' }, 500),
    'dokiworlds_pass=override; extra=1; __Secure-doki_session_abc=tok-live',
  )
})

test('fetchSameOriginRoute restores Sec-Fetch-Site only for same-origin requests and drops HTTP/2 pseudo-headers', async () => {
  const origin = 'http://127.0.0.1:35178'
  const seen = []
  const mkRoute = (url, allHeaders) => ({
    request: () => ({ url: () => url, allHeaders: async () => allHeaders, headers: () => allHeaders }),
    fetch: async opts => { seen.push(opts); return { status: () => 200 } },
  })

  await fetchSameOriginRoute(
    mkRoute(origin + '/api/billing/play-chat/reserve', {
      ':method': 'POST',
      ':path': '/api/billing/play-chat/reserve',
      origin,
      authorization: 'DokiSession abc',
      cookie: '__Secure-doki_session_abc=tok',
    }),
    origin,
  )
  assert.deepEqual(seen.at(-1), {
    maxRedirects: 0,
    headers: {
      origin,
      authorization: 'DokiSession abc',
      cookie: '__Secure-doki_session_abc=tok',
      'sec-fetch-site': 'same-origin',
    },
  })

  // Existing Sec-Fetch-Site is never overwritten.
  await fetchSameOriginRoute(
    mkRoute(origin + '/api/billing/play-chat/reserve', { origin, 'Sec-Fetch-Site': 'cross-site' }),
    origin,
  )
  assert.equal(seen.at(-1).headers['Sec-Fetch-Site'], 'cross-site')
  assert.equal(seen.at(-1).headers['sec-fetch-site'], undefined)

  // Mismatched Origin header or cross-origin URL never gets forged same-origin Fetch Metadata or loopback cookies.
  const jarClient = {
    async storageState() {
      return {
        cookies: [
          { name: 'dokiworlds_pass', value: 'gate', domain: '127.0.0.1', path: '/', secure: false, expires: -1 },
          { name: '__Secure-doki_session_abc', value: 'tok-live', domain: '127.0.0.1', path: '/api', secure: true, expires: -1 },
        ],
      }
    },
  }
  await fetchSameOriginRoute(
    mkRoute(origin + '/api/billing/play-chat/reserve', { origin, authorization: 'DokiSession abc' }),
    origin,
    jarClient,
  )
  assert.equal(seen.at(-1).headers['sec-fetch-site'], 'same-origin')
  assert.equal(seen.at(-1).headers.cookie, '__Secure-doki_session_abc=tok-live; dokiworlds_pass=gate')

  await fetchSameOriginRoute(
    mkRoute(origin + '/api/billing/play-chat/reserve', { origin: 'https://evil.example' }),
    origin,
    jarClient,
  )
  assert.equal(seen.at(-1).headers['sec-fetch-site'], undefined)
  assert.equal(seen.at(-1).headers.cookie, undefined)
  await fetchSameOriginRoute(
    mkRoute(origin + '/api/billing/play-chat/reserve', { origin, 'Sec-Fetch-Site': 'cross-site' }),
    origin,
    jarClient,
  )
  assert.equal(seen.at(-1).headers['Sec-Fetch-Site'], 'cross-site')
  assert.equal(seen.at(-1).headers['sec-fetch-site'], undefined)
  assert.equal(seen.at(-1).headers.cookie, undefined)
  await fetchSameOriginRoute(
    mkRoute('https://other.example/api/billing/play-chat/reserve', { origin }),
    origin,
    jarClient,
  )
  assert.equal(seen.at(-1).headers['sec-fetch-site'], undefined)
  assert.equal(seen.at(-1).headers.cookie, undefined)
})

test('openQA sends Sec-Fetch-Site and loopback __Secure- session cookies across pre-login, story, and route.fetch', async t => {
  const repo = mkdtempSync(join(tmpdir(), 'mtw-openqa-local-'))
  t.after(() => rmSync(repo, { recursive: true, force: true }))
  const modules = join(repo, 'frontend', 'node_modules')
  mkdirSync(modules, { recursive: true })
  writeFileSync(join(modules, 'playwright.js'), 'module.exports = {}')
  const stub = createRequire(join(repo, 'frontend', 'package.json'))('playwright')

  const listen = Server.prototype.listen
  const redirected = testSlotPathFactory(t)
  t.mock.method(Server.prototype, 'listen', function (options, ready) {
    const match = options.path?.match(/mtw-doki-qa-[0-9a-f]{12}-([123])(?:\.sock)?$/)
    assert.ok(match, `unexpected slot lock path: ${options.path}`)
    return listen.call(this, { ...options, path: redirected(Number(match[1])) }, ready)
  })

  const sha = 'a'.repeat(40)
  const run = '01234567-1234-1234-1234-0123456789ab'
  const localOrigin = 'http://127.0.0.1:35178'
  const sessionId = 'f'.repeat(32)
  const sessionToken = 'dws_test_token'
  const expectedCookieName = `__Secure-doki_session_${sessionId}`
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

  // Simulates backend behind dual-port Next.js proxy: requires Sec-Fetch-Site: same-origin
  // on cookie-mode verify & every DokiSession request, and requires __Secure- cookie on DokiSession.
  const makeApiClient = jar => ({
    async storageState() {
      return { cookies: structuredClone(jar), origins: [] }
    },
    async fetch(url, opts = {}) {
      const parsed = new URL(url)
      const h = Object.fromEntries(Object.entries(opts.headers ?? {}).map(([k, v]) => [k.toLowerCase(), v]))
      const requireSameOrigin = () => {
        if (h['sec-fetch-site'] !== 'same-origin') return { ok: () => false, status: () => 403, json: async () => ({ code: 'auth_origin_forbidden' }) }
        return null
      }
      const requireSession = () => {
        const deny = requireSameOrigin()
        if (deny) return deny
        if (h.authorization !== `DokiSession ${sessionId}`) return { ok: () => false, status: () => 401, json: async () => ({}) }
        const rawCookie = h.cookie ?? ''
        if (!rawCookie.includes(`${expectedCookieName}=${sessionToken}`) || !rawCookie.includes('dokiworlds_pass=gate-local')) {
          return { ok: () => false, status: () => 401, json: async () => ({ code: 'auth_session_expired' }) }
        }
        return null
      }
      if (parsed.pathname === '/api/deploy-info') {
        return { ok: () => true, status: () => 200, json: async () => ({ available: true, branch: 'dev', commit: sha }) }
      }
      if (parsed.pathname === '/api/auth/email/send-code') {
        return { ok: () => true, status: () => 200, json: async () => ({ ok: true }) }
      }
      if (parsed.pathname === '/api/auth/email/verify') {
        assert.equal(h['x-doki-session-mode'], 'cookie')
        const deny = requireSameOrigin()
        if (deny) return deny
        jar.push({
          name: expectedCookieName, value: sessionToken, domain: '127.0.0.1', path: '/api',
          httpOnly: true, secure: true, sameSite: 'Strict', expires: -1,
        })
        return {
          ok: () => true, status: () => 200,
          json: async () => ({ session_id: sessionId, user: { id: '42', email: opts.data.email, permissions: [] } }),
        }
      }
      const deny = requireSession()
      if (deny) return deny
      if (parsed.pathname === '/api/auth/me') {
        return { ok: () => true, status: () => 200, json: async () => ({ id: '42', email: qaEmail(1), permissions: [] }) }
      }
      if (parsed.pathname === '/api/billing/me') {
        return { ok: () => true, status: () => 200, json: async () => ({ creatorFirstStory: { status: 'available' }, liveChat: { trial: { remaining: 1 } } }) }
      }
      if (parsed.pathname === '/api/studio/projects') {
        return {
          ok: () => true, status: () => 200,
          json: async () => ({ projects: [{ packId: 'proj_zh', title: 'QA · 奪回我的週末', visibility: 'private', ownerUserId: '42', currentVersion: { status: 'draft' } }] }),
        }
      }
      if (parsed.pathname === '/api/creator/packs/summary') {
        return { ok: () => true, status: () => 200, json: async () => [{ packId: 'proj_zh', title: 'QA · 奪回我的週末', versionKind: 'draft', published: false }] }
      }
      return { ok: () => false, status: () => 404, json: async () => ({}) }
    },
    async dispose() {},
  })

  let routeHandler
  let contextJar = []
  stub.request = {
    newContext: async ({ storageState }) => makeApiClient(structuredClone(storageState?.cookies ?? [])),
  }
  stub.chromium = {
    launch: async () => {
      const emitter = new EventEmitter()
      return Object.assign(emitter, {
        newContext: async ({ storageState }) => {
          contextJar = structuredClone(storageState?.cookies ?? [])
          return {
            request: makeApiClient(contextJar),
            route: async (_pattern, handler) => { routeHandler = handler },
            newPage: async () => ({
              url: () => localOrigin + '/',
              goto: async () => ({ ok: () => true }),
            }),
          }
        },
        close: async () => {},
      })
    },
  }

  const qa = await openQA(repo, run, sha, { creator: false, locale: 'zh-TW' })
  try {
    assert.equal(qa.origin, localOrigin)
    assert.equal(qa.slot, 1)
    assert.equal(contextJar.some(c => c.name === expectedCookieName && c.secure === true), true)
    const draft = await qa.story('zh')
    assert.deepEqual(draft, { packId: 'proj_zh', title: 'QA · 奪回我的週末' })

    // Verify intercepted billing reserve route.fetch restores BOTH Sec-Fetch-Site: same-origin
    // and __Secure- loopback session cookies when CDP Fetch.requestPaused omits Cookie.
    let forwardedHeaders
    let fulfilled = false
    const chargeId = 'ch_' + '1'.repeat(24)
    await routeHandler({
      request: () => ({
        method: () => 'POST',
        url: () => localOrigin + '/api/billing/play-chat/reserve',
        headers: () => ({ authorization: `DokiSession ${sessionId}`, origin: localOrigin }),
        allHeaders: async () => ({
          authorization: `DokiSession ${sessionId}`,
          origin: localOrigin,
        }),
        postDataJSON: () => ({ packId: 'proj_zh', feeSource: 'free', amountMax: 0 }),
      }),
      fetch: async opts => {
        forwardedHeaders = opts.headers
        return {
          ok: () => true,
          status: () => 200,
          json: async () => ({
            capability: 'play.chat', amount: 0, paidAmount: 0, bonusAmount: 0,
            packId: 'proj_zh', feeSource: 'free', status: 'reserved', chargeId,
          }),
        }
      },
      fulfill: async () => { fulfilled = true },
      abort: why => { throw Error(`unexpected abort: ${why}`) },
      continue: () => { throw Error('expected route.fetch for reserve') },
    })
    assert.equal(fulfilled, true)
    assert.equal(forwardedHeaders['sec-fetch-site'], 'same-origin')
    assert.match(forwardedHeaders.cookie, new RegExp(`${expectedCookieName}=${sessionToken}`))
    assert.match(forwardedHeaders.cookie, /dokiworlds_pass=gate-local/)
  } finally {
    await qa.browser.close()
  }
})

test('freeReviewGuard releaseApproval allows bounded 4xx validation retries without loosening other stages', async () => {
  const key = '12345678-1234-1234-1234-123456789abc'
  const packId = 'creator_playtest_' + createHash('sha256').update('42:' + key).digest('hex').slice(0, 32)
  const path = '/api/creator/packs/' + packId + '/generation-checkpoint'
  const row = { packId, status: 'review', reviewStage: 'chapters', error: null }
  const body = { stage: 'chapters', payload: { chapters: [] } }
  const guard = freeReviewGuard(42, () => ({ packId, status: 'used' }), () => [row])
  guard.arm(key)

  await guard.approve(path, 'PATCH', body)
  assert.equal(guard.releaseApproval('source'), false)
  assert.equal(guard.releaseApproval('cover'), false)
  await assert.rejects(guard.approve(path, 'PATCH', body), /QA review not permitted/)

  for (let attempt = 1; attempt <= 10; attempt++) {
    assert.equal(guard.releaseApproval('chapters'), true, `expected release on attempt ${attempt}`)
    await guard.approve(path, 'PATCH', body)
  }
  assert.equal(guard.releaseApproval('chapters'), false)
  await assert.rejects(guard.approve(path, 'PATCH', body), /QA review not permitted/)
})

function creatorFixture(t, slot = 1) {
  const repo = mkdtempSync(join(tmpdir(), 'mtw-openqa-checkpoint-'))
  t.after(() => rmSync(repo, { recursive: true, force: true }))
  const modules = join(repo, 'frontend', 'node_modules')
  mkdirSync(modules, { recursive: true })
  writeFileSync(join(modules, 'playwright.js'), 'module.exports = {}')
  const stub = createRequire(join(repo, 'frontend', 'package.json'))('playwright')

  const listen = Server.prototype.listen
  const redirected = testSlotPathFactory(t)
  t.mock.method(Server.prototype, 'listen', function (options, ready) {
    const match = options.path?.match(/mtw-doki-qa-[0-9a-f]{12}-([123])(?:\.sock)?$/)
    assert.ok(match, `unexpected slot lock path: ${options.path}`)
    return listen.call(this, { ...options, path: redirected(Number(match[1])) }, ready)
  })

  const sha = 'a'.repeat(40)
  const run = '01234567-1234-1234-1234-0123456789ab'
  const localOrigin = 'http://127.0.0.1:35178'
  const sessionId = 'e'.repeat(32)
  const packId = 'creator_playtest_' + '9'.repeat(32)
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
    repo, run, sha, packId, localOrigin, sessionId, activeStage: 'chapters',
    waiver: { packId, status: 'used' }, generation: { packId, status: 'running' }, statusReads: 0,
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
        return { ok: () => true, status: () => 200, json: async () => ({ id: '42', email: qaEmail(slot), permissions: [] }) }
      }
      if (parsed.pathname === '/api/billing/me') {
        return { ok: () => true, status: () => 200, json: async () => ({ creatorFirstStory: fixture.waiver, liveChat: { trial: { remaining: 0 } } }) }
      }
      if (parsed.pathname === '/api/creator/imports/validate') {
        assert.equal(opts.method, 'POST')
        assert.equal(opts.headers.Authorization, 'DokiSession ' + sessionId)
        assert.equal(opts.headers['Sec-Fetch-Site'], 'same-origin')
        assert.equal(opts.maxRedirects, 0)
        const form = await new Response(opts.data, {headers:opts.headers}).formData()
        fixture.importNames = form.getAll('assets').map(file => file.name)
        return {ok:()=>true,status:()=>200,json:async()=>({assetsStatus:{state:'ready',complete:true,missing:[]}})}
      }
      if (fixture.publicReads?.has(parsed.pathname)) {
        assert.equal(opts.method ?? 'GET', 'GET')
        assert.equal(opts.headers.Authorization, 'DokiSession ' + sessionId)
        assert.equal(opts.headers['Sec-Fetch-Site'], 'same-origin')
        assert.equal(opts.maxRedirects, 0)
        return { ok: () => true, status: () => 200, json: async () => fixture.publicReads.get(parsed.pathname) }
      }
      if (parsed.pathname === '/api/creator/packs/' + packId + '/status') {
        assert.equal(opts.method ?? 'GET', 'GET')
        fixture.statusReads++
        return { ok: () => true, status: () => 200, json: async () => fixture.generation }
      }
      if (parsed.pathname === '/api/creator/packs/generations') {
        return {
          ok: () => true, status: () => 200,
          json: async () => [{ packId, status: 'review', reviewStage: fixture.activeStage, error: null }],
        }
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
    launch: async () => {
      const emitter = new EventEmitter()
      return Object.assign(emitter, {
        isConnected: () => true,
        newContext: async ({ storageState }) => ({
          request: makeApiClient(structuredClone(storageState?.cookies ?? [])),
          route: async (_pattern, handler) => { routeHandler = handler },
          newPage: async () => ({
            on: (event, handler) => { (fixture.listeners ??= {})[event] = handler },
            getByRole: () => fixture.dialog,
            url: () => fixture.pageUrl ?? localOrigin + '/',
            goto: async url => { fixture.pageUrl = url; return { ok: () => !(fixture.gatedRoot && url === localOrigin) } },
          }),
        }),
        close: async () => {},
      })
    },
  }

  fixture.route = request => routeHandler(request)
  return fixture
}

test('H5 QA entry stays narrow and does not depend on a separately gated homepage', async t => {
  const f = creatorFixture(t)
  f.gatedRoot = true
  await assert.rejects(openQA(f.repo, f.run, f.sha), /dev homepage gate failed/)
  const qa = await openQA(f.repo, f.run, f.sha, { entryPath: '/create/h5' })
  try { assert.equal(f.pageUrl, f.localOrigin + '/create/h5') } finally { await qa.browser.close() }
  for (const entryPath of ['https://evil.example', '//evil.example', '/admin', '/create/h5?x=1']) {
    await assert.rejects(openQA(f.repo, f.run, f.sha, { entryPath }), /Unsupported QA entry path/)
  }
  await assert.rejects(openQA(f.repo, f.run, f.sha, { creator: true, entryPath: '/create/h5' }), /Unsupported QA entry path/)
})

test('openQA blocks third-party writes without copying identifiers into diagnostics', async t => {
  const f = creatorFixture(t)
  const qa = await openQA(f.repo, f.run, f.sha)
  try {
    const deny = (url, method = 'POST') => f.route({
      request: () => ({ method: () => method, url: () => url, headers: () => ({}) }),
      abort: why => why,
      continue: () => assert.fail('unexpected write'),
    })
    for (const url of [
      'https://us.i.posthog.com/array/phc_synthetic/config?x=test',
      'https://untrusted.invalid/api/auth/phx_synthetic',
    ]) {
      assert.equal(await deny(url), 'blockedbyclient')
    }
    assert.equal(await deny(f.localOrigin + '/api/auth/private-fragment?x=test'), 'blockedbyclient')
    assert.equal(await deny(f.localOrigin + '/api/auth/id', 'PRIVATE-METHOD'), 'blockedbyclient')
    assert.deepEqual([...qa.blockedCounts], [['POST external', 2], ['POST auth', 1], ['OTHER auth', 1]])
    assert.equal(qa.blocked.length, 4)
    assert.doesNotMatch(JSON.stringify(qa.blocked), /posthog|untrusted|synthetic|fragment|x=test|PRIVATE-METHOD/)
    const failure = await f.route({
      request: () => ({
        method: () => 'POST', url: () => f.localOrigin + '/api/billing/anything',
        headers: () => { throw Error('unexpected browser error with private details') },
      }),
      abort: why => why,
    })
    assert.equal(failure, 'blockedbyclient')
    assert.equal(qa.blocked.at(-1), 'POST billing — QA request failed')
    assert.equal(qa.blockedCounts.get('POST billing'), 1)
  } finally {
    await qa.browser.close()
  }
})

test('local Creator import validation retains authentication and refuses gameplay sessions', async t => {
  const f = creatorFixture(t)
  const qa = await openQA(f.repo,f.run,f.sha,{creator:true})
  try {
    const result = await qa.validateImport({id:'synthetic'},[{name:'cover.png',mimeType:'image/png',buffer:Buffer.from('cover')}])
    assert.equal(result.status,200)
    assert.equal(result.assetsStatus.state,'ready')
    assert.deepEqual(f.importNames,['cover.png'])
  } finally {await qa.browser.close()}
  const game = await openQA(f.repo,f.run,f.sha,{creator:false})
  try {await assert.rejects(game.validateImport({},[]),/managed local Creator/)}
  finally {await game.browser.close()}
})

test('only a confirmed non-preview creation supplies the idempotency key for new story evidence', async t => {
  const f = creatorFixture(t)
  const saved = process.env.MTW_DOKI_LOCAL_SERVER_DIR
  t.after(() => {
    if (saved === undefined) delete process.env.MTW_DOKI_LOCAL_SERVER_DIR
    else process.env.MTW_DOKI_LOCAL_SERVER_DIR = saved
  })
  delete process.env.MTW_DOKI_LOCAL_SERVER_DIR
  delete process.env.MTW_DOKI_QA_ORIGIN
  // The copied helper uses local fixture entry points. No live server, account or DB is involved.
  const module = join(f.repo, 'doki_qa.mjs')
  const creationKey = 'abcdef01-2345-6789-abcd-ef0123456789'
  writeFileSync(module, readFileSync(new URL('../scripts/doki_qa.mjs', import.meta.url)))
  writeFileSync(join(f.repo, 'doki_local_server.py'), `
import json, sys
print(json.dumps(dict(origin="${f.localOrigin}", sha="${f.sha}", lease_id="test", backend_python=sys.executable)))
`)
  writeFileSync(join(f.repo, 'doki_story.py'), `
import json, sys
data = json.load(sys.stdin)
assert data["action"] == "evidence" and data["generationKey"] == "${creationKey}"
print(json.dumps(dict(status="pending")))
`)
  f.waiver = { status: 'available' }
  const helper = await import(pathToFileURL(module).href)
  const qa = await helper.openQA(f.repo, f.run, f.sha, { creator: true, freeStoryIssue: f.run })
  t.after(() => qa.browser.close())
  assert.equal(typeof f.listeners.response, 'function')
  assert.equal(typeof f.listeners.requestfailed, 'function')
  await assert.rejects(qa.generationEvidence(), /No submitted private playtest/)
  let key
  f.dialog = {
    waitFor: async () => {},
    locator: () => ({ filter: () => ({ isVisible: async () => true, innerText: async () => 'Charged now 0' }) }),
    getByRole: () => ({ click: () => f.route({
      request: () => ({
        url: () => f.localOrigin + '/api/creator/packs/stream', method: () => 'POST',
        headers: () => ({ authorization: 'DokiSession ' + f.sessionId, 'idempotency-key': key }),
        postDataJSON: () => ({ durationTier: 'short' }),
      }),
      abort: async () => {}, continue: async () => {},
    }) }),
  }
  await assert.rejects(qa.storyEvidence(), /No published-story submission/)
  await qa.confirmFree({ preview: true })
  await assert.rejects(qa.storyEvidence(), /No published-story submission/)
  await assert.rejects(qa.confirmFree(), /Invalid QA Run UUID/)
  await assert.rejects(qa.storyEvidence(), /No published-story submission/)
  key = creationKey
  await qa.confirmFree()
  assert.deepEqual(await qa.storyEvidence(), { status: 'pending' })
})

test('published story reads authenticated evidence for one release and never arms a new generation', async t => {
  const f = creatorFixture(t, 2)
  const packId = 'creator_' + 'b'.repeat(32)
  const packHash = createHash('sha256').update(packId).digest('hex').slice(0, 10)
  const publishedStory = { slot: 2, packHash }
  const open = extra => openQA(f.repo, f.run, f.sha, { publishedStory, ...extra })
  const contentHash = 'd'.repeat(64)
  const row = { packId, versionId: 'pv_pub_example', published: true, visibility: 'public', versionKind: 'published', contentHash }
  const toolId = 'wait_tide'
  const step = { request: { toolId }, questResults: { toolResolution: { toolId, passed: true } },
    effects: [{ type: 'time', target: 'clock', operation: 'advance', value: 1, reason: toolId }] }
  const report = { contentHash, status: 'passed', previewEligible: true, issues: [], routes: { r: { steps: [step] } } }
  const path = '/api/creator/packs/'
  const rows = [{ ...row, versionKind: 'draft', published: false }, row]
  f.publicReads = new Map([[path + 'summary', rows], [path + packId + '/status', row], [path + packId + '/feasibility', report]])
  f.waiver = { status: 'available' }
  await assert.rejects(open({ creator: true }), /Invalid published/)
  await assert.rejects(open({ publishedStory: { slot: 2, packHash: 'abc' } }), /Invalid published/)
  const qa = await open()
  try {
    assert.equal(qa.slot, 2)
    assert.equal(qa.confirmFree, undefined)
    assert.deepEqual(qa.published, { pack: packHash, versionId: row.versionId, contentHash, status: 'published',
      playability: true, issueCodes: [], advances: [{ toolId, amount: 1 }] })
    const result = await f.route({
      request: () => ({ method: () => 'POST', url: () => f.localOrigin + path + 'stream' }),
      abort: reason => reason, continue: () => assert.fail('unexpected write'),
    })
    assert.equal(result, 'blockedbyclient')
  } finally { await qa.browser.close() }
  step.questResults.toolResolution.passed = false
  const failed = await open()
  try { assert.deepEqual(failed.published.advances, []) } finally { await failed.browser.close() }
  report.contentHash = 'e'.repeat(64)
  await assert.rejects(open(), /do not match/)
  rows.push(row)
  await assert.rejects(open(), /Expected one published/)
})

test('openQA reconnect binds slot and original pack, rechecks on polling, and refuses writes', async t => {
  const f = creatorFixture(t, 2)
  const reconnect = { slot: 2, packId: f.packId }
  const open = () => openQA(f.repo, f.run, f.sha, { reconnect })
  const other = 'creator_playtest_' + '8'.repeat(32)
  f.waiver = { packId: other, status: 'used' }
  await assert.rejects(open(), /original free story/)
  assert.equal(f.statusReads, 0)
  f.waiver = { packId: f.packId, status: 'held' }
  f.generation = { packId: other, status: 'running' }
  await assert.rejects(open(), /different pack/)
  f.generation = { packId: f.packId, status: 'running' }
  const qa = await open()
  try {
    assert.equal(qa.slot, 2)
    assert.equal(qa.generation.status, 'running')
    assert.equal(qa.confirmFree, undefined)
    f.generation = { packId: f.packId, status: 'draft' }
    f.waiver.status = 'used'
    assert.deepEqual(await qa.generationStatus(), f.generation)
    for (const path of ['/api/creator/packs', '/api/creator/packs/' + f.packId + '/resume/stream', '/api/studio/save']) {
      const result = await f.route({
        request: () => ({ method: () => 'POST', url: () => f.localOrigin + path }),
        abort: reason => reason,
        continue: () => assert.fail('unexpected creator write'),
      })
      assert.equal(result, 'blockedbyclient')
      assert.match(qa.blocked.at(-1), /reconnect forbids creator writes/)
    }
    f.waiver = { status: 'available' }
    await assert.rejects(qa.generationStatus(), /original free story/)
  } finally {
    await qa.browser.close()
  }
  const released = await acquireAccount({ slot: 2 })
  released.release()
})

test('openQA checkpoint route releases approval on 4xx validation errors but keeps lock on 2xx and 5xx', async t => {
  const fixture = creatorFixture(t)
  const { repo, run, sha, packId, sessionId, localOrigin, route: routeHandler } = fixture
  const qa = await openQA(repo, run, sha, { creator: true, locale: 'en' })
  try {
    const sendPatch = async (stage, statusCode) => {
      let outcome = null
      await routeHandler({
        request: () => ({
          method: () => 'PATCH',
          url: () => `${localOrigin}/api/creator/packs/${packId}/generation-checkpoint`,
          headers: () => ({ authorization: `DokiSession ${sessionId}`, origin: localOrigin }),
          allHeaders: async () => ({ authorization: `DokiSession ${sessionId}`, origin: localOrigin }),
          postDataJSON: () => ({ stage, payload: { items: [] } }),
        }),
        fetch: async () => ({ ok: () => statusCode >= 200 && statusCode < 300, status: () => statusCode }),
        fulfill: async ({ response }) => { outcome = { kind: 'fulfilled', status: response.status() } },
        abort: async why => { outcome = { kind: 'aborted', why } },
        continue: () => { throw Error('expected route.fetch for checkpoint PATCH') },
      })
      return outcome
    }

    assert.deepEqual(await sendPatch('chapters', 422), { kind: 'fulfilled', status: 422 })
    assert.deepEqual(await sendPatch('chapters', 422), { kind: 'fulfilled', status: 422 })
    assert.deepEqual(await sendPatch('chapters', 200), { kind: 'fulfilled', status: 200 })
    assert.deepEqual(await sendPatch('chapters', 200), { kind: 'aborted', why: 'blockedbyclient' })
    assert.match(qa.blocked.at(-1), /QA review not permitted/)

    fixture.activeStage = 'locations'
    assert.deepEqual(await sendPatch('locations', 500), { kind: 'fulfilled', status: 500 })
    assert.deepEqual(await sendPatch('locations', 200), { kind: 'aborted', why: 'blockedbyclient' })
    assert.match(qa.blocked.at(-1), /QA review not permitted/)
  } finally {
    await qa.browser.close()
  }
})


test('browser dependencies resolve from the prepared snapshot when the checkout has no Playwright', t => {
  const root = mkdtempSync(join(tmpdir(), 'mtw-browser-resolution-'))
  t.after(() => rmSync(root, {recursive: true, force: true}))
  const repo = join(root, 'readonly-repo')
  const snapshot = join(root, 'snapshots', 'a'.repeat(40), 'frontend')
  mkdirSync(join(repo, 'frontend'), {recursive: true})
  mkdirSync(join(snapshot, 'node_modules', 'playwright'), {recursive: true})
  writeFileSync(join(snapshot, 'package.json'), '{}')
  writeFileSync(join(snapshot, 'node_modules', 'playwright', 'index.js'), 'module.exports = {source: "pinned-snapshot"}')
  assert.throws(() => qaPlaywright(repo, {}), /Cannot find module/)
  assert.equal(qaPlaywright(repo, {frontendPackage: join(snapshot, 'package.json')}).source, 'pinned-snapshot')
  // An incomplete prepared snapshot must not silently load a checkout/global package.
  mkdirSync(join(repo, 'frontend', 'node_modules', 'playwright'), {recursive: true})
  writeFileSync(join(repo, 'frontend', 'node_modules', 'playwright', 'index.js'), 'module.exports = {source: "wrong-checkout"}')
  assert.throws(() => qaPlaywright(repo, {frontendPackage: join(root, 'missing', 'package.json')}), /Cannot find module/)
})
