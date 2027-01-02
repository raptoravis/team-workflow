// DokiWorlds QA browser helper backed by the SHA-shared local server (or an explicit test origin).
import { execFile, execFileSync } from 'node:child_process'
import { chmodSync, existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, rmSync, rmdirSync, writeFileSync } from 'node:fs'
import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { createRequire } from 'node:module'
import { request as httpRequest } from 'node:http'
import { createServer as createHttpsServer } from 'node:https'
import { createConnection, createServer } from 'node:net'
import { hostname, tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { parentPort, Worker, workerData } from 'node:worker_threads'

const DEFAULT_REMOTE_ORIGIN = 'https://dev.aimeng.ai'
const LOCAL_SERVER_SCRIPT = join(dirname(fileURLToPath(import.meta.url)), 'doki_local_server.py')
const STORY_SCRIPT = join(dirname(fileURLToPath(import.meta.url)), 'doki_story.py')
const ISOLATED_SCRIPT = join(dirname(fileURLToPath(import.meta.url)), 'isolated_qa.py')
// Agora choose-server endpoints used during PixVerse warmup, before the trial dialog.
const rtcOrigins = new Set([
  'https://webrtc2-ap-web-1.agora.io', 'https://webrtc2-ap-web-3.agora.io',
  'https://webrtc2-2.ap.sd-rtn.com', 'https://webrtc2-4.ap.sd-rtn.com',
])
const rtcConfig = new Set([
  'https://cds-ap-web-1.agora.io', 'https://cds-ap-web-3.agora.io',
  'https://cds-web-2.ap.sd-rtn.com', 'https://cds-web-4.ap.sd-rtn.com',
])

export function rtcHandshake(url, method, headers, targetOrigin = DEFAULT_REMOTE_ORIGIN) {
  return method === 'POST' && headers.origin === targetOrigin && !headers.authorization &&
    ((rtcOrigins.has(url.origin) && url.href === url.origin + '/api/v2/transpond/webrtc?v=2') ||
     (rtcConfig.has(url.origin) && url.href === url.origin + '/api/v1?action=config'))
}

// Only fixed guard messages may reach QA evidence. Browser errors can contain whole URLs.
class GuardDenial extends Error {}

function blockedRequests(origin) {
  const blocked = []
  const blockedCounts = new Map()
  const recordBlock = (method, url, reason) => {
    const verb = /^(GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)$/.test(method) ? method : 'OTHER'
    const category = url.origin !== origin ? 'external'
      : url.pathname.match(/^\/api\/(auth|billing|payment|payments|checkout|entitlements|ops|game|director|creator|studio)(?:\/|$)/)?.[1] ?? 'other'
    const key = verb + ' ' + category
    const message = key + ' — ' + reason
    blocked.push(message)
    blockedCounts.set(key, (blockedCounts.get(key) ?? 0) + 1)
    return message
  }
  return { blocked, blockedCounts, recordBlock }
}

function runLocalServerCli(args, timeoutMs = 660000, script = LOCAL_SERVER_SCRIPT) {
  const candidates = process.env.MTW_PYTHON
    ? [process.env.MTW_PYTHON]
    : (process.platform === 'win32' ? ['python', 'python3'] : ['python3', 'python'])
  let lastError
  for (const bin of candidates) {
    try {
      return execFileSync(bin, [script, ...args], {
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
        timeout: timeoutMs,
        windowsHide: true,
      }).trim()
    } catch (error) {
      const stderr = String(error?.stderr ?? '')
      const isWinStoreStub = process.platform === 'win32' &&
        (error?.status === 9009 || error?.status === 49) &&
        !stderr.includes('Local server error:')
      if (error?.code === 'ENOENT' || isWinStoreStub) {
        lastError = error
        continue
      }
      const detail = stderr.match(/Local server error:\s*([^\r\n]+)/)?.[1]?.trim()
      throw Error(detail ? `Local DokiWorlds server unavailable (${detail})` : 'Local DokiWorlds server unavailable')
    }
  }
  throw lastError ?? Error('Python unavailable for local DokiWorlds server')
}

export function ensureLocalServer(repo, sha, { sandboxReload = false, mobileFeedFixture } = {}) {
  const override = process.env.MTW_DOKI_QA_ORIGIN
  const fixtureArgs = []
  if (mobileFeedFixture !== undefined) {
    if (mobileFeedFixture !== 'guest-mobile-feed-language' || override || sandboxReload) {
      throw Error('Mobile feed fixture requires its dedicated managed local server')
    }
    fixtureArgs.push('--mobile-feed-fixture')
  }
  if (override) {
    const parsed = new URL(override)
    const isLocal = parsed.protocol === 'http:' && parsed.hostname === '127.0.0.1' && parsed.port
    const isDev = parsed.origin === DEFAULT_REMOTE_ORIGIN
    if (!isLocal && !isDev) throw Error('Unsupported QA origin override')
    let settings
    if (existsSync(join(repo, '.git'))) {
      settings = JSON.parse(runLocalServerCli(['deployment', '--repo', resolve(repo), '--sha', sha]))
      if ((isDev && settings.origin !== parsed.origin) || !/^(?:\/[a-zA-Z0-9_-]+)+$/.test(settings.path)) {
        throw Error('Unsupported QA deployment endpoint')
      }
    }
    return { origin: parsed.origin, deployPath: settings?.path ?? '/api/deploy-info', settings, leaseId: null, release: () => {} }
  }
  const leaseStarted = Date.now()
  const raw = runLocalServerCli([
    'ensure', '--repo', resolve(repo), '--sha', sha, ...fixtureArgs,
    ...(sandboxReload ? ['--sandbox-reload-lease'] : ['--holder-pid', String(process.pid)]),
  ])
  let info
  try {
    info = JSON.parse(raw)
  } catch {
    throw Error('Invalid local DokiWorlds server response')
  }
  const parsed = new URL(info?.origin ?? '')
  if (parsed.protocol !== 'http:' || parsed.hostname !== '127.0.0.1' || !parsed.port || info.sha !== sha) {
    throw Error('Unexpected local DokiWorlds server endpoint')
  }
  if (info.deploy_path !== undefined && !/^(?:\/[a-zA-Z0-9_-]+)+$/.test(info.deploy_path)) {
    throw Error('Unexpected local deployment endpoint')
  }
  const leaseId = info.lease_id ?? null
  let released = false
  return {
    origin: parsed.origin,
    settings: info.settings,
    deployPath: info.deploy_path ?? '/api/deploy-info',
    leaseId,
    backendPython: info.backend_python,
    frontendPackage: info.frontend_package,
    active: () => !released && Boolean(leaseId) && Date.now() - leaseStarted < 3600000,
    release: reads => {
      if (released || !leaseId) return
      released = true
      try {
        const diagnostics = reads ? ['--qa-reads', JSON.stringify(reads)] : []
        runLocalServerCli(['release', '--lease', leaseId, ...fixtureArgs, ...diagnostics], 15000)
      } catch {
        // Best-effort release; holder PID liveness cleans up automatically.
      }
    },
  }
}

export function qaPlaywright(repo, server) {
  // The prepared snapshot owns lock-pinned dev dependencies; the read-only checkout need not install them.
  return createRequire(server?.frontendPackage || resolve(repo, server?.settings?.frontend ?? 'frontend', server?.settings?.manifest ?? 'package.json'))('playwright')
}

const creatorBotsPath = '/api/creator/bots'
const creatorWorkbench = '/create/bot'

function creatorBotSkillFilesMatch(skill, content, file) {
  return skill?.content === content && skill.fileCount === 2 && skill.files?.length === 1 &&
    skill.files[0].path === file.path && skill.files[0].content === file.content
}

export async function runCreatorBotSkillsBrowser(config, setPhase) {
  const { frontend, sha, accounts, bot, skillFile } = config
  if (!Number.isInteger(frontend) || frontend < 1024 || frontend > 65535 ||
      !/^[a-f0-9]{40}$/.test(sha)) throw Error('Invalid creator skills fixture')
  const origin = 'http://127.0.0.1:' + frontend
  const observations = { page_errors: 0, console_errors: 0, unexpected_http_errors: 0 }
  const { chromium } = qaPlaywright(undefined, config)
  const expectedDenial = creatorBotsPath + '/' + encodeURIComponent(bot.id) + '/clone'
  const equal = (condition) => { if (!condition) throw Error('Creator skills observation failed') }
  setPhase('workbench-startup')
  const deadline = Date.now() + 85000
  while (true) {
    try {
      const reply = await fetch(origin + creatorWorkbench, {
        redirect: 'error', signal: AbortSignal.timeout(10000),
      })
      await reply.body?.cancel()
      if (reply.ok) break
    } catch { /* The snapshot frontend may still be compiling. */ }
    if (Date.now() >= deadline) throw Error('Creator workbench unavailable')
    await new Promise(resolveReady => setTimeout(resolveReady, 500))
  }

  setPhase('chromium-startup')
  const browser = await chromium.launch({
    args: ['--no-proxy-server', '--host-resolver-rules=EXCLUDE 127.0.0.1, MAP * ~NOTFOUND'],
  })
  try {
    setPhase('identities')
    const roles = ['owner', 'collaborator', 'outsider']
    equal(new Set(roles.map(role => accounts[role].uid)).size === roles.length)
    const open = async role => {
      const { uid, user, session, token, cookie } = accounts[role]
      const context = await browser.newContext({
        locale: 'en-US', serviceWorkers: 'block',
        storageState: {
          cookies: [
            { name: cookie, value: token, domain: '127.0.0.1', path: '/api',
              httpOnly: true, secure: true, sameSite: 'Strict', expires: -1 },
            { name: 'NEXT_LOCALE', value: 'en', domain: '127.0.0.1', path: '/',
              httpOnly: false, secure: false, sameSite: 'Lax', expires: -1 },
          ],
          origins: [{ origin, localStorage: [
            { name: 'dokiworlds:session-snapshot', value: JSON.stringify({ sessionId: session, user }) },
            { name: 'dokiworlds:posthog-capture', value: '0' },
          ] }],
        },
      })
      await context.route('**/*', route => {
        const req = route.request()
        const url = new URL(req.url())
        const read = ['GET', 'HEAD'].includes(req.method())
        const write = req.method() === 'POST'
          ? url.pathname === creatorBotsPath + '/skills' ||
            url.pathname === creatorBotsPath + '/skills/upload-zip' || url.pathname === expectedDenial ||
            /^\/api\/creator\/bots\/runtimes\/[^/]+\/local-skills\/import$/.test(url.pathname)
          : ['PUT', 'PATCH'].includes(req.method()) &&
            (url.pathname === creatorBotsPath + '/' + bot.id ||
              /^\/api\/creator\/bots\/skills\/[^/]+$/.test(url.pathname))
        return url.origin === origin && (read || write) ? route.continue() : route.abort('blockedbyclient')
      })
      const page = await context.newPage()
      page.setDefaultTimeout(15000)
      let checkingDenial = false
      page.on('pageerror', () => { observations.page_errors++ })
      page.on('console', message => {
        if (message.type() !== 'error') return
        if (checkingDenial && message.location().url === origin + expectedDenial &&
            /^Failed to load resource: the server responded with a status of 403\b/.test(message.text())) return
        observations.console_errors++
      })
      page.on('response', response => {
        if (response.status() < 400) return
        if (checkingDenial && response.status() === 403 && response.url() === origin + expectedDenial &&
            response.request().method() === 'POST') return
        observations.unexpected_http_errors++
      })
      const request = (path, method = 'GET') => page.evaluate(async ({ path, method, session }) => {
        const response = await fetch(path, { method, headers: { Authorization: 'DokiSession ' + session } })
        return { status: response.status, data: await response.json() }
      }, { path, method, session })
      setPhase('workbench-navigation')
      const reply = await page.goto(origin + creatorWorkbench, { waitUntil: 'domcontentloaded', timeout: 45000 })
      equal(reply?.ok())
      setPhase('workbench-render')
      await page.getByTestId('creator-bot-workbench').waitFor({ timeout: 45000 })
      setPhase('workbench-identity')
      const me = await request('/api/auth/me')
      equal(me.status === 200 && String(me.data.id) === uid)
      return { page, request, expectDenial: () => { checkingDenial = true } }
    }
    const observed = async (page, path, method, status, act) => {
      const [response] = await Promise.all([
        page.waitForResponse(res => new URL(res.url()).pathname === path && res.request().method() === method),
        act(),
      ])
      equal(response.status() === status)
      return response.json()
    }
    const owner = await open('owner')
    const { page } = owner
    setPhase('online-create')
    await page.getByTestId('open-bot-settings-button').click()
    const modal = page.getByTestId('bot-settings-modal')
    await modal.getByRole('button', { name: 'Skills', exact: true }).click()
    const saveSkill = modal.getByRole('button', { name: 'Save Skill', exact: true })
    const editor = modal.locator('textarea')
    await modal.getByTestId('new-custom-skill-button').click()
    const createdText = '---\nname: mtw-online\ndescription: Created online.\n---\n# Created online\n'
    await editor.fill(createdText)
    const created = await observed(page, creatorBotsPath + '/skills', 'POST', 201, () => saveSkill.click())
    equal(created.skill.slug === 'mtw-online' && created.skill.content === createdText)
    await modal.getByTestId('custom-skill-row-mtw-online').waitFor()

    setPhase('zip')
    const zip = await observed(page, creatorBotsPath + '/skills/upload-zip', 'POST', 201,
      () => modal.getByTestId('upload-skill-zip-input').setInputFiles(config.zipPath))
    const zipContent = '---\nname: mtw-dialogue\ndescription: QA dialogue.\n---\n# QA dialogue\n'
    equal(creatorBotSkillFilesMatch(zip.skill, zipContent, skillFile))
    const zipRow = modal.getByTestId('custom-skill-row-mtw-dialogue')
    await zipRow.waitFor()

    setPhase('online-edit')
    await zipRow.getByRole('button', { name: 'Edit Skill', exact: true }).click()
    await modal.getByText(skillFile.path, { exact: true }).waitFor()
    const editedText = zipContent.replace('QA dialogue.', 'Edited dialogue.')
    await editor.fill(editedText)
    const edited = await observed(page, creatorBotsPath + '/skills/' + zip.skill.id, 'PUT', 200, () => saveSkill.click())
    equal(creatorBotSkillFilesMatch(edited.skill, editedText, skillFile))

    setPhase('local-import')
    const ownerBoot = await owner.request(creatorBotsPath + '/bootstrap')
    equal(ownerBoot.status === 200 && ownerBoot.data.runtimes.length === 1)
    const { id: runtime } = ownerBoot.data.runtimes[0]
    const imported = await observed(page, creatorBotsPath + '/runtimes/' + encodeURIComponent(runtime) + '/local-skills/import',
      'POST', 201, () => modal.getByTestId('import-local-skill-mtw-local-skill').click())
    const localText = '---\nname: mtw-local-skill\ndescription: Imported local skill (mtw-local-skill).\n---\n\n# MTW local skill\n'
    equal(creatorBotSkillFilesMatch(imported.skill, localText, skillFile))
    await modal.getByTestId('custom-skill-row-mtw-local-skill').waitFor()

    setPhase('share')
    for (const skill of [created.skill, edited.skill, imported.skill]) {
      await modal.getByTestId('custom-skill-row-' + skill.slug).getByRole('checkbox').check()
    }
    const saved = await observed(page, creatorBotsPath + '/' + bot.id, 'PATCH', 200,
      () => modal.getByRole('button', { name: 'Save Changes', exact: true }).click())
    await modal.waitFor({ state: 'hidden' })
    equal(saved.bot.accessScope === 'project' && saved.bot.envEntries.length === 1 &&
      saved.bot.customArgs.length === 1 && saved.bot.mcpConfig.servers.length === 1)

    setPhase('outsider')
    const outsider = await open('outsider')
    setPhase('outsider')
    const hidden = await outsider.request(creatorBotsPath + '/bootstrap')
    equal(hidden.status === 200 && hidden.data.sharedBots.length === 0)
    await outsider.page.getByTestId('create-first-bot-button').waitFor()
    equal(await outsider.page.getByTestId('shared-project-bots-panel').count() === 0)
    outsider.expectDenial()
    equal((await outsider.request(expectedDenial, 'POST')).status === 403)

    setPhase('clone')
    const collaborator = await open('collaborator')
    setPhase('clone')
    const cloned = await observed(collaborator.page, expectedDenial, 'POST', 201,
      () => collaborator.page.getByTestId('clone-shared-bot-' + bot.id).click())
    equal(['name', 'description', 'avatar'].every(key => cloned.bot[key] === saved.bot[key]) &&
      JSON.stringify(cloned.bot.conversationStarters) === JSON.stringify(saved.bot.conversationStarters))
    const boot = await collaborator.request(creatorBotsPath + '/bootstrap')
    const copiedIds = cloned.bot.skillsConfig.customSkillIds
    const sourceSkills = [created.skill, edited.skill, imported.skill]
    equal(boot.status === 200 && copiedIds.length === sourceSkills.length)
    for (const source of sourceSkills) {
      const copied = boot.data.customSkills.find(skill => skill.slug === source.slug && copiedIds.includes(skill.id))
      equal(copied && copied.id !== source.id && copied.content === source.content &&
        copied.fileCount === source.fileCount && JSON.stringify(copied.files) === JSON.stringify(source.files))
    }
    equal(cloned.bot.accessScope === 'private' && cloned.bot.envEntries.length === 0 &&
      cloned.bot.customArgs.length === 0 && cloned.bot.mcpConfig.servers.length === 0)

    setPhase('observations')
    return { sha, online_create: true, zip_files: true, online_edit: true, local_import: true,
      outsider_invisible: true, outsider_denied: true, collaborator_clone: true,
      persona_and_skill_copied: true, private_settings_stripped: true, ...observations }
  } finally {
    await browser.close()
  }
}



const pairedH5Page = '/internal-worlds/h5/play'
const pairedH5Manage = '/api/authoring/v1/h5/manage'
const pairedBrowserPaths = new Map([
  [pairedH5Page, 'GET'],
  ['/api/auth/dev-qa/manage', 'POST'],
  ['/api/auth/dev-qa/pair', 'POST'],
  ['/api/auth/dev-qa/exchange', 'POST'],
  ['/api/auth/me', 'GET'],
  ['/api/auth/logout', 'POST'],
  [pairedH5Manage, 'POST'],
])

export async function runPairedGrantsBrowser(config) {
  const { frontend, port, tls } = config
  if (![frontend, port].every(value => Number.isInteger(value) && value > 1023 && value <= 65535) ||
      !/^[A-Za-z0-9+/]{43}=$/.test(tls?.pin ?? '')) throw Error('paired-h5-config')
  const host = new URL(DEFAULT_REMOTE_ORIGIN).hostname
  const relay = createHttpsServer({ key: tls.key, cert: tls.cert }, (req, res) => {
    if (req.headers.host !== host || req.headers['service-worker'] ||
        req.headers['sec-fetch-dest'] === 'serviceworker' || pairedBrowserPaths.get(req.url) !== req.method) {
      res.writeHead(404).end()
      return
    }
    const page = req.url === pairedH5Page
    const destination = page ? frontend : port
    const headers = { ...req.headers, host: '127.0.0.1:' + destination }
    const upstream = httpRequest({
      hostname: '127.0.0.1', port: destination, method: req.method, path: req.url, headers,
    }, reply => {
      // Playwright's registration shim reads navigator.serviceWorker inside opaque
      // sandbox frames, raising SecurityError. Enforce worker isolation at the relay.
      if (page) {
        const csp = reply.headers['content-security-policy']
        if (!csp) {
          reply.resume()
          res.writeHead(502).end()
          return
        }
        reply.headers['content-security-policy'] = [csp, "worker-src 'none'"]
      }
      res.writeHead(reply.statusCode, reply.headers)
      reply.pipe(res)
    })
    upstream.setTimeout(30000, () => upstream.destroy())
    upstream.on('error', () => {
      if (res.headersSent) res.destroy()
      else res.writeHead(502).end()
    })
    req.pipe(upstream)
  })
  let browser
  let phase = 'paired-h5-relay'
  try {
    await new Promise((ready, fail) => {
      relay.once('error', fail)
      relay.listen(0, '127.0.0.1', ready)
    })
    phase = 'paired-h5-chromium'
    const { chromium } = createRequire(config.frontendPackage)('playwright')
    browser = await chromium.launch({ args: [
      '--no-proxy-server',
      '--host-resolver-rules=MAP ' + host + ' 127.0.0.1:' + relay.address().port + ', MAP * ~NOTFOUND',
      '--ignore-certificate-errors-spki-list=' + tls.pin,
    ] })
    const proof = { scope: 'synthetic_paired_h5_browser', paired: false, private_h5_rendered: false,
      expected_http_denials: 0, page_errors: 0, console_errors: 0, unexpected_http_errors: 0,
      blocked_requests: 0 }
    let expectedDenial = false
    let browserDenialMessages = 0
    async function restrict(context) {
      context.on('serviceworker', () => proof.blocked_requests++)
      await context.route('**/*', route => {
        const url = new URL(route.request().url())
        if (url.origin === DEFAULT_REMOTE_ORIGIN && !url.search &&
            pairedBrowserPaths.get(url.pathname) === route.request().method()) return route.continue()
        proof.blocked_requests++
        return route.abort('blockedbyclient')
      })
    }
    async function openPage(context, paired, target = DEFAULT_REMOTE_ORIGIN + pairedH5Page) {
      const page = await context.newPage()
      page.on('pageerror', () => proof.page_errors++)
      page.on('console', message => {
        if (message.type() !== 'error') return
        if (paired && /^Failed to load resource:.*\b403\b/.test(message.text()) &&
            message.location().url === DEFAULT_REMOTE_ORIGIN + pairedH5Manage) browserDenialMessages++
        else proof.console_errors++
      })
      page.on('response', response => {
        if (response.status() < 400) return
        const isExpected = paired && expectedDenial && response.status() === 403 &&
          response.url() === DEFAULT_REMOTE_ORIGIN + pairedH5Manage &&
          response.request().postDataJSON()?.action === 'lease'
        if (isExpected) proof.expected_http_denials++
        else proof.unexpected_http_errors++
      })
      const reply = await page.goto(target)
      if (!reply?.ok() || !reply.headers()['content-security-policy']?.includes("worker-src 'none'")) {
        throw Error('paired-h5-document')
      }
      return page
    }
    phase = 'paired-h5-document'
    const options = { serviceWorkers: 'block', locale: 'en' }
    const operatorContext = await browser.newContext({ ...options, storageState: {
      origins: [{ origin: DEFAULT_REMOTE_ORIGIN, localStorage: [{
        name: 'dokiworlds:session-snapshot',
        value: JSON.stringify({ sessionId: config.session, user: { id: config.operator } }),
      }] }],
      cookies: [{ name: config.cookie, value: config.token, domain: host, path: '/api',
        secure: true, httpOnly: true, sameSite: 'Strict', expires: -1 }],
    } })
    const playerContext = await browser.newContext({ locale: options.locale })
    await restrict(operatorContext)
    await restrict(playerContext)
    const operator = await openPage(operatorContext, false)
    const pairing = await openPage(playerContext, true)
    phase = 'paired-h5-pairing'
    const snippet = readFileSync(config.snippet, 'utf8')
    await operator.evaluate(snippet)
    await pairing.evaluate(snippet)
    const { invitation } = await operator.evaluate(() => window.devQA.start('h5'))
    const { reference } = await pairing.evaluate(value => window.devQA.pair('h5', value), invitation)
    await operator.evaluate(({ uid, ref }) => window.devQA.approve('h5', uid, ref), { uid: config.uid, ref: reference })
    const identity = await pairing.evaluate(uid => window.devQA.login('h5', uid), config.uid)
    if (identity.uid !== config.uid || identity.alias !== 'Doki-QA-Browser') throw Error('paired-h5-identity')
    proof.paired = true

    const h5Url = DEFAULT_REMOTE_ORIGIN + pairedH5Page + '#' + config.work + '/' + config.candidate
    phase = 'paired-h5-denial'
    expectedDenial = true
    await pairing.close()
    const player = await openPage(playerContext, true, h5Url)
    await player.locator('#login').waitFor({ state: 'visible' })
    expectedDenial = false

    phase = 'paired-h5-invite'
    const invited = await operator.evaluate(async ({ work, candidate, user, account }) => {
      const sessionId = JSON.parse(localStorage.getItem('dokiworlds:session-snapshot')).sessionId
      const reply = await fetch('/api/authoring/v1/h5/manage', {
        method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: 'DokiSession ' + sessionId },
        body: JSON.stringify({ contract: 'dev-h5/v1', environment: 'dev', action: 'invite', account,
          workId: work, candidateId: candidate, target: user, operationId: crypto.randomUUID(),
          grantExpiresAt: new Date(Date.now() + 300000).toISOString().replace(/\.\d{3}Z$/, 'Z') }),
      })
      return reply.status
    }, { work: config.work, candidate: config.candidate, user: config.uid, account: config.operator })
    if (invited !== 200) throw Error('paired-h5-invite')
    phase = 'paired-h5-render'
    await player.reload()
    await player.locator('#start').click()
    await player.frameLocator('iframe[sandbox="allow-scripts"]').getByText('MTW paired H5 fixture', { exact: true }).waitFor()
    if (playerContext.serviceWorkers().length || operatorContext.serviceWorkers().length) throw Error('paired-h5-worker')
    proof.private_h5_rendered = true
    proof.console_errors += Math.max(0, browserDenialMessages - proof.expected_http_denials)
    return proof
  } catch {
    throw Error(phase)
  } finally {
    try { await browser?.close() } finally {
      relay.closeAllConnections()
      await new Promise(done => relay.close(done))
    }
  }
}

export function freeReceipt(receipt) {
  return receipt?.trial === true && receipt.hold === 0 && receipt.perMinute === 0 &&
    receipt.held === 0 && receipt.charged === 0 && receipt.status === 'reserved' &&
    /^ch_[a-f0-9]+$/.test(receipt.chargeId)
}

// Stable per QA machine. Neither Run IDs nor exhausted benefits create identities.
const machine = createHash('sha256').update(hostname().toLowerCase()).digest('hex').slice(0, 12)
const qaSlots = [1, 2, 3]
function requireSlot(slot, profile) {
  if (!qaSlots.includes(slot) || (profile && !profile.slots.includes(slot))) throw Error('Unknown QA account')
  return slot
}

export function qaEmail(slot, profile) {
  requireSlot(slot, profile)
  const template = profile?.email ?? 'qa-mtw-dev-{machine}-{slot}@e2e.dokiworlds.local'
  if (template !== 'qa-mtw-dev-{machine}-{slot}@e2e.dokiworlds.local') throw Error('Unknown QA identity')
  return template.replace('{machine}', machine).replace('{slot}', String(slot))
}

export function posixLockDir({ baseTmp = tmpdir(), fallbackTmp = '/tmp', maxBytes = 96 } = {}) {
  const uid = typeof process.getuid === 'function' ? process.getuid() : 'user'
  const dirName = `mtw-doki-qa-${uid}`
  const sampleSock = `mtw-doki-qa-${machine}-1.sock`
  const preferred = join(baseTmp, dirName)
  const fallback = join(fallbackTmp, dirName)
  const dir = Buffer.byteLength(join(preferred, sampleSock)) >= maxBytes &&
    existsSync(fallbackTmp) &&
    Buffer.byteLength(fallback) < Buffer.byteLength(preferred)
    ? fallback
    : preferred
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const info = lstatSync(dir)
  if (info.isSymbolicLink() || !info.isDirectory()) throw Error('Redirected QA slot lock directory')
  if (typeof process.getuid === 'function' && info.uid !== process.getuid()) {
    throw Error('Untrusted QA slot lock directory owner')
  }
  if ((info.mode & 0o077) !== 0) chmodSync(dir, 0o700)
  return dir
}

export function slotLockPath(slot, { platform = process.platform, dir } = {}) {
  requireSlot(slot)
  if (platform === 'win32') return `\\\\.\\pipe\\mtw-doki-qa-${machine}-${slot}`
  return join(dir ?? posixLockDir(), `mtw-doki-qa-${machine}-${slot}.sock`)
}

function isLiveUnixSocket(path, timeoutMs = 500) {
  return new Promise(resolve => {
    let settled = false
    const done = live => {
      if (!settled) {
        settled = true
        clearTimeout(timer)
        client.destroy()
        resolve(live)
      }
    }
    const client = createConnection({ path })
    const timer = setTimeout(() => done(true), timeoutMs)
    timer.unref?.()
    client.once('connect', () => done(true))
    client.once('error', error => {
      if (error.code === 'ECONNREFUSED' || error.code === 'ENOENT') done(false)
      else done(true)
    })
  })
}

async function listenExclusive(path) {
  const lock = createServer(socket => {
    socket.on('error', () => socket.destroy())
    if (lock.storyProof) socket.end(lock.storyProof)
    else socket.destroy()
  })
  await new Promise((ready, reject) => {
    lock.once('error', reject)
    lock.listen({ path, exclusive: true }, ready)
  })
  lock.on('error', () => {})
  lock.unref()
  return lock
}

async function tryAcquireUnixStale(path) {
  const guard = `${path}.reclaim`
  try {
    mkdirSync(guard, { mode: 0o700 })
  } catch (error) {
    if (error.code !== 'EEXIST') throw error
    try {
      const info = lstatSync(guard)
      if (!info.isSymbolicLink() && info.isDirectory() && Date.now() - info.mtimeMs > 5000) {
        rmdirSync(guard)
        mkdirSync(guard, { mode: 0o700 })
      } else {
        return null
      }
    } catch {
      return null
    }
  }
  try {
    if (await isLiveUnixSocket(path)) return null
    try {
      if (lstatSync(path).isSocket()) rmSync(path, { force: true })
    } catch (error) {
      if (error.code !== 'ENOENT') throw error
    }
    try {
      return await listenExclusive(path)
    } catch (error) {
      if (error.code === 'EADDRINUSE') return null
      throw error
    }
  } finally {
    try { rmdirSync(guard) } catch {}
  }
}

// Only one local browser can use a slot. Uses OS IPC endpoints (Windows named pipe / POSIX Unix
// socket) instead of TCP ports so WSL2/Hyper-V/HNS ephemeral port reservations cannot trigger
// false EADDRINUSE, while the OS still releases the lock on process exit.
// Scope: Windows pipes are machine-wide; POSIX sockets live in a per-uid 0700 directory, so slots are
// exclusive per OS user (not across users). QA accounts are per machine, so run QA under one OS user.
export async function acquireAccount({ slot: requestedSlot, waitMs = 0, pollMs = 2000, lockPath, runId, issue, profile } = {}) {
  const candidates = requestedSlot === undefined
    ? (profile?.slots ?? qaSlots).map(slot => requireSlot(slot, profile))
    : [requireSlot(requestedSlot, profile)]
  const deadline = Date.now() + Math.max(0, Number(waitMs) || 0)
  const stepMs = Math.max(50, Number(pollMs) || 2000)
  while (true) {
    for (const slot of candidates) {
      const path = lockPath ? lockPath(slot) : slotLockPath(slot)
      let lock = null
      try {
        lock = await listenExclusive(path)
      } catch (error) {
        if (error.code !== 'EADDRINUSE') throw error
        if (process.platform !== 'win32' && !path.startsWith('\\\\.\\pipe\\')) {
          lock = await tryAcquireUnixStale(path)
        }
      }
      if (lock) {
        let released = false
        return {
          slot,
          email: qaEmail(slot, profile),
          active: () => !released && lock.listening,
          async withStoryRequest(request, invoke) {
            if (released || lock.storyProof || request.slot !== slot || request.pid !== process.pid ||
                !runId || !issue || request.run !== runId || request.issue !== issue) {
              throw Error('QA slot ownership unavailable')
            }
            const input = JSON.stringify({ ...request, nonce: randomBytes(32).toString('hex') })
            lock.storyProof = createHash('sha256').update(input).digest('hex')
            try {
              return await invoke(input)
            } finally {
              lock.storyProof = undefined
            }
          },
          release: () => {
            if (!released) {
              released = true
              lock.storyProof = undefined
              lock.close()
            }
          },
        }
      }
    }
    const remaining = deadline - Date.now()
    if (remaining <= 0) break
    await new Promise(r => setTimeout(r, Math.min(stepMs, remaining)))
  }
  if (requestedSlot !== undefined) throw Error('Dedicated dev QA account slot ' + requestedSlot + ' is busy')
  throw Error('All dedicated dev QA account slots are busy')
}

function fixedCode(repo, server) {
  const login = server?.settings?.accounts?.login
  const source = login?.code_env ?? 'E2E_AUTH_CODE'
  if (!['E2E_AUTH_CODE', 'MTW_QA_AUTH_CODE'].includes(source)) throw Error('Invalid QA code source')
  let code = process.env[source]
  if (code === undefined && (!login || login.dotenv_key === 'AUTH_E2E_FIXED_CODE')) {
    const backend = server?.settings?.backend ?? 'backend'
    if (!/^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$/.test(backend)) throw Error('Invalid backend root')
    const root = resolve(repo, backend)
    const path = join(root, '.env')
    if (lstatSync(root).isSymbolicLink() || !lstatSync(path).isFile()) throw Error('Invalid QA code source')
    code = readFileSync(path, 'utf8').match(/^AUTH_E2E_FIXED_CODE=(\d{6})$/m)?.[1]
  }
  if (!/^\d{6}$/.test(code)) throw Error('Missing dev E2E login configuration')
  return code
}

function gateCookies(targetOrigin, server) {
  const parsed = new URL(targetOrigin)
  const login = server?.settings?.accounts?.login
  const key = login?.gate_env ?? 'E2E_GATE_PASSWORD'
  if (!['E2E_GATE_PASSWORD', 'MTW_QA_GATE_PASSWORD'].includes(key)) throw Error('Invalid QA gate source')
  const gate = process.env[key]
  if (!gate || /[;\s]/.test(gate)) {
    if (parsed.protocol === 'http:' && parsed.hostname === '127.0.0.1') return []
    // A verified public DEV deployment needs no gate cookie. This explicit
    // opt-in never supplies a fallback password or bypasses server-side auth.
    if (!gate && parsed.origin === (server?.settings?.origin ?? DEFAULT_REMOTE_ORIGIN) && process.env.MTW_DOKI_QA_PUBLIC_DEV === '1') return []
    throw Error('Missing dev gate configuration')
  }
  return [{
    name: login?.cookie ?? 'dokiworlds_pass', value: gate, domain: parsed.hostname, path: '/',
    secure: parsed.protocol === 'https:', httpOnly: false, sameSite: 'Lax', expires: -1,
  }]
}

function isLoopbackHttp(targetOrigin) {
  try {
    const parsed = new URL(targetOrigin)
    return parsed.protocol === 'http:' && parsed.hostname === '127.0.0.1'
  } catch {
    return false
  }
}

function cookieMatchesRequest(cookie, host, pathname, nowSec) {
  if (!cookie || typeof cookie.name !== 'string' || !cookie.name) return false
  const domain = typeof cookie.domain === 'string' ? cookie.domain.toLowerCase() : ''
  if (domain !== host) return false
  if (typeof cookie.expires === 'number' && cookie.expires !== -1 && cookie.expires <= nowSec) return false
  const cookiePath = typeof cookie.path === 'string' && cookie.path ? cookie.path : '/'
  return pathname === cookiePath ||
    (pathname.startsWith(cookiePath) && (cookiePath.endsWith('/') || pathname[cookiePath.length] === '/'))
}

// Chromium treats http://127.0.0.1 as a trustworthy origin for __Secure- cookies,
// but Playwright's Node APIRequestContext omits secure:true cookies on http:// URLs.
export async function loopbackCookieHeader(client, targetOrigin, path, existingHeaders = {}, nowSec = Date.now() / 1000) {
  if (!isLoopbackHttp(targetOrigin) || typeof client?.storageState !== 'function') return null
  const url = new URL(path, targetOrigin)
  if (url.origin !== targetOrigin) return null
  const state = await client.storageState()
  const host = url.hostname.toLowerCase()
  const matched = (state?.cookies ?? []).filter(cookie => cookieMatchesRequest(cookie, host, url.pathname, nowSec))
  if (!matched.some(cookie => cookie.secure)) return null
  matched.sort((a, b) => (b.path || '/').length - (a.path || '/').length)
  const existingKey = Object.keys(existingHeaders ?? {}).find(k => k.toLowerCase() === 'cookie')
  const existingVal = existingKey ? String(existingHeaders[existingKey]).trim() : ''
  const existingNames = new Set(
    existingVal ? existingVal.split(';').map(part => part.split('=')[0].trim()).filter(Boolean) : [],
  )
  const jarPairs = matched
    .filter(cookie => !existingNames.has(cookie.name))
    .map(cookie => `${cookie.name}=${cookie.value}`)
  if (!jarPairs.length) return existingVal || null
  return existingVal ? `${existingVal}; ${jarPairs.join('; ')}` : jarPairs.join('; ')
}

// Playwright route.fetch() executes via Node APIRequestContext before Chromium adds
// Sec-Fetch-Site or __Secure- loopback cookies; restore both for verified same-origin API
// routes so dual-port local Next.js -> FastAPI proxies pass backend require_same_origin().
export async function fetchSameOriginRoute(route, targetOrigin, client = null) {
  const req = route.request()
  const rawHeaders = typeof req.allHeaders === 'function' ? await req.allHeaders() : req.headers()
  const headers = Object.fromEntries(
    Object.entries(rawHeaders ?? {}).filter(([k]) => !k.startsWith(':')),
  )
  const fetchSiteKey = Object.keys(headers).find(k => k.toLowerCase() === 'sec-fetch-site')
  const fetchSiteVal = fetchSiteKey ? String(headers[fetchSiteKey]).trim().toLowerCase() : ''
  const originKey = Object.keys(headers).find(k => k.toLowerCase() === 'origin')
  const reqOrigin = originKey ? headers[originKey] : null
  let reqUrl = null
  try {
    reqUrl = new URL(req.url())
  } catch {
    reqUrl = null
  }
  const sameTarget = reqUrl?.origin === targetOrigin
  const sameOrigin = sameTarget && (!reqOrigin || reqOrigin === targetOrigin) &&
    (!fetchSiteKey || fetchSiteVal === 'same-origin')
  if (sameOrigin && !fetchSiteKey) {
    headers['sec-fetch-site'] = 'same-origin'
  }
  if (sameOrigin && client) {
    const cookie = await loopbackCookieHeader(client, targetOrigin, reqUrl.pathname + reqUrl.search, headers)
    if (cookie) {
      for (const key of Object.keys(headers)) {
        if (key.toLowerCase() === 'cookie') delete headers[key]
      }
      headers.cookie = cookie
    }
  }
  return route.fetch({ maxRedirects: 0, headers })
}

// Match frontend listCreatorPackSummaries(): QA summary checks only inspect
// metadata (packId/versionId/versionKind/published/title/contentHash) and must
// not block on synchronous remote OSS cover manifest fetches.
export function qaRequestPath(path, method = 'GET') {
  const verb = String(method || 'GET').toUpperCase()
  if (verb === 'GET' && path === '/api/creator/packs/summary') {
    return '/api/creator/packs/summary?include_covers=false'
  }
  return path
}

async function json(client, path, options = {}, targetOrigin = DEFAULT_REMOTE_ORIGIN) {
  const isGet = !options.method || options.method.toUpperCase() === 'GET'
  const requestPath = qaRequestPath(path, options.method)
  const buildHeaders = async () => {
    const base = { Origin: targetOrigin, 'Cache-Control': 'no-cache', ...options.headers }
    if (!Object.keys(base).some(k => k.toLowerCase() === 'sec-fetch-site')) {
      base['Sec-Fetch-Site'] = 'same-origin'
    }
    const cookie = await loopbackCookieHeader(client, targetOrigin, requestPath, options.headers)
    if (cookie) {
      for (const key of Object.keys(base)) {
        if (key.toLowerCase() === 'cookie') delete base[key]
      }
      base.Cookie = cookie
    }
    return base
  }
  const fetchOnce = async () => client.fetch(targetOrigin + requestPath, {
    ...options, maxRedirects: 0, timeout: 30000,
    headers: await buildHeaders(),
  })
  let response
  try {
    response = await fetchOnce()
  } catch {
    if (!isGet) throw Error('dev request failed at ' + path)
    await new Promise(r => setTimeout(r, 200))
    response = await fetchOnce().catch(() => { throw Error('dev request failed at ' + path) })
  }
  if (!response.ok() && isGet && [502, 503, 504].includes(response.status())) {
    await new Promise(r => setTimeout(r, 200))
    response = await fetchOnce().catch(() => { throw Error('dev request failed at ' + path) })
  }
  if (!response.ok()) throw Error(path + ' HTTP ' + response.status())
  return response.json().catch(() => { throw Error('Invalid dev response at ' + path) })
}

export function importValidationBody(manifest, assets) {
  const content = JSON.stringify(manifest)
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest) ||
      Buffer.byteLength(content) > 1024 * 1024 || !Array.isArray(assets) || assets.length > 32) {
    throw Error('Invalid synthetic import fixture')
  }
  const boundary = 'mtw-' + randomBytes(24).toString('hex')
  const parts = []
  const append = (field, name, mimeType, buffer) => {
    if (!/^[A-Za-z0-9_.-]{1,160}$/.test(name) || name === '.' || name === '..' ||
        !/^[a-zA-Z0-9.+-]+\/[a-zA-Z0-9.+-]+$/.test(mimeType) || !Buffer.isBuffer(buffer)) {
      throw Error('Invalid synthetic asset')
    }
    parts.push(Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${field}"; filename="${name}"\r\nContent-Type: ${mimeType}\r\n\r\n`), buffer, Buffer.from('\r\n'))
  }
  append('manifest', 'game.json', 'application/json', Buffer.from(content))
  for (const asset of assets) append('assets', asset.name, asset.mimeType, asset.buffer)
  parts.push(Buffer.from(`--${boundary}--\r\n`))
  if (parts.reduce((size, part) => size + part.length, 0) > 32 * 1024 * 1024) throw Error('Synthetic import fixture too large')
  return { data: Buffer.concat(parts), headers: { 'Content-Type': 'multipart/form-data; boundary=' + boundary } }
}

export function verifyDeployment(deploy, sha, branch = 'dev') {
  if (deploy.branch !== branch || !/^[0-9a-f]{40}$/.test(sha) ||
      !/^[0-9a-f]{12,40}$/.test(deploy.commit) || !sha.startsWith(deploy.commit)) {
    throw Error('dev deployment does not match verified SHA')
  }
}

async function checkAccount(client, session, email, reviewPack, targetOrigin = DEFAULT_REMOTE_ORIGIN) {
  const headers = { Authorization: 'DokiSession ' + session.session_id }
  const user = await json(client, '/api/auth/me', { headers }, targetOrigin)
  if (!user.id || user.id !== session.user.id || user.email !== email ||
      user.permissions?.some(p => ['admin', 'ops:write'].includes(p))) {
    throw new GuardDenial('Unexpected dev QA identity')
  }
  const wallet = await json(client, '/api/billing/me?includeCatalog=false', { headers }, targetOrigin)
  if (reviewPack) return wallet.creatorFirstStory
  return {
    freeStory: wallet.creatorFirstStory?.status === 'available',
    freeCall: wallet.liveChat?.trial?.remaining > 0,
  }
}

const textReviewStages = new Set(['source', 'chapters', 'locations', 'characters', 'story'])
const resumeBodyKeys = new Set(['autoApprove', 'reviewPolicy', 'deferValidation', 'qaFaults'])
const reviewPolicies = new Set(['milestones', 'auto', 'all'])
const ephemeralPackPattern = /^creator_playtest_[0-9a-f]{32}$/

// Match begin_create's idempotency key for this account, never a pack ID from the page.
export function freeReviewGuard(owner, check, api) {
  let packId
  let adopting
  let resuming = false
  const approved = new Set()
  const rejectedValidationCounts = new Map()
  const maxValidationRetries = 10
  const resumed = new Set()
  const verifyWaiver = async target => {
    const waiver = await check(target)
    if (waiver?.packId !== target || !['held', 'used'].includes(waiver.status)) {
      throw new GuardDenial('Free story confirmation not bound to this pack')
    }
    return waiver
  }
  const singleEntry = async target => {
    const entries = await api('/api/creator/packs/generations')
    const matches = entries.filter(row => row.packId === target)
    if (matches.length !== 1) throw new GuardDenial('QA review stage mismatch')
    return matches[0]
  }
  return {
    arm(key) {
      requireRun(key)
      if (packId || adopting || !owner) throw new GuardDenial('Invalid free story confirmation')
      packId = 'creator_playtest_' + createHash('sha256').update(owner + ':' + key).digest('hex').slice(0, 32)
    },
    async adopt() {
      if (packId) return packId
      if (!owner) throw new GuardDenial('Invalid free story confirmation')
      if (!adopting) {
        adopting = (async () => {
          const waiver = await check(true)
          const target = waiver?.packId
          if (!target || !ephemeralPackPattern.test(target) || !['held', 'used'].includes(waiver.status)) {
            throw new GuardDenial('Free story confirmation not bound to this pack')
          }
          const entry = await singleEntry(target)
          const textReview = entry.status === 'review' && textReviewStages.has(entry.reviewStage)
          const textPending = entry.status === 'pending' && entry.resumable === true && !entry.reviewStage &&
            textReviewStages.has(entry.checkpointStep)
          if (entry.error || (!textReview && !textPending)) {
            throw new GuardDenial('QA review stage mismatch')
          }
          if (packId && packId !== target) throw new GuardDenial('Invalid free story confirmation')
          packId = target
          return packId
        })().finally(() => { adopting = undefined })
      }
      return adopting
    },
    async approve(path, method, body) {
      const stage = body?.stage
      if (!packId || path !== '/api/creator/packs/' + packId + '/generation-checkpoint' ||
          method !== 'PATCH' || !textReviewStages.has(stage) ||
          !body.payload || typeof body.payload !== 'object' || Array.isArray(body.payload) ||
          Object.keys(body).length !== 2 || approved.has(stage)) throw new GuardDenial('QA review not permitted')
      approved.add(stage)
      try {
        await verifyWaiver(packId)
        const entry = await singleEntry(packId)
        if (entry.status !== 'review' || entry.reviewStage !== stage || entry.error) {
          throw new GuardDenial('QA review stage mismatch')
        }
      } catch (error) {
        approved.delete(stage)
        throw error
      }
    },
    releaseApproval(stage) {
      if (!textReviewStages.has(stage) || !approved.has(stage)) return false
      const next = (rejectedValidationCounts.get(stage) ?? 0) + 1
      if (next > maxValidationRetries) return false
      rejectedValidationCounts.set(stage, next)
      approved.delete(stage)
      return true
    },
    async resume(path, method, headers = {}, body = null) {
      if (!packId || resuming || path !== '/api/creator/packs/' + packId + '/resume/stream' || method !== 'POST') {
        throw new GuardDenial('Paid retries and extra media are disabled')
      }
      const normalized = Object.fromEntries(
        Object.entries(headers || {}).map(([k, v]) => [k.toLowerCase(), v]),
      )
      const startMode = normalized['x-doki-start-mode']
      if (normalized['x-card-confirmation'] || (startMode && startMode !== 'continue_review')) {
        throw new GuardDenial('Paid retries and extra media are disabled')
      }
      if (body !== null && body !== undefined) {
        if (typeof body !== 'object' || Array.isArray(body) ||
            Object.keys(body).some(k => !resumeBodyKeys.has(k)) ||
            (body.autoApprove !== undefined && body.autoApprove !== null && typeof body.autoApprove !== 'boolean') ||
            (body.reviewPolicy !== undefined && body.reviewPolicy !== null && !reviewPolicies.has(body.reviewPolicy)) ||
            (body.deferValidation !== undefined && body.deferValidation !== null && typeof body.deferValidation !== 'boolean') ||
            (body.qaFaults !== undefined && body.qaFaults !== null && (!Array.isArray(body.qaFaults) || body.qaFaults.length > 0))) {
          throw new GuardDenial('Paid retries and extra media are disabled')
        }
      }
      resuming = true
      try {
        await verifyWaiver(packId)
        const entry = await singleEntry(packId)
        const step = entry.checkpointStep
        if (entry.status !== 'pending' || entry.resumable !== true || entry.reviewStage || entry.error ||
            !textReviewStages.has(step) || resumed.has(step)) {
          throw new GuardDenial('Paid retries and extra media are disabled')
        }
        resumed.add(step)
      } finally {
        resuming = false
      }
    },
  }
}

// Pin the public sources. A catalog entry cannot choose a new account or a write target.
const stories = new Map([
  ['en', ['escape_manhattan_en', 'Escape from Manhattan']],
  ['zh', ['creator_6ff052c3fa29effcf2c215f7bf1cef3a', '奪回我的週末']],
])
const protectedBaselineTitles = new Set([...stories.values()].map(([, name]) => 'QA · ' + name))
const creatorUiArtifactPath = /^\/api\/creator\/packs\/([A-Za-z0-9_-]{1,100})\/ui\/artifact$/

// Only clearing the UI layout binding on a mutable private draft is permitted as a creator DELETE.
export function parseCreatorUiArtifactClear(rawUrl, method, headers, body, sessionId) {
  if (method !== 'DELETE' || typeof rawUrl !== 'string' || typeof sessionId !== 'string' || !sessionId) return null
  let url
  try { url = new URL(rawUrl) } catch { return null }
  if (url.search || url.hash) return null
  const rawPathname = rawUrl.split(/[?#]/, 1)[0].slice(url.origin.length)
  if (rawPathname !== url.pathname || /[%\\]|\/\//.test(rawPathname)) return null
  const match = creatorUiArtifactPath.exec(url.pathname)
  if (!match) return null
  const authEntries = Object.entries(headers ?? {}).filter(([k]) => k.toLowerCase() === 'authorization')
  if (authEntries.length !== 1 || authEntries[0][1] !== 'DokiSession ' + sessionId) return null
  if (!isPlainObject(body)) return null
  const keys = Object.keys(body)
  if (!keys.length || !keys.every(k => k === 'versionId' || k === 'expectedHash')) return null
  if (typeof body.versionId !== 'string' || body.versionId.length < 1 || body.versionId.length > 80 ||
      /[\s/\\]/.test(body.versionId)) return null
  if (body.expectedHash !== undefined && body.expectedHash !== null &&
      (typeof body.expectedHash !== 'string' || body.expectedHash.length > 64)) return null
  return { packId: match[1], versionId: body.versionId }
}

function storySource(catalog, group, language) {
  const pair = catalog ? catalog[group]?.[language] : (group === 'gameplay' ? stories : reviewSources).get(language)
  if (!['en', 'zh'].includes(language) || !Array.isArray(pair) || pair.length !== 2) throw Error('Unknown QA story source')
  return pair
}

export function isMutableDraftForUiClear(summary, packId, versionId, catalog) {
  const rows = summary?.packs ?? summary
  if (!Array.isArray(rows)) return false
  const matches = rows.filter(row => row?.packId === packId)
  if (matches.length !== 1) return false
  const [row] = matches
  if (row.visibility !== 'private' || row.published !== false || row.versionKind !== 'draft' ||
      row.canEdit === false || (row.draftVersionId ?? row.versionId) !== versionId) {
    return false
  }
  return typeof row.title === 'string' && row.title.trim().length > 0 && !protectedBaselineTitles.has(row.title) &&
    !Object.values(catalog?.gameplay ?? {}).some(([, title]) => row.title === 'QA · ' + title)
}

export async function ensureStory(language, owner, api, { existingOnly = false, catalog } = {}) {
  if (!stories.has(language) || !owner) throw Error('Unknown QA story or owner')
  if (typeof existingOnly !== 'boolean') throw Error('Invalid QA story lookup')
  return privateFork(language, owner, api, storySource(catalog, "gameplay", language), 'QA · ', undefined, existingOnly)
}

// The Manhattan giver leaves after chapter one. Use a separate copy from the editable review fixture.
export async function ensureRouteRecap(language, owner, api, check, catalog) {
  if (!stories.has(language) || !owner) throw Error('Unknown QA recap language or owner')
  await check()
  const source = storySource(catalog, language === 'en' ? 'review' : 'gameplay', language)
  const draft = await privateFork(language, owner, api, source, 'QA · ', check)
  return routeRecapEntry(draft, api)
}

// Return a checked entry point, never start a journey or change a save here.
export async function routeRecapEntry({packId, title}, api) {
  if (!/^proj_[a-f0-9]{16}$/.test(packId)) throw Error('Unexpected QA fork ID')
  const {versionId, published} = await api('/api/game/owner-playtest?packId=' + packId)
  if (published !== false || !/^(?:pv_)?[a-f0-9]{32}$/.test(versionId)) throw Error('Expected a private QA version')
  const id = 'playtest_' + versionId
  const {pack, entry} = await api('/api/game/playtest-content?packId=' + id)
  const listingEntry = await api('/api/game/playtest-entry?packId=' + id)
  const listing = listingEntry.listing
  if (![entry, listingEntry].every(e => e?.packId === id && e.sourcePackId === packId && e.versionId === versionId) ||
      pack?.packId !== packId || pack.manifest?.actionRulesVersion !== 3 || listing?.quota !== null ||
      !Array.isArray(listing.slots)) throw Error('QA playtest identity or quota mismatch')
  const empty = listing.slots.find(s => s.packId === id && s.status === 'empty' && s.canCreate === true &&
    Number.isSafeInteger(s.slot) && s.slot > 0 && listing.slots.filter(row => row.slot === s.slot).length === 1)
  if (!empty) throw Error('No empty private QA playtest slot')
  const chapters = pack.manifest.story_chapters?.chapters ?? []
  const [first, next] = chapters
  if (!next || pack.manifest.story_chapters.playable_chapter_count === 1 ||
      !(first.recap ?? first.objective)?.trim()) throw Error('Missing QA chapter recap')
  for (const questId of first.main_quest_ids ?? []) {
    const quest = pack.entities.find(e => e.kind === 'quest' && e.id === questId && e.v3_native)
    const npc = quest && pack.entities.find(e => e.kind === 'npc' && e.id === quest.giver_id)
    if (!npc) continue
    const position = next.npc_positions?.find(p => p.npc_id === npc.id)
    const room = position && pack.entities.find(e => e.kind === 'room' && e.id === position.room_id)
    if (!room || !next.npc_ids?.includes(npc.id) || !next.room_ids?.includes(room.id)) continue
    for (const node of quest.nodes) {
      if (node.node_role !== 'objective') continue
      const routes = (node.automatic_transitions ?? []).filter(e => ['active','completed'].includes(e.status ?? 'active'))
      const labels = routes.map(e => e.reason?.trim())
      if (routes.length < 2 || !routes.every(e => e.to && e.to === routes[0].to &&
          (e.status ?? 'active') === (routes[0].status ?? 'active') && e.id) ||
          new Set(routes.map(e => e.id)).size !== routes.length || new Set(labels).size !== routes.length ||
          labels.some(l => !l || l === node.objective?.trim())) continue
      const query = new URLSearchParams({packId, entry:'works', saveSlot:String(empty.slot)})
      return {title, saveSlot:empty.slot, path:'/create/playtest/' + versionId + '?' + query,
        chapter:first.title, questId, quest:quest.name, npc:npc.name, npcId:npc.id,
        nextChapter:next.title, nextRoom:room.name, nextRoomId:room.id, node:node.id, objective:node.objective,
        routes:routes.map((e,i) => ({id:e.id, label:labels[i]}))}
    }
  }
  throw Error('Missing distinct V3 first chapter routes or returning NPC')
}

// These public templates include the authoring checkpoint needed for V3 editing.
// Keep mutable fixtures distinct from the two protected gameplay baselines.
const reviewSources = new Map([
  ['en', ['creator_13d69a1afb2207b2040338c460a2d401', 'The Rescue Window']],
  ['zh', ['creator_c83880dffc6238ef53005de7f4bfc802', '孤燈疑潮']],
])

function chainFixture(language, frame) {
  const en = language === 'en'
  const { tools, lootPools } = frame.toolFramework
  const assetId = en ? 'tea_flask' : 'hot_soup'
  if (!lootPools?.some(p => p.roomId === 'room_1' && p.stock?.[assetId] > 0) ||
      lootPools.some(p => p.id === 'qa_supplies') || tools.some(t => t.id?.startsWith('qa_supply_'))) {
    throw Error('Unexpected V3 review template or partial fixture')
  }
  const pool = { id: 'qa_supplies', label: en ? 'Spare supplies' : '備用補給', scope: 'room',
    roomId: 'room_1', tier: 'low', stock: { [assetId]: 2 }, maxClaimPerAction: 1, allowPressOn: true }
  const common = { roomIds: ['room_1'], chapterIds: ['chapter_1'], costAtoms: [], failureAtoms: [],
    allowedRiskTiers: ['steady'], budgetClass: 'low', intentTone: 'neutral' }
  const start = { ...common, id: 'qa_supply_open', pressOnToolId: 'qa_supply_take',
    label: en ? 'Check the reserve shelf' : '檢查備用架', shortLabel: en ? 'Check shelf' : '檢查架子',
    llmDescription: en ? 'Look for a spare flask on the shelf.' : '看看架上還有沒有熱湯。',
    fallbackText: en ? 'Check the shelf.' : '檢查架子。',
    successAtoms: [{ kind: 'pending_loot.stage', poolId: pool.id, assetId, quantity: 1 }] }
  const finish = { ...common, id: start.pressOnToolId, requiresPendingLoot: true,
    label: en ? 'Take the flask' : '取走熱湯', shortLabel: en ? 'Take flask' : '取湯',
    llmDescription: en ? 'Pack the spare flask for later.' : '收好找到的熱湯，留待稍後飲用。',
    futurePayoffHint: en ? 'Save it for the journey.' : '留在路上喝。',
    revealBeat: en ? 'The flask is warm.' : '湯還熱著。',
    fallbackText: en ? 'Take the flask with you.' : '帶上熱湯。',
    successAtoms: [{ kind: 'pending_loot.commit' }] }
  return { baseline: frame.baseline, toolFramework: { ...frame.toolFramework,
    tools: [...tools, start, finish], lootPools: [...lootPools, pool] } }
}

export async function ensureReviewDraft(language, owner, api, check, catalog) {
  if (!reviewSources.has(language) || !owner) throw Error('Unknown QA review source or owner')
  const draft = await privateFork(language, owner, api, storySource(catalog, 'review', language), 'QA V3 · ', check)
  if (!/^proj_[a-f0-9]{16}$/.test(draft.packId)) throw Error('Unexpected QA fork ID')
  const path = '/api/creator/packs/' + draft.packId + '/v3-framework'
  let writeError
  for (let pass = 0; pass < 2; pass++) {
    const preview = await api('/api/creator/packs/' + draft.packId + '/deck-preview')
    if (preview.packId !== draft.packId || preview.visibility !== 'private' || preview.published !== false ||
        preview.canEdit !== true || preview.versionKind !== 'draft' || preview.actionRulesVersion !== 3) {
      throw Error('Unsafe QA review preview')
    }
    const frame = await api(path)
    const tools = frame.toolFramework?.tools
    if (frame.editable !== true || frame.actionRulesVersion !== 3 || !frame.baseline ||
        !Array.isArray(tools) || !tools.length) throw Error('QA fork has no editable V3 framework')
    const opener = tools.find(t => t.id === 'qa_supply_open')
    const target = tools.find(t => t.id === 'qa_supply_take')
    const compiled = preview.manifest?.tools
    if (opener && opener.pressOnToolId === target?.id && target?.requiresPendingLoot === true &&
        compiled?.some(t => t.id === opener.id && t.pressOnToolId === target.id) &&
        compiled.some(t => t.id === target.id && t.requiresPendingLoot === true &&
          ['futurePayoffHint', 'revealBeat', 'fallbackText'].every(field => target[field] && t[field] === target[field]))) {
      return { ...draft, from: opener.id, to: target.id, toolCount: tools.length }
    }
    if (pass) break
    const data = chainFixture(language, frame)
    await check()
    // A timeout may follow a successful compile. Only read back, never replay the write.
    try { await api(path, { method: 'PUT', data }) } catch (error) { writeError = error }
  }
  throw writeError ?? Error('QA chain not found after save')
}

const fallbackAction = (
  'Inspect the archive records and compare every date with the official passenger list before asking ' +
  'the station clerk whether the last rescue boat left the harbor'
)
const fallbackChecks = new Map([
  ['explicit', { fallbackText: fallbackAction }],
  ['derived', { label: fallbackAction }],
  ['quoted', { label: 'Read the warning aloud.', shortLabel: 'Read Warning',
    fallbackText: 'Read the warning "Do not light the beacon. Wait for the third bell." aloud to the keeper before asking her to identify the handwriting on the last page of her notes.' }],
  ['name', { label: 'Ask 老秦 to ' + fallbackAction.toLowerCase(), shortLabel: undefined }],
  ['period', { fallbackText: fallbackAction + '.' }],
  ['exclamation', { fallbackText: fallbackAction + '!' }],
  ['ellipsis', { fallbackText: fallbackAction + '...' }],
])

export async function ensureFallbackDraft(scenario, owner, api, check, catalog) {
  const copy = fallbackChecks.get(scenario)
  if (!copy || !owner || typeof check !== 'function') throw Error('Unknown fallback QA scenario or owner')
  await check()
  const draft = await privateFork('en', owner, api, storySource(catalog, 'review', 'en'), 'QA DOKI-343 ' + scenario + ' · ', check)
  if (!/^proj_[a-f0-9]{16}$/.test(draft.packId)) throw Error('Unexpected fallback QA fork ID')

  const path = '/api/creator/packs/' + draft.packId
  const id = 'qa_343_fallback'
  const flag = 'qa_343_records_checked'
  const tool = {
    id, isFallback: true, label: 'Inspect the archive records.', shortLabel: 'Inspect Records',
    llmDescription: 'Compare the archived records with the passenger list.',
    revealBeat: 'The keeper confirms every missing name and hands you the complete departure ledger.',
    allowedRiskTiers: ['steady'], budgetClass: 'low', costAtoms: [], failureAtoms: [],
    successAtoms: [{ kind: 'fact.set', target: flag, value: true }],
    ...copy,
  }
  const read = async () => {
    const preview = await api(path + '/deck-preview')
    if (preview.packId !== draft.packId || preview.visibility !== 'private' || preview.published !== false ||
        preview.canEdit !== true || preview.versionKind !== 'draft' || preview.actionRulesVersion !== 3 ||
        !Array.isArray(preview.manifest?.tools)) {
      throw Error('Unsafe English fallback QA preview')
    }
    // The compact deck preview can omit language; verify it on the same draft.
    const detail = preview.manifest.language === undefined ? await api(path) : preview
    if (detail.packId !== draft.packId || detail.visibility !== 'private' || detail.published !== false ||
        detail.versionKind !== 'draft' || detail.manifest?.language !== 'en' ||
        (detail !== preview && (typeof preview.versionId !== 'string' || !preview.versionId ||
          detail.versionId !== preview.versionId))) {
      throw Error('Unsafe English fallback QA draft language or version')
    }
    const frame = await api(path + '/v3-framework')
    const tools = frame.toolFramework?.tools
    if (frame.editable !== true || frame.actionRulesVersion !== 3 || !frame.baseline ||
        !Array.isArray(tools) || !tools.length) throw Error('No editable fallback QA framework')
    return { frame, tools, compiled: preview.manifest.tools }
  }
  const ready = ({ tools, compiled }) => {
    const matches = rows => rows.filter(row => row.id === id)
    const [stored] = matches(tools)
    const [playable] = matches(compiled)
    return [tools, compiled].every(rows => matches(rows).length === 1 &&
      !rows.some(row => row.isFallback === true && row.id !== id)) &&
      (tool.fallbackText === undefined ? !stored?.fallbackText || stored.fallbackText === tool.label :
        stored?.fallbackText === tool.fallbackText) &&
      [stored, playable].every(row => row.isFallback === true && row.label === tool.label &&
        row.revealBeat === tool.revealBeat && (tool.shortLabel || !row.shortLabel) &&
        (row.fallbackText || row.label) === (tool.fallbackText || tool.label) &&
        row.successAtoms?.some(atom => atom.kind === 'fact.set' && atom.target === flag && atom.value === true))
  }
  const before = await read()
  if (!ready(before)) {
    if ([...before.tools, ...before.compiled].some(row => row.id === id || row.isFallback === true)) {
      throw Error('Unexpected existing fallback tool in dedicated QA draft')
    }
    await check()
    const { frame } = before
    const data = { baseline: frame.baseline, toolFramework: { ...frame.toolFramework, tools: [...before.tools, tool] } }
    let writeError
    try { await api(path + '/v3-framework', { method: 'PUT', data }) } catch (error) { writeError = error }
    if (!ready(await read())) throw writeError ?? Error('Fallback QA tool missing after save')
  }
  return { ...draft, scenario, toolId: id, flag, revealBeat: tool.revealBeat }
}

async function privateFork(language, owner, api, [source, name], prefix, check, existingOnly = false) {
  const title = prefix + name
  const lookup = async () => {
    const { projects } = await api('/api/studio/projects')
    const matches = projects.filter(p => p.title === title)
    if (!matches.length) return null
    const [p] = matches
    if (matches.length !== 1 || !p.packId || p.packId === source || p.visibility !== 'private' ||
        String(p.ownerUserId) !== String(owner) || p.currentVersion?.status !== 'draft') {
      throw Error('Ambiguous or unsafe QA draft')
    }
    return p.packId
  }
  let packId = await lookup()
  if (!packId && existingOnly) throw Error('Existing QA draft unavailable')
  if (!packId) {
    const { market } = await api('/api/plaza', { headers: { 'X-Doki-Content-Language': language === 'en' ? 'en' : 'zh-TW' } })
    if (!market.some(p => p.packId === source && p.playable && p.title === name &&
        (language === 'en' ? p.language === 'en' : /^zh(-|$)/.test(p.language)))) {
      throw Error('QA source unavailable')
    }
    // A lost POST response may already have created a draft. Only read back, never replay.
    await check?.()
    await api('/api/studio/projects/fork', { method: 'POST', data: { templatePackId: source, title } })
      .catch(() => null)
    for (const delay of [0, 1000, 3000, 6000]) {
      if (delay) await new Promise(resolve => setTimeout(resolve, delay))
      packId = await lookup()
      if (packId) break
    }
    if (!packId) throw Error('QA draft creation unconfirmed')
  }
  const summaries = await api('/api/creator/packs/summary')
  const rows = (summaries.packs ?? summaries).filter(p => p.packId === packId)
  if (rows.length !== 1 || rows[0].versionKind !== 'draft' || rows[0].published !== false ||
      rows[0].title !== title || rows[0].authoringOnly === true) throw Error('QA draft not ready')
  return { packId, title }
}

export function freeDialogue(receipt, body) {
  return receipt?.capability === 'play.chat' && receipt.amount === 0 && receipt.paidAmount === 0 &&
    receipt.bonusAmount === 0 && receipt.packId === body.packId && receipt.feeSource === body.feeSource &&
    ['reserved', 'settled'].includes(receipt.status) && /^ch_[a-f0-9]{24}$/.test(receipt.chargeId)
}

export function freeRequest(path, body, trials, dialogues = new Set()) {
  if (['/api/auth/onboarding/claim', '/api/billing/play-chat/quote',
       '/api/billing/subscriptions/free/claim'].includes(path)) return true
  if (path === '/api/billing/play-chat/reserve') {
    return body?.amountMax === 0 && !body.paidConfirmed && ['free', 'launch', 'video'].includes(body.feeSource)
  }
  if (path === '/api/billing/live-chat/reserve') return body?.expectedFree === true
  const chat = /^\/api\/billing\/charges\/(ch_[a-f0-9]{24})\/(?:settle|release)$/.exec(path)
  if (chat) return dialogues.has(chat[1])
  const match = /^\/api\/billing\/live-chat\/(ch_[a-f0-9]+)\/(?:connected|tick|settle)$/.exec(path)
  return !!match && trials.has(match[1])
}

function fullSaveList({ quota, capacity, slots, otherLanguageSaves, unresolvedSaveCount }) {
  if (!Number.isSafeInteger(quota?.limit) || quota.limit < 1 ||
      !Number.isSafeInteger(quota.used) || quota.used < 0) throw Error('Unknown save quota')
  if (quota.used < quota.limit) return []
  if (quota.used !== quota.limit || capacity?.free !== quota.limit || capacity.purchased !== 0 ||
      capacity.bundle !== 0 || capacity.membership !== 0 || unresolvedSaveCount !== 0 ||
      !Array.isArray(slots) || !Array.isArray(otherLanguageSaves)) throw Error('Unsafe save capacity')
  const rows = [...slots.filter(s => s.status !== 'empty'), ...otherLanguageSaves]
  if (rows.length !== quota.used || new Set(rows.map(s => JSON.stringify([s.packId, s.slot]))).size !== quota.used ||
      rows.some(s => typeof s.packId !== 'string' || !s.packId.trim() || s.packId.length > 64 ||
        !Number.isSafeInteger(s.slot) || s.slot < 1 || s.slot > quota.limit ||
        !/^[a-f0-9]{64}$/.test(s.deletionVersion) ||
        !/^\d{4}-\d\d-\d\dT.*(Z|[+-]\d\d:\d\d)$/.test(s.savedAt) || !Number.isFinite(Date.parse(s.savedAt)))) {
    throw Error('Incomplete save inventory')
  }
  rows.sort((a, b) => Date.parse(a.savedAt) - Date.parse(b.savedAt))
  if (rows.length > 1 && Date.parse(rows[0].savedAt) === Date.parse(rows[1].savedAt)) {
    throw Error('Ambiguous oldest save')
  }
  return rows
}

// The caller supplies no account, pack, slot or version. Never replay an uncertain deletion.
export function saveSpaceGuard(check, api) {
  let busy = false
  let uncertain = false
  const list = () => api('/api/game/slots?allWorlds=true&includeOtherLanguageSaves=true')
  return async () => {
    if (busy || uncertain) throw Error('Save cleanup pending or unconfirmed')
    busy = true
    try {
      await check()
      const before = await list()
      const [target] = fullSaveList(before)
      if (!target) return { deleted: false, quota: before.quota }
      const { packId, slot, deletionVersion, savedAt } = target
      await check()
      const fresh = await list()
      const [oldest] = fullSaveList(fresh)
      if (!oldest || fresh.quota.limit !== before.quota.limit || oldest.packId !== packId ||
          oldest.slot !== slot || oldest.deletionVersion !== deletionVersion || oldest.savedAt !== savedAt) {
        throw Error('Save inventory changed')
      }
      uncertain = true
      const params = new URLSearchParams({ packId, saveSlot: String(slot) })
      const result = await api('/api/game/save?' + params, {
        method: 'DELETE', data: { confirm: true, deletionVersion },
      })
      const { quota } = await list()
      if (result.deleted !== true || result.packId !== packId || result.slot !== slot ||
          quota?.limit !== before.quota.limit || quota.used !== before.quota.used - 1 ||
          result.quota?.used !== quota.used || result.quota.limit !== quota.limit) {
        throw Error('Save cleanup unconfirmed')
      }
      uncertain = false
      return { deleted: true, slot, savedAt, quota }
    } finally {
      busy = false
    }
  }
}

function requireRun(runId) {
  if (!/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(runId)) throw new GuardDenial('Invalid QA Run UUID')
}

// Leave the page blank so the caller can hold hydration before the first navigation.
async function guestBrowser(repo, runId, sha, { mobileFeedFixture } = {}) {
  requireRun(runId)
  const server = ensureLocalServer(repo, sha, { mobileFeedFixture })
  const targetOrigin = server.origin
  const profile = server.settings?.accounts
  let browser
  try {
    const { chromium } = qaPlaywright(repo, server)
    browser = await chromium.launch()
    const rawClose = browser.close.bind(browser)
    browser.close = async (...args) => {
      try { return await rawClose(...args) } finally { server.release() }
    }
    browser.once?.('disconnected', () => server.release())
    const guestLocale = profile?.guest_locale ?? 'zh-TW'
    const context = await browser.newContext({ baseURL: targetOrigin, locale: guestLocale, serviceWorkers: 'block',
      extraHTTPHeaders: { 'Accept-Language': guestLocale + ',en;q=0.9' } })
    const cookies = gateCookies(targetOrigin, server)
    if (cookies.length) await context.addCookies(cookies)
    const check = async () => verifyDeployment(await json(context.request, server.deployPath, {}, targetOrigin), sha, server.settings?.branch)
    await check()
    // Local ports are outside Google's allowed origins. These checks only exercise email login.
    if (isLoopbackHttp(targetOrigin)) {
      await context.route(url => url.origin === 'https://accounts.google.com' && url.pathname === '/gsi/client',
        route => {
          const request = route.request()
          if (request.method() !== 'GET' || request.resourceType() !== 'script') return route.fallback()
          return route.fulfill({
            contentType: 'application/javascript',
            body: 'window.google = { accounts: { id: { initialize() {}, renderButton() {} } } }',
          })
        })
    }
    return { browser, context, page: await context.newPage(), check, origin: targetOrigin, settings: server.settings }
  } catch (error) {
    if (browser) await browser.close()
    else server.release()
    throw error
  }
}

export async function openGuestQA(repo, runId, sha, { mobileFeedFixture } = {}) {
  const qa = await guestBrowser(repo, runId, sha, { mobileFeedFixture })
  try {
    await qa.context.route('**/api/auth/**', route =>
      ['GET', 'HEAD', 'OPTIONS'].includes(route.request().method()) ? route.continue() : route.abort('blockedbyclient'))
    return qa
  } catch (error) {
    await qa.browser.close()
    throw error
  }
}

// A pre-authenticated openQA page would skip the login dialog and its navigation callback.
export async function verifyHeaderCreateLogin(repo, runId, sha) {
  const { browser, context, page, check, origin: targetOrigin, settings } = await guestBrowser(repo, runId, sha)
  const profile = settings?.accounts
  let account
  try {
    const errors = []
    page.on('pageerror', () => errors.push('pageerror'))
    page.on('console', message => { if (message.type() === 'error') errors.push('console') })
    page.on('response', response => {
      try {
        if (new URL(response.url()).origin === targetOrigin && response.status() >= 400) errors.push(response.status())
      } catch {
        // Ignore non-URL or data responses.
      }
    })
    page.on('framenavigated', frame => {
      if (frame === page.mainFrame() && new URL(frame.url()).pathname.startsWith('/scripts/')) errors.push('play')
    })
    const home = await page.goto(profile?.resources.guest_entry ?? '/', { waitUntil: 'domcontentloaded' })
    if (!home?.ok() || page.url() !== targetOrigin + '/') throw Error('dev guest homepage unavailable')
    const create = page.getByRole('button', { name: '創作', exact: true })
    await create.waitFor()
    const key = 'dokiworlds:guest-pending-play'
    const ready = await page.evaluate(key => {
      if (localStorage.getItem('dokiworlds:session-id') || localStorage.getItem('dokiworlds:session-snapshot')) return false
      sessionStorage.setItem(key, 'earlier-pack')
      return sessionStorage.getItem(key) === 'earlier-pack'
    }, key)
    if (!ready) throw Error('Cannot prepare anonymous pending play intent')
    await create.click()
    const dialog = page.getByRole('dialog', { name: '登入', exact: true })
    await dialog.waitFor()
    await check()
    const code = fixedCode(repo, { settings })
    account = await acquireAccount({ profile, waitMs: profile?.wait_ms ?? 30000, pollMs: profile?.poll_ms ?? 2000 })
    let session
    try {
      if (new URL(page.url()).origin !== targetOrigin) throw Error()
      await dialog.locator('input[type="email"]').fill(account.email)
      await dialog.getByRole('button', { name: '傳送驗證碼', exact: true }).click()
      await dialog.locator('input[inputmode="numeric"]').fill(code)
      const [response] = await Promise.all([
        page.waitForResponse(targetOrigin + '/api/auth/email/verify'),
        dialog.getByRole('button', { name: '驗證並登入', exact: true }).click(),
      ])
      if (!response.ok()) throw Error()
      session = await response.json()
    } catch {
      // Playwright fill errors can include the email or code.
      throw Error('QA email verification failed in the creation dialog')
    }
    if (!/^[0-9a-f]{32}$/.test(session?.session_id) || session.user?.email !== account.email) {
      throw Error('Invalid dev browser login')
    }
    await checkAccount(context.request, session, account.email, undefined, targetOrigin)
    await page.waitForURL(url => url.origin === targetOrigin && url.pathname === '/create')
    const cleared = await page.evaluate(key => sessionStorage.getItem(key) === null, key)
    if (!cleared) throw Error('Pending play intent survived creation login')
    await check()
    if (errors.length) throw Error('Unexpected creation login events: ' + errors.join(', '))
    return { slot: account.slot, destination: '/create', cleared, origin: targetOrigin }
  } finally {
    try { await browser.close() } finally { account?.release() }
  }
}

// Only the owner of this browser's exclusive slot can prepare a new short story.
// Reconnecting to a running generation must never replenish its waiver.
export async function prepareFreeStory(verify, invoke) {
  const prior = await verify(true)
  if (prior?.status === 'available') return 'available'
  if (prior?.status === 'held' || prior?.status === 'none') return prior.status
  if (prior?.status !== 'used' || !prior.packId) throw Error('Unknown QA first story state')
  const result = await invoke('prepare')
  if (result?.status === 'pending') return 'pending'
  if (!['reset', 'available'].includes(result?.status) || (await verify(true))?.status !== 'available') {
    throw Error('QA first story reset could not be verified')
  }
  return result.status
}

export function timeBindingProof(output, sha) {
  const lines = output.trim().split(/\r?\n/)
  const result = JSON.parse(lines.at(-1))
  const proof = result?.cases?.['time-binding']
  const evidence = lines.find(line => line.startsWith('evidence '))?.slice(9)
  if (!evidence || result?.environment !== 'isolated' || result.version?.deployed_sha !== sha ||
      result.passed !== true || proof?.passed !== true || proof.pytest !== 5 ||
      proof.evidence !== 'isolated_executor_only') throw Error('Invalid isolated time binding evidence')
  return { sha, evidence, checks: proof.pytest, scope: proof.evidence }
}

// The feasibility endpoint prefers the draft. Never attach its evidence to a
// different published revision, even when both rows have the same pack ID.
async function publishedStoryEvidence(api, packHash) {
  const summaries = await api('/api/creator/packs/summary')
  const matches = (summaries.packs ?? summaries).filter(row =>
    row.published === true && row.visibility === 'public' && row.versionKind === 'published' &&
    /^creator_[a-f0-9]{32}$/.test(row.packId) &&
    createHash('sha256').update(row.packId).digest('hex').slice(0, 10) === packHash)
  if (matches.length !== 1) throw Error('Expected one published story for the original QA account')
  const [row] = matches
  const path = '/api/creator/packs/' + row.packId
  const status = await api(path + '/status')
  const report = await api(path + '/feasibility')
  if (!row.versionId || !/^[a-f0-9]{64}$/.test(row.contentHash) || status.packId !== row.packId ||
      status.published !== true || status.contentHash !== row.contentHash || report.contentHash !== row.contentHash) {
    throw Error('Published story and feasibility report do not match')
  }
  const advances = []
  for (const route of Object.values(report.routes ?? {})) {
    for (const step of route.steps ?? []) {
      const toolId = step.request?.toolId
      const resolved = step.questResults?.toolResolution
      if (!toolId || resolved?.toolId !== toolId || resolved.passed !== true) continue
      for (const effect of step.effects ?? []) {
        if (effect.type === 'time' && effect.target === 'clock' && effect.operation === 'advance' &&
            effect.reason === toolId && Number.isInteger(effect.value) && effect.value > 0) {
          advances.push({ toolId, amount: effect.value })
        }
      }
    }
  }
  return { pack: packHash, versionId: row.versionId, contentHash: row.contentHash, status: 'published',
    playability: report.status === 'passed' && report.previewEligible === true,
    issueCodes: report.issues.map(issue => issue.code), advances }
}


const sandboxPath = '/api/authoring/v1/sandbox/sessions'
const sandboxScope = 'authoring:sandbox'
const sandboxIdPattern = /^sb_[a-f0-9]{32}$/
const tokenIdPattern = /^tok_[a-f0-9]{24}$/
const devicePath = '/api/auth/cli/device/'
const tokenList = '/api/auth/tokens'

function sandboxOnly(scopes) {
  return Array.isArray(scopes) && scopes.length === 1 && scopes[0] === sandboxScope
}

export async function issueSandboxAccess(api, verify, owner, use, report = () => {}) {
  const clientName = 'mtw-sandbox-reload-' + randomBytes(16).toString('hex')
  let approved = false
  let tokenId
  try {
    await verify()
    const device = await api(devicePath + 'start', 'POST', { clientName, scopes: [sandboxScope] })
    if (!/^DK-[A-Z0-9]{6}$/.test(device?.userCode) ||
        !/^dkd_[\w-]{32}$/.test(device?.deviceCode) || !sandboxOnly(device.scopes)) {
      throw Error('Invalid QA device challenge')
    }
    const status = await api(devicePath + 'status?code=' + device.userCode, 'GET')
    if (status?.userCode !== device.userCode || status.clientName !== clientName ||
        status.status !== 'pending' || status.membershipEligible !== true || !sandboxOnly(status.scopes)) {
      throw Error('QA device challenge is ineligible or changed')
    }
    await verify()
    approved = true
    const grant = await api(devicePath + 'approve', 'POST', { userCode: device.userCode })
    if (grant?.ok !== true || grant.userCode !== device.userCode ||
        !tokenIdPattern.test(grant.tokenId) || !sandboxOnly(grant.scopes)) {
      throw Error('Invalid QA device approval')
    }
    tokenId = grant.tokenId
    const pickup = await api(devicePath + 'poll', 'POST', { deviceCode: device.deviceCode })
    if (pickup?.status !== 'approved' || pickup.user?.id !== String(owner) ||
        !/^doki_pat_[\w-]{32}$/.test(pickup.accessToken) || !sandboxOnly(pickup.scopes) ||
        typeof grant.tokenPrefix !== 'string' || grant.tokenPrefix.length !== 16 ||
        pickup.tokenPrefix !== grant.tokenPrefix || pickup.accessToken.slice(0, 16) !== grant.tokenPrefix) {
      throw Error('Invalid QA CLI identity or scope')
    }
    return await use(pickup.accessToken)
  } finally {
    if (approved) {
      try {
        // The unique server-side name also identifies a grant if the approve response was lost.
        const find = async () => {
          const inventory = await api(tokenList, 'GET')
          const tokens = inventory?.tokens
          if (!Array.isArray(tokens)) throw Error('Invalid QA token inventory')
          const rows = tokens.filter(row => row.name === clientName)
          if (rows.length > 1 || rows.some(row => !tokenIdPattern.test(row.id) ||
              (tokenId && row.id !== tokenId))) throw Error('Unexpected QA token inventory')
          return rows[0]
        }
        const row = await find()
        if (tokenId && !row) throw Error('QA token missing from cleanup inventory')
        if (row && !row.revokedAt) {
          await api(tokenList + '/' + row.id, 'DELETE')
          if (!(await find())?.revokedAt) throw Error('QA CLI revocation could not be verified')
        }
        if (row) report({ phase: 'token-revoked', method: 'GET', route: tokenList, status: 200 })
      } catch (error) {
        report({ phase: 'token-revocation-unverified' })
        throw error
      }
    }
  }
}

function safeNextStaticPath(path) {
  try {
    // Decode each segment once for validation. Forward the original URL to Next.
    return path.split('/').every(segment => {
      const decoded = decodeURIComponent(segment)
      return decoded !== '.' && decoded !== '..' && !/[/%\\\u0000-\u001f\u007f-\u009f]/u.test(decoded)
    })
  } catch {
    return false
  }
}

const runtimeNetCodes = new Set([
  'ABORTED', 'ACCESS_DENIED', 'ADDRESS_UNREACHABLE', 'BLOCKED_BY_CLIENT',
  'BLOCKED_BY_ORB', 'BLOCKED_BY_RESPONSE', 'CERT_AUTHORITY_INVALID',
  'CONNECTION_ABORTED', 'CONNECTION_CLOSED', 'CONNECTION_REFUSED', 'CONNECTION_RESET',
  'CONTENT_DECODING_FAILED', 'DISALLOWED_URL_SCHEME', 'EMPTY_RESPONSE', 'FAILED',
  'FILE_NOT_FOUND', 'HTTP2_PROTOCOL_ERROR', 'INTERNET_DISCONNECTED', 'INVALID_HTTP_RESPONSE',
  'INVALID_RESPONSE', 'NAME_NOT_RESOLVED', 'NETWORK_CHANGED', 'SSL_PROTOCOL_ERROR',
  'TIMED_OUT', 'TOO_MANY_REDIRECTS', 'UNKNOWN_URL_SCHEME', 'UNSAFE_PORT', 'WS_PROTOCOL_ERROR',
])
const runtimeGameRoutes = new Set(['/api/game/playtest-entry', '/api/game/playtest-content', '/api/game/new'])

function runtimeNetCode(message) {
  const code = /\bnet::ERR_([A-Z0-9_]+)\b/.exec(message)?.[1]
  return runtimeNetCodes.has(code) ? 'net::ERR_' + code : undefined
}

export function sandboxRuntimeEvidence(page, frontendOrigin, getPlayUrl) {
  const rows = []
  const limit = 200
  let dropped = 0
  let previewNavigation = 0
  const record = (event, fields) => {
    if (rows.length === limit) {
      dropped++
      return
    }
    rows.push({ event, previewNavigation, ...fields })
  }

  const source = (value, socket = false) => {
    if (!value) return { origin: 'unknown' }
    let url
    try { url = new URL(value) } catch { return { origin: 'unknown' } }
    const playUrl = getPlayUrl()
    const preview = playUrl && new URL(playUrl)
    const httpOrigin = socket
      ? url.origin.replace(/^ws(s?):/, 'http$1:')
      : url.origin
    if (url.username || url.password || !(socket ? /^wss?:$/ : /^https?:$/).test(url.protocol)) {
      return { origin: 'unscoped' }
    }
    const origin = httpOrigin === frontendOrigin ? 'frontend' : httpOrigin === preview?.origin ? 'preview' : 'unscoped'
    if (origin === 'unscoped') return { origin }
    const path = url.pathname
    if (path === '/_next/webpack-hmr') return { origin, category: 'next-hmr', path }
    if (/^\/favicon\.(?:ico|svg|png)$/.test(path)) return { origin, category: 'favicon', path }
    if (path.length <= 350 && /^\/_next\/static\/[\w./%()[\]@-]+\.(?:js|css|woff2?|ttf|otf|ico|png|svg|webp)$/.test(path)
        && safeNextStaticPath(path) && path.split('/').every(segment =>
          /^[\p{L}\p{N}_. ()[\]-]*$|^@[\w-]+$/u.test(decodeURIComponent(segment)))) {
      return { origin, category: 'next-static', path }
    }
    if (!socket && runtimeGameRoutes.has(path)) {
      const pack = url.searchParams.getAll('packId')
      const sandbox = !pack.length ? 'absent' : pack.length === 1 && preview?.pathname === '/scripts/' + pack[0]
        ? 'current' : 'other'
      return { origin, category: 'game-api', path, sandbox }
    }
    if (!socket && origin === 'preview' && path === preview.pathname) {
      return { origin, category: 'preview-document', path: '/scripts/:sandbox' }
    }
    return { origin }
  }

  page.on('request', request => {
    if (!request.isNavigationRequest()) return
    // A pending or detached frame can have no accessible frame object.
    try { if (request.frame() !== page.mainFrame()) return } catch { return }
    const location = source(request.url())
    if (location.category !== 'preview-document') return
    previewNavigation++
    record('navigation', location)
  })
  page.on('response', response => {
    const location = source(response.url())
    const status = response.status()
    if (status >= 400 || location.path === '/api/game/playtest-entry' ||
        location.path === '/api/game/new' || location.category === 'preview-document') {
      record('response', { ...location, status })
    }
  })
  page.on('requestfailed', request => {
    const code = runtimeNetCode(request.failure()?.errorText)
    record('requestfailed', { ...source(request.url()), ...(code && { code }) })
  })
  page.on('pageerror', () => record('pageerror', { category: 'uncaught-exception' }))
  page.on('console', message => {
    if (message.type() !== 'error') return
    const location = message.location()
    const from = source(location.url)
    const body = message.text()
    const code = runtimeNetCode(body)
    const resourceError = /^Failed to load resource\b/.test(body)
    const socketUrl = /^WebSocket connection to ['"](wss?:\/\/[^'"\s]+)['"] failed\b/.exec(body)?.[1]
    const resourceUrl = resourceError && /\bhttps?:\/\/[^'"\s<>]+/.exec(body)?.[0]
    const resource = socketUrl ? source(socketUrl, true) : source(resourceUrl)
    const line = location.lineNumber
    record('console', {
      category: socketUrl ? 'websocket' : resourceError ? 'resource-loading' : 'console-error',
      location: { ...from, ...(Number.isSafeInteger(line) && line >= 0 && { line }) },
      ...(resource.path && ['next-hmr', 'next-static', 'favicon'].includes(resource.category) && { resource }),
      ...(code && { code }),
    })
  })
  page.on('websocket', socket => {
    socket.on('socketerror', message => {
      const code = runtimeNetCode(message)
      record('websocket-error', { ...source(socket.url(), true), ...(code && { code }) })
    })
  })

  return () => ({ events: rows.map(row => structuredClone(row)), dropped })
}

// Separate the CLI's internal API calls from requests forwarded by its player proxy.
function sandboxTransportFailure(error) {
  const known = /\b(?:ECONNREFUSED|ECONNRESET|ETIMEDOUT|EPIPE|UND_ERR_SOCKET|UND_ERR_CONNECT_TIMEOUT)\b/
  const code = [error?.cause?.code, error?.code, error?.message]
    .map(value => typeof value === 'string' ? known.exec(value)?.[0] : undefined)
    .find(Boolean) ?? (['TimeoutError', 'AbortError'].includes(error?.name) ? error.name : 'UNKNOWN')
  const reason = code === 'ECONNREFUSED' ? 'connection-refused'
    : ['TimeoutError', 'ETIMEDOUT', 'UND_ERR_CONNECT_TIMEOUT'].includes(code) ? 'timeout'
    : code === 'AbortError' ? 'aborted' : 'transport-failed'
  return { reason, code }
}

export function sandboxReloadFetch({ origin, token, transport, report, live, closing = () => false }) {
  if (!isLoopbackHttp(origin) || new URL(origin).origin !== origin || !new URL(origin).port) {
    throw Error('Managed loopback origin required')
  }
  let id
  let attempted = false
  return async (input, options = {}) => {
    if (!live() || (closing() && (options.signal || options.method !== 'DELETE'))) {
      throw Error('QA sandbox reload is closed')
    }
    const url = new URL(input)
    const method = options.method ?? 'GET'
    const path = url.pathname
    const headers = new Headers(options.headers)
    const rawPath = String(input).split(/[?#]/, 1)[0]
    const nextStatic = options.signal && ['GET', 'HEAD'].includes(method) &&
      path.startsWith('/_next/static/') && safeNextStaticPath(path)
    if (url.origin !== origin || url.username || url.password || url.hash ||
        /[\\\u0000-\u0020\u007f-\u009f]|\/(?:\.|%2e){1,2}(?:\/|$)/i.test(rawPath) || (path.includes('%') && !nextStatic)) {
      throw Error('Outside QA sandbox reload origin')
    }
    headers.delete('authorization')
    headers.delete('cookie')
    let write = false
    if (options.signal) {
      // The CLI proxy always supplies its own upstream abort signal.
      if (!['GET', 'HEAD'].includes(method) ||
          /^\/api\/(?:auth|authoring|billing|payments?|checkout|entitlements|ops|creator|studio|director)(?:\/|$)/i.test(path)) {
        throw Error('Outside QA preview read scope')
      }
      if (id && path.startsWith('/api/game/') && url.searchParams.getAll('packId').length === 1 &&
          url.searchParams.get('packId') === 'playtest_' + id) {
        headers.set('Authorization', 'Bearer ' + token)
      }
    } else {
      const create = method === 'POST' && path === sandboxPath && !attempted
      const existing = id && path === sandboxPath + '/' + id && ['PUT', 'DELETE'].includes(method)
      if (url.search || (!create && !existing) || (method !== 'DELETE' &&
          (!(options.body instanceof FormData) || options.body.getAll('mode').length !== 1 ||
           options.body.get('mode') !== 'rules' || options.body.has('pack_id')))) {
        throw Error('Outside QA sandbox write scope')
      }
      if (create) attempted = true
      write = true
      headers.set('Authorization', 'Bearer ' + token)
      headers.set('Origin', origin)
    }
    const response = await Promise.resolve().then(() => transport(url, {
      ...options, headers, redirect: 'manual', signal: options.signal ?? AbortSignal.timeout(30000),
    })).catch(error => {
      if (write) report({ phase: 'sandbox-write-transport', method, ...sandboxTransportFailure(error) })
      throw Error('QA sandbox upstream transport failed')
    })
    if (response.status >= 300 && response.status < 400 && response.status !== 304) {
      await response.body?.cancel()
      throw Error('QA sandbox redirect refused')
    }
    if (write) {
      const expected = { POST: 201, PUT: 200, DELETE: 204 }[method]
      if (response.status !== expected) {
        await response.body?.cancel()
        report({ method, status: response.status })
        throw Error('QA sandbox HTTP ' + response.status)
      }
      if (method === 'DELETE') {
        id = undefined
        report({ method, status: expected })
      } else {
        const row = await response.clone().json()
        if (method === 'POST' && sandboxIdPattern.test(row?.sandboxId)) {
          id = row.sandboxId
          report({ method, status: expected, sandboxId: id })
        }
        if (!id || row?.sandboxId !== id || row.playtestPackId !== 'playtest_' + id || row.mode !== 'rules') {
          throw Error('Invalid QA sandbox response')
        }
        if (method === 'PUT') report({ method, status: expected, sandboxId: id })
      }
    }
    return response
  }
}

const sandboxCliSha = /^[0-9a-f]{40}$/

export function stageSandboxReloadCli(repo, sha, tempRoot = tmpdir()) {
  if (typeof sha !== 'string' || !sandboxCliSha.test(sha)) throw Error('Invalid QA CLI deployment SHA')
  // Read immutable local objects without checkout, filters, replacement refs or lazy fetch.
  const git = (...args) => execFileSync('git', ['--no-replace-objects', '--no-lazy-fetch', ...args], {
    cwd: resolve(repo), stdio: ['ignore', 'pipe', 'pipe'], timeout: 5000, windowsHide: true,
  })
  let listing
  let cliRoot
  try {
    if (git('cat-file', '-t', sha).toString().trim() !== 'commit') throw Error()
    const layoutEntry = git('ls-tree', '-l', sha, '--', '.mtw/qa/layout.json').toString().trim()
    cliRoot = 'packages/doki-cli'
    if (layoutEntry) {
      const parts = layoutEntry.split(/\s+/)
      if (parts[0] !== '100644' || parts[1] !== 'blob' || Number(parts[3]) > 16384) throw Error()
      const doc = JSON.parse(git('cat-file', 'blob', parts[2]).toString())
      const safe = v => typeof v === 'string' && /^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}$/.test(v) && !v.endsWith('.')
      if (doc.format !== 'mtw-qa-layout-v1' || !safe(doc.packages) || !safe(doc.legacy_cli)) throw Error()
      cliRoot = doc.packages + '/' + doc.legacy_cli
    }
    listing = git('ls-tree', '-r', '-z', sha, '--', cliRoot + '/src', cliRoot + '/package.json')
  } catch {
    throw Error('QA CLI deployment commit is unavailable')
  }
  const files = new Map()
  for (const entry of listing.toString().split('\0').slice(0, -1)) {
    const [header, path] = entry.split('\t')
    if (!path?.startsWith(cliRoot + '/') || entry.split('\t').length !== 2) throw Error('Unexpected QA CLI source path')
    const match = /^100(?:644|755) blob ([a-f0-9]{40})\t(package\.json|src\/[a-z0-9][a-z0-9-]*\.mjs)$/.exec(
      header + '\t' + path.slice(cliRoot.length + 1))
    if (!match || files.has(match[2]) || /^src\/(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\./.test(match[2])) {
      throw Error('Unexpected file in QA CLI source tree')
    }
    files.set(match[2], match[1])
  }
  if (!files.has('src/commands.mjs') || !files.has('package.json')) throw Error('QA CLI source tree is incomplete')

  const root = mkdtempSync(join(tempRoot, 'mtw-qa-cli-'))
  const close = () => rmSync(root, { recursive: true, force: true })
  try {
    chmodSync(root, 0o700)
    mkdirSync(join(root, 'src'))
    for (const [file, oid] of files) {
      writeFileSync(join(root, file), git('cat-file', 'blob', oid), { flag: 'wx', mode: 0o600 })
    }
    return { entry: join(root, 'src', 'commands.mjs'), close }
  } catch {
    close()
    throw Error('Could not stage QA CLI source')
  }
}

async function sandboxReloadWorker({ origin, token, entry, dir }) {
  let live = true
  let closing = false
  const writes = new Set()
  let sandboxId
  let createAttempted = false
  let deleted = false
  const upstreamFetch = globalThis.fetch
  const transport = (url, options) => {
    if (options.method === 'POST') {
      createAttempted = true
      parentPort.postMessage({ createAttempted: true })
    }
    return upstreamFetch(url, options)
  }
  const scopedFetch = sandboxReloadFetch({
    origin, token, transport, live: () => live, closing: () => closing,
    report: event => {
      if (event.method === 'POST' && event.status === 201) sandboxId = event.sandboxId
      if (event.method === 'DELETE' && event.status === 204) {
        sandboxId = undefined
        deleted = true
      }
      parentPort.postMessage({ event })
    },
  })
  globalThis.fetch = async (input, options) => {
    const pending = scopedFetch(input, options)
    const write = !options?.signal && ['POST', 'PUT'].includes(options?.method)
    if (write) writes.add(pending)
    try { return await pending } finally { writes.delete(pending) }
  }
  const removeSandbox = async () => {
    if (sandboxId) await scopedFetch(origin + sandboxPath + '/' + sandboxId, { method: 'DELETE' })
    if (createAttempted && !deleted) throw Error('QA sandbox creation unconfirmed; server TTL applies')
  }
  const acknowledge = ok => {
    live = false
    parentPort.postMessage({ cleanup: ok ? 'complete' : 'failed' })
    parentPort.close()
  }
  let play
  try {
    const { cmdPlay } = await import(pathToFileURL(entry))
    play = await cmdPlay({
      dir, mode: 'rules', token: 'mtw-private-context', 'api-url': origin, 'no-open': true, json: true,
    }, { returnController: true })
  } catch {
    closing = true
    parentPort.postMessage({ failed: true })
    try {
      await Promise.allSettled(writes)
      await removeSandbox()
      acknowledge(true)
    } catch {
      acknowledge(false)
    }
    return
  }
  parentPort.once('message', async () => {
    closing = true
    try {
      await Promise.allSettled(writes)
      try {
        await play.cleanup()
        parentPort.postMessage({ proxyClosed: true })
      } finally {
        await removeSandbox()
      }
      acknowledge(true)
    } catch {
      acknowledge(false)
    }
  })
  parentPort.postMessage({ playUrl: play.playUrl })
}

if (parentPort && workerData?.mtwSandboxReload === true) {
  sandboxReloadWorker(workerData).catch(() => {
    parentPort.postMessage({ failed: true })
    parentPort.close()
  })
}

function startSandboxReloadWorker(origin, token, entry, dir, report) {
  const worker = new Worker(new URL(import.meta.url), {
    workerData: { mtwSandboxReload: true, origin, token, entry, dir },
    // The CLI config reader sees only a fresh, unused directory and a placeholder token.
    env: { XDG_CONFIG_HOME: join(tmpdir(), 'mtw-cli-' + randomBytes(16).toString('hex')) },
    stdout: true,
    stderr: true,
    execArgv: [],
  })
  worker.stdout.resume()
  worker.stderr.resume()
  const exited = new Promise(resolve => worker.once('exit', resolve))
  let cleanupVerified = false
  let cleanupTimedOut = false
  let createAttempted = false
  let created = false
  let deleted = false
  let proxyStarted = false
  let proxyClosed = false
  const ready = new Promise((resolve, reject) => {
    worker.on('message', message => {
      if (message.event) {
        const { method, status } = message.event
        if (method === 'POST' && status === 201) created = true
        if (method === 'DELETE' && status === 204) deleted = true
        report(message.event)
      }
      if (message.createAttempted) createAttempted = true
      if (message.playUrl) {
        proxyStarted = true
        resolve(message.playUrl)
      }
      if (message.proxyClosed) {
        proxyClosed = true
        report({ phase: 'proxy-closed' })
      }
      if (message.cleanup) {
        cleanupVerified = message.cleanup === 'complete' &&
          (!proxyStarted || (proxyClosed && created && deleted)) && (!createAttempted || deleted)
        if (cleanupVerified) void worker.terminate()
        else report({
          phase: createAttempted && !created ? 'sandbox-create-unconfirmed-ttl' : 'cleanup-unverified',
          reason: !created ? 'creation-unconfirmed' : !deleted ? 'delete-unconfirmed' : 'proxy-close-unconfirmed',
          code: !created ? 'CREATE_UNCONFIRMED' : !deleted ? 'DELETE_UNCONFIRMED' : 'PROXY_CLOSE_UNCONFIRMED',
        })
      }
      if (message.failed) reject(Error('QA CLI play failed'))
    })
    worker.once('error', () => reject(Error('QA CLI worker failed')))
    worker.once('exit', () => reject(Error('QA CLI exited during startup')))
  })
  return {
    ready,
    async close() {
      worker.postMessage('close')
      let timer
      const timeout = new Promise(resolve => {
        timer = setTimeout(() => {
          cleanupTimedOut = true
          report({ phase: 'worker-cleanup-timeout' })
          worker.unref()
          resolve()
        }, 65000)
      })
      try { await Promise.race([exited, timeout]) } finally { clearTimeout(timer) }
      if (cleanupTimedOut || !cleanupVerified) throw Error('QA sandbox cleanup could not be verified')
      report({ phase: 'worker-stopped' })
    },
  }
}

function localSandboxAccountApi(origin, client, owned, sessionSelector, report) {
  if (!isLoopbackHttp(origin) || new URL(origin).origin !== origin || !new URL(origin).port) {
    throw Error('Managed loopback origin required')
  }
  return async (path, method, data) => {
    let response
    const route = path.startsWith(tokenList + '/') ? tokenList + '/:id' : path.split('?', 1)[0]
    const requireOwnership = () => {
      if (owned()) return
      report({ phase: 'account-ownership-lost', method, route, reason: 'ownership', code: 'OWNERSHIP_LOST' })
      throw Error('Managed QA sandbox ownership lost')
    }
    requireOwnership()
    const headers = { Origin: origin, 'Sec-Fetch-Site': 'same-origin' }
    if (sessionSelector) headers.Authorization = 'DokiSession ' + sessionSelector
    try {
      const cookie = await loopbackCookieHeader(client, origin, path)
      if (cookie) headers.Cookie = cookie
    } catch {
      report({ phase: 'account-cookie-unavailable', method, route, reason: 'cookie-context', code: 'COOKIE_CONTEXT_FAILED' })
      throw Error('Local QA sandbox API unavailable')
    }
    requireOwnership()
    try {
      response = await client.fetch(origin + path, { method, data, headers, maxRedirects: 0, timeout: 30000 })
    } catch (error) {
      report({ phase: 'account-http-unavailable', method, route, ...sandboxTransportFailure(error) })
      throw Error('Local QA sandbox API unavailable')
    }
    report({ phase: 'account-http', method, route, status: response.status() })
    const expected = method === 'DELETE' ? 204 : 200
    if (response.status() !== expected) throw Error('Local QA sandbox API HTTP ' + response.status())
    if (method !== 'DELETE') return response.json().catch(() => { throw Error('Invalid local QA sandbox response') })
  }
}

export function sandboxReloadInitializer({ origin, playUrl, sandboxId, token, live, report, transport = fetch }) {
  const preview = new URL(playUrl)
  const packId = 'playtest_' + sandboxId
  if (!isLoopbackHttp(origin) || new URL(origin).origin !== origin || !new URL(origin).port ||
      !sandboxIdPattern.test(sandboxId) ||
      preview.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(preview.hostname) ||
      !preview.port || preview.origin === origin || playUrl !== preview.origin + '/scripts/' + packId) {
    throw Error('Invalid managed QA preview binding')
  }
  const path = '/api/game/new'
  const query = '?packId=' + packId
  return async req => {
    let frameUrl
    try {
      const frame = req.frame()
      if (!frame.parentFrame()) frameUrl = frame.url()
    } catch { /* Service and detached frames have no preview grant. */ }
    const fail = (phase, reason, code, message) => {
      report({ phase, method: 'POST', route: path, reason, code })
      throw Error(message)
    }
    if (frameUrl !== playUrl) {
      if (req.url().split('?', 1)[0] === preview.origin + path) {
        report({ phase: 'preview-binding-rejected', method: 'POST', route: path, reason: 'top-frame', code: 'FRAME_MISMATCH' })
      }
      return
    }
    const headers = req.headers()
    const contentType = headers['content-type'] ?? ''
    if (!live() || req.method() !== 'POST' ||
        ![preview.origin + path + query, preview.origin + path + query + '&saveSlot=1'].includes(req.url()) ||
        (headers.origin && headers.origin !== preview.origin) ||
        !/^application\/json(?:;\s*charset=utf-8)?$/i.test(contentType)) {
      fail('preview-binding-rejected', 'request-scope', 'REQUEST_SCOPE', 'Outside managed QA preview initialization scope')
    }
    const invalidBody = () => fail('preview-body-rejected', 'body-protocol', 'INVALID_BODY', 'Invalid QA preview initialization body')
    const raw = req.postData()
    if (typeof raw !== 'string' || raw.length > 1024) invalidBody()
    let data
    try { data = JSON.parse(raw) } catch { invalidBody() }
    const booleans = ['confirm', 'emptyOnly', 'includeBootstrap']
    const selections = ['name', 'professionId', 'talentId']
    if (!data || typeof data !== 'object' || Array.isArray(data) ||
        !Object.entries(data).every(([key, value]) =>
          (booleans.includes(key) && typeof value === 'boolean') ||
          (selections.includes(key) && typeof value === 'string' && value.length <= 100) ||
          (key === 'levelMode' && value === 'scenario') ||
          (key === 'avatarId' && typeof value === 'string' && value.length > 0 && value.length <= 40))) {
      invalidBody()
    }
    const upstreamHeaders = {
      Authorization: 'Bearer ' + token, Origin: origin, 'Content-Type': 'application/json',
      'Sec-Fetch-Site': 'same-origin',
    }
    const language = headers['x-doki-content-language']
    if (language === 'en' || language === 'zh-TW') upstreamHeaders['X-Doki-Content-Language'] = language
    if (Object.hasOwn(data, 'avatarId')) {
      // The real player echoes the Avatar returned by this sandbox's bootstrap.
      // Resolve that binding with the sandbox PAT, never with browser headers.
      const bootstrap = await transport(origin + '/api/game/bootstrap' + query, {
        method: 'GET', headers: upstreamHeaders, redirect: 'manual', signal: AbortSignal.timeout(30000),
      }).catch(error => {
        report({ phase: 'preview-upstream-transport', method: 'GET', route: '/api/game/bootstrap', ...sandboxTransportFailure(error) })
        throw Error('QA preview bootstrap unavailable')
      })
      if (bootstrap.status !== 200 || !/^application\/json\b/i.test(bootstrap.headers.get('content-type') ?? '')) {
        await bootstrap.body?.cancel()
        invalidBody()
      }
      const binding = await bootstrap.json().catch(() => invalidBody())
      if (binding?.avatarId !== data.avatarId) invalidBody()
      if (!live()) {
        fail('preview-binding-rejected', 'request-scope', 'REQUEST_SCOPE', 'Outside managed QA preview initialization scope')
      }
    }
    const response = await transport(origin + path + query, {
      method: 'POST', headers: upstreamHeaders, body: JSON.stringify(data),
      redirect: 'manual', signal: AbortSignal.timeout(30000),
    }).catch(error => {
      report({ phase: 'preview-upstream-transport', method: 'POST', route: path, ...sandboxTransportFailure(error) })
      throw Error('QA preview initialization unavailable')
    })
    report({ phase: 'preview-initialize', method: 'POST', route: path, status: response.status })
    if (response.status !== 200 || !/^application\/json\b/i.test(response.headers.get('content-type') ?? '')) {
      await response.body?.cancel()
      fail('preview-upstream-rejected', response.status !== 200 ? 'http-status' : 'content-type',
        response.status !== 200 ? 'UNEXPECTED_STATUS' : 'UNEXPECTED_CONTENT_TYPE', 'QA preview initialization response refused')
    }
    let body
    try {
      body = Buffer.from(await response.arrayBuffer())
    } catch (error) {
      report({ phase: 'preview-upstream-body', method: 'POST', route: path, ...sandboxTransportFailure(error) })
      throw Error('QA preview initialization response unavailable')
    }
    return { status: response.status, contentType: 'application/json', body }
  }
}

export function sandboxReloadSession({
  origin, client, owner, repo, sha, verify, live, owned, sessionSelector,
  stageCli = stageSandboxReloadCli, startWorker = startSandboxReloadWorker,
}) {
  const evidence = []
  const record = event => evidence.push(event)
  const api = localSandboxAccountApi(origin, client, owned, sessionSelector, record)
  let used = false
  let initializePreview
  let boundPlayUrl
  const previewRequests = new Set()
  let active
  let stop
  let closed
  return {
    evidence: () => evidence.map(row => ({ ...row })),
    boundPlayUrl: () => boundPlayUrl,
    async initialize(req) {
      if (!initializePreview) return
      const request = initializePreview(req)
      previewRequests.add(request)
      try { return await request } finally { previewRequests.delete(request) }
    },
    async run(dir, exercise) {
      if (used || closed || !live() || typeof dir !== 'string' || !dir || typeof exercise !== 'function') {
        throw Error('Managed QA sandbox reload unavailable')
      }
      used = true
      const stopped = new Promise(resolve => { stop = resolve })
      const check = async () => {
        if (!live() || !stop) throw Error('QA sandbox reload is closed')
        await verify()
        if (!live() || !stop) throw Error('QA sandbox reload is closed')
      }
      const cli = stageCli(repo, sha)
      active = issueSandboxAccess(api, check, owner, async token => {
        await check()
        const history = []
        const worker = startWorker(origin, token, cli.entry, resolve(dir), event => {
          if (event.phase) {
            const { phase, method, reason, code } = event
            record({ phase, ...(method && { method }), ...(reason && { reason }), ...(code && { code }) })
          } else {
            const { method, status } = event
            record({ phase: 'sandbox-http', method, status, route: method === 'POST' ? sandboxPath : sandboxPath + '/:id' })
            history.push({ ...event, at: Date.now() })
          }
        })
        let exerciseFailed = false
        let exerciseError
        try {
          const playUrl = await Promise.race([worker.ready, stopped])
          if (!playUrl || !live() || !stop) throw Error('QA sandbox reload closed during startup')
          const created = history.find(row => row.method === 'POST' && row.status === 201)
          if (created && new URL(playUrl).pathname === '/scripts/playtest_' + created.sandboxId) {
            initializePreview = sandboxReloadInitializer({
              origin, playUrl, sandboxId: created.sandboxId, token, report: record,
              live: () => Boolean(stop) && !closed && live() && owned(),
            })
            boundPlayUrl = playUrl
          } else if (created) {
            record({ phase: 'preview-binding-rejected', reason: 'play-url', code: 'PLAY_URL_MISMATCH' })
          }
          await Promise.race([
            Promise.resolve().then(() => exercise({ playUrl, observations: () => history.map(row => ({ ...row })) })),
            stopped,
          ])
          if (!stop) throw Error('QA sandbox reload closed before exercise completed')
        } catch (error) {
          exerciseFailed = true
          exerciseError = error
          throw error
        } finally {
          initializePreview = undefined
          await Promise.allSettled(previewRequests)
          try {
            await worker.close()
          } catch (error) {
            if (exerciseFailed) throw new AggregateError([exerciseError, error], error.message)
            throw error
          }
        }
        return history
      }, record).finally(cli.close)
      return active
    },
    close() {
      stop?.()
      stop = undefined
      closed ??= Promise.resolve(active).catch(() => {}).then(async () => {
        try {
          await client.dispose()
          record({ phase: 'context-disposed' })
        } catch {
          record({ phase: 'context-disposal-failed' })
          throw Error('QA sandbox API context disposal failed')
        }
      })
      return closed
    },
  }
}

function storyRecheck(issue) {
  if (!issue) return undefined
  const release = dirname(dirname(STORY_SCRIPT))
  const releases = dirname(release)
  if (!existsSync(join(release, '.mtw-release'))) return undefined
  const path = join(dirname(releases), 'project-rsi-history.json')
  if (!existsSync(path)) return undefined
  const entry = JSON.parse(readFileSync(path, 'utf8')).fixed_qa?.[issue]
  if (entry?.case !== 'story-reconcile') return undefined
  if (entry.status !== 'requeued') throw Error('Story recovery still pending')
  return requireSlot(entry.slot)
}

// Only aggregate known reads. Unknown local mutations veto an independent restart.
export function qaReadCounters(origin) {
  const counts = { slots_failed: 0, slots_ok: 0, pack_failed: 0, pack_ok: 0, summary_failed: 0, summary_ok: 0, writes: 0,
    filtered_slots_failed: 0, filtered_slots_ok: 0, playtest_failed: 0, playtest_ok: 0, denied: 0 }
  const routes = new Map([['/api/game/slots', 'slots'], ['/api/game/pack', 'pack'],
    ['/api/creator/packs/summary', 'summary'], ['/api/game/playtest-content', 'playtest']])
  function record(raw, method, result) {
    let url
    try { url = new URL(raw, origin) } catch { counts.writes++; return }
    if (url.origin !== origin) return
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
      if (result === 'start') counts.writes++
      return
    }
    const route = routes.get(url.pathname)
    if (result === 'denied') counts.denied++
    if (route && method === 'GET' && ['failed', 'ok'].includes(result)) {
      counts[route + '_' + result]++
      if (route === 'slots' && url.searchParams.get('packId')) counts['filtered_slots_' + result]++
    }
  }
  return { counts, record }
}

// A local capacity check cannot create a fork, load a prior player's save or
// issue gameplay writes. Only a boolean crosses the managed session boundary.
export async function testReadService(kind, owner, api, catalog) {
  if (!owner) throw Error('Missing QA identity')
  if (kind === 'home_discovery') {
    // A dedicated health observation only. It grants no continuation or account migration.
    const dice = await api('/api/world/public-dice')
    const feed = await api('/api/home/recommendations?version=v3&limit=6')
    const starters = await api('/api/home/recommendations?version=v3&surface=starter')
    return [dice, feed, starters].every(data => Array.isArray(data?.items) && data.items.length > 0) &&
      feed.items.length <= 6 && starters.surface === 'starter'
  }
  if (kind === 'save_read') {
    const [pack] = storySource(catalog, 'review', 'en')
    const all = await api('/api/game/slots?allWorlds=true&includeOtherLanguageSaves=true')
    if (!Array.isArray(all?.slots) || !Array.isArray(all.otherLanguageSaves) ||
        !Number.isInteger(all.quota?.limit) || !Number.isInteger(all.quota?.used)) return false
    const listing = await api('/api/game/slots?allWorlds=false&packId=' + pack)
    return Array.isArray(listing?.slots) && listing.slots.some(row => row?.packId === pack)
  }
  if (kind !== 'story_load') throw Error('Unknown QA read service')
  const draft = await ensureStory('zh', owner, api, { existingOnly: true, catalog }).catch(() => null)
  if (!draft || !/^proj_[a-f0-9]{16}$/.test(draft.packId)) return false
  const { versionId, published } = await api('/api/game/owner-playtest?packId=' + draft.packId)
  if (published !== false || !/^(?:pv_)?[a-f0-9]{32}$/.test(versionId)) return false
  const id = 'playtest_' + versionId
  const { pack, entry } = await api('/api/game/playtest-content?packId=' + id)
  const listing = await api('/api/game/playtest-entry?packId=' + id)
  return pack?.packId === draft.packId && Array.isArray(listing?.listing?.slots) &&
    [entry, listing].every(v => v?.packId === id && v.sourcePackId === draft.packId && v.versionId === versionId)
}

export function qaBrowserContextOptions(storageState, targetOrigin, locale, readProbe) {
  if (readProbe !== 'home_discovery') return { storageState, locale, serviceWorkers: 'block' }
  if (!isLoopbackHttp(targetOrigin)) throw Error('Home discovery requires a local QA origin')

  // The backend gives NEXT_LOCALE precedence over request language headers.
  const cookies = storageState.cookies.filter(cookie => cookie.name !== 'NEXT_LOCALE')
  cookies.push({
    name: 'NEXT_LOCALE', value: 'zh-TW', domain: new URL(targetOrigin).hostname, path: '/',
    secure: false, httpOnly: false, sameSite: 'Lax', expires: -1,
  })
  return {
    storageState: { ...storageState, cookies },
    locale: 'zh-TW',
    extraHTTPHeaders: { 'Accept-Language': 'zh-TW', 'X-Doki-Content-Language': 'zh-TW' },
    serviceWorkers: 'block',
  }
}

export async function openQA(repo, runId, sha, { creator = false, locale, entryPath = '/', resumeSlot, reconnect, publishedStory, freeStoryIssue, sandboxReload, fixture, candidate, originalSaveIssue, readProbe } = {}) {
  requireRun(runId)
  if (!['/', '/create/h5'].includes(entryPath) || (entryPath !== '/' && (creator ||
      [reconnect, publishedStory, freeStoryIssue, sandboxReload, fixture, candidate, originalSaveIssue, readProbe]
        .some(value => value !== undefined)))) throw Error('Unsupported QA entry path')
  if (readProbe !== undefined && (!['save_read', 'story_load', 'home_discovery'].includes(readProbe) || creator !== false ||
      process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR ||
      [resumeSlot, reconnect, publishedStory, freeStoryIssue, sandboxReload, fixture, candidate, originalSaveIssue]
        .some(v => v !== undefined))) throw Error('Invalid read probe options')
  if (resumeSlot !== undefined) {
    requireSlot(resumeSlot)
    if (creator !== false || [reconnect, publishedStory, freeStoryIssue, sandboxReload, fixture, candidate, originalSaveIssue]
      .some(value => value !== undefined)) throw Error('Cannot mix ordinary QA continuation with special sessions')
  }
  let checkOriginalSave
  if (originalSaveIssue !== undefined) {
    if (originalSaveIssue !== '01a2bbdd-69fb-7701-a431-fc5adbc60525' || creator || reconnect ||
        publishedStory || freeStoryIssue || sandboxReload || fixture || candidate ||
        process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR) {
      throw Error('Original save inspection cannot mix privileges')
    }
    checkOriginalSave = () => JSON.parse(runLocalServerCli(
      [originalSaveIssue, runId, resolve(repo), sha], 60000,
      join(dirname(LOCAL_SERVER_SCRIPT), 'doki_original_save.py')))
    checkOriginalSave()
  }
  let reviewed, verifyTree
  if (candidate) {
    if (repo || sha || reconnect || publishedStory || freeStoryIssue || sandboxReload || fixture || creator) {
      throw Error('Candidate session cannot mix QA privileges')
    }
    requireRun(candidate.issue)
    const args = [candidate.issue, runId, resolve(candidate.stateDir)]
    verifyTree = () => JSON.parse(runLocalServerCli(args, 90000, join(dirname(LOCAL_SERVER_SCRIPT), 'doki_candidate.py')))
    reviewed = verifyTree()
    repo = reviewed.repo
    sha = reviewed.sha
  }
  if (fixture !== undefined) {
    if (reconnect || publishedStory || freeStoryIssue || sandboxReload || process.env.MTW_DOKI_QA_ORIGIN) {
      throw Error('Prepared fixtures require their own isolated environment')
    }
    const { openFixtureQA } = await import('./doki_fixture_qa.mjs')
    return openFixtureQA(repo, runId, sha, fixture)
  }
  // Snapshot both identifiers before the first await. Never fall back to a fresh account.
  const packId = reconnect?.packId
  const priorSlot = storyRecheck(freeStoryIssue)
  const requestedSlot = originalSaveIssue ? 2 : reviewed?.slot ?? publishedStory?.slot ?? reconnect?.slot ?? priorSlot ?? resumeSlot
  const packHash = publishedStory?.packHash
  if (publishedStory !== undefined) {
    if (creator !== false || reconnect !== undefined || freeStoryIssue !== undefined ||
        typeof packHash !== 'string' || !/^[a-f0-9]{10}$/.test(packHash)) throw Error('Invalid published story lookup')
    requireSlot(requestedSlot)
  }
  if (reconnect !== undefined) {
    if (creator !== false || typeof packId !== 'string' || !ephemeralPackPattern.test(packId)) {
      throw Error('Invalid QA reconnect')
    }
    requireSlot(requestedSlot)
  }
  if (freeStoryIssue !== undefined) {
    requireRun(freeStoryIssue)
    if (creator !== true || process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR) {
      throw Error('First story preparation requires managed local creator QA')
    }
  }
  if (sandboxReload !== undefined && (sandboxReload !== 'DOKI-207' || creator !== true ||
      reconnect !== undefined || publishedStory !== undefined || freeStoryIssue !== undefined ||
      process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR)) {
    throw Error('Sandbox reload requires the DOKI-207 managed local creator session')
  }
  if (sandboxReload && (typeof sha !== 'string' || !sandboxCliSha.test(sha))) {
    throw Error('Invalid QA CLI deployment SHA')
  }
  const verifyReloadClaim = () => {
    try {
      if (runLocalServerCli(['--sandbox-reload', resolve(repo), runId], 60000, STORY_SCRIPT) === 'ok') return
    } catch { /* Keep raw task and CLI errors private. */ }
    throw Error('DOKI-207 active QA claim could not be confirmed')
  }
  if (sandboxReload) verifyReloadClaim()
  const server = ensureLocalServer(repo, sha, { sandboxReload: sandboxReload === 'DOKI-207' })
  const catalog = server.settings?.stories
  const targetOrigin = server.origin
  const profile = server.settings?.accounts
  const reads = !readProbe && !creator && !reviewed && !publishedStory && !reconnect && !originalSaveIssue && server.leaseId
    ? qaReadCounters(targetOrigin) : null
  let client, browser, account, sandbox
  try {
    if (sandboxReload && (!server.active?.() || !/^[a-f0-9]{32}$/.test(server.leaseId) ||
        !isLoopbackHttp(targetOrigin) || !new URL(targetOrigin).port)) {
      throw Error('Managed QA sandbox lease unavailable')
    }
    const { chromium, request } = qaPlaywright(repo, server)
    const code = fixedCode(repo, server)
    client = await request.newContext({ storageState: { origins: [], cookies: gateCookies(targetOrigin, server) } })
    verifyDeployment(await json(client, server.deployPath, {}, targetOrigin), sha, server.settings?.branch)
    account = await acquireAccount({ slot: requestedSlot, profile,
      waitMs: reviewed ? profile?.review_wait_ms ?? 180000 : profile?.wait_ms ?? 30000,
      pollMs: profile?.poll_ms ?? 2000, runId, issue: freeStoryIssue })
    const { email, slot } = account
    await json(client, '/api/auth/email/send-code', { method: 'POST', data: { email } }, targetOrigin)
    const session = await json(client, '/api/auth/email/verify', {
      method: 'POST', headers: { 'X-Doki-Session-Mode': 'cookie' }, data: { email, code },
    }, targetOrigin)
    if (!/^[0-9a-f]{32}$/.test(session.session_id) || session.user?.email !== email) {
      throw Error('Invalid dev browser login')
    }
    await checkAccount(client, session, email, undefined, targetOrigin)
    let generationKey
    const storyOperation = async action => {
      if (!freeStoryIssue || !server.backendPython || !server.leaseId || !isLoopbackHttp(targetOrigin) ||
          (browser && !browser.isConnected())) throw Error('Managed QA story context unavailable')
      const operation = {
        action, issue: freeStoryIssue, run: runId, repo: resolve(repo), sha, slot, user: String(session.user.id),
        origin: targetOrigin, lease: server.leaseId, pid: process.pid, generationKey,
      }
      try {
        // Keep the event loop serving the account lock while Python verifies ownership.
        const output = await account.withStoryRequest(operation, input => new Promise((resolve, reject) => {
          const child = execFile(server.backendPython, ['-I', '-B', '-X', 'utf8', STORY_SCRIPT], {
            encoding: 'utf8', windowsHide: true, timeout: 90000,
          }, (error, stdout) => error ? reject(error) : resolve(stdout))
          child.stdin.on('error', reject)
          child.stdin.end(input)
        }))
        return JSON.parse(output)
      } catch {
        throw Error('Managed QA story check failed; do not generate or retry payment')
      }
    }
    const recovery = priorSlot ? await storyOperation('reconcile') : undefined
    if (priorSlot && !['clear', 'resume', 'pending'].includes(recovery?.status)) throw Error('Unknown prior story')
    const firstStory = recovery ? (recovery.status === 'clear' ? 'available' : recovery.status) : freeStoryIssue
      ? await prepareFreeStory(() => checkAccount(client, session, email, true, targetOrigin), storyOperation)
      : undefined
    const state = await client.storageState()
    state.origins = [{ origin: targetOrigin, localStorage: [
      { name: 'dokiworlds:session-id', value: session.session_id },
      { name: 'dokiworlds:user', value: JSON.stringify(session.user) },
    ] }]
    browser = await chromium.launch()
    const releaseAll = () => {
      try { account?.release() } finally { server.release(reads && { run: runId, counts: reads.counts }) }
    }
    const rawClose = browser.close.bind(browser)
    browser.close = async (...args) => {
      try {
        await sandbox?.close()
      } finally {
        try { await rawClose(...args) } finally { releaseAll() }
      }
    }
    browser.once('disconnected', () => {
      if (!sandbox) return releaseAll()
      void sandbox.close().catch(() => {}).finally(releaseAll)
    })
    const context = await browser.newContext(qaBrowserContextOptions(
      state, targetOrigin, locale ?? profile?.locale ?? 'en', readProbe,
    ))
    const verifyAccount = async reviewPack => {
      verifyDeployment(await json(context.request, server.deployPath, {}, targetOrigin), sha, server.settings?.branch)
      return checkAccount(context.request, session, email, reviewPack, targetOrigin)
    }
    if (sandboxReload) {
      if (!account.active()) throw Error('Managed QA sandbox account lock unavailable')
      const sandboxClient = client
      const owned = () => server.active() && account.active()
      sandbox = sandboxReloadSession({
        origin: targetOrigin, client: sandboxClient, owner: session.user.id, repo, sha, owned,
        sessionSelector: session.session_id,
        live: () => owned() && browser.isConnected(),
        verify: async () => {
          verifyReloadClaim()
          verifyDeployment(await json(sandboxClient, server.deployPath, {}, targetOrigin), sha, server.settings?.branch)
          return checkAccount(sandboxClient, session, email, undefined, targetOrigin)
        },
      })
      client = undefined // The sandbox session owns disposal, including after browser disconnect.
    }
    const check = () => verifyAccount()
    let bindingProof
    const storyEvidence = async () => {
      if (!generationKey) throw Error('No published-story submission in this QA session')
      await verifyAccount(true)
      const result = await storyOperation('evidence')
      if (result.status !== 'published') return result
      const published = await publishedStoryEvidence(accountApi, result.pack)
      if (published.versionId !== result.versionId || published.contentHash !== result.contentHash) {
        throw Error('Published story changed during evidence collection')
      }
      if (result.supplement !== true) return { ...result, published }
      if (!bindingProof) {
        try {
          const output = execFileSync(server.backendPython, [
            '-B', ISOLATED_SCRIPT, '--repo-dir', resolve(repo), '--case', 'time-binding', '--expected-sha', sha,
          ], {
            encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true, timeout: 540000,
            env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
          })
          bindingProof = timeBindingProof(output, sha)
        } catch {
          // Preserve the live observation even if the supplemental check fails or dev moves.
          bindingProof = { status: 'unverified' }
        }
      }
      return { ...result, published, bindingProof }
    }
    const accountApi = async (path, options = {}) => {
      const method = options.method || 'GET'
      reads?.record(path, method, 'start')
      try {
        const result = await json(context.request, path, { ...options, headers: {
          ...options.headers, Authorization: 'DokiSession ' + session.session_id,
        } }, targetOrigin)
        reads?.record(path, method, 'ok')
        return result
      } catch (error) {
        const status = / HTTP (\d{3})$/.exec(String(error?.message ?? ''))?.[1]
        reads?.record(path, method, status && +status < 500 ? 'denied' : 'failed')
        throw error
      }
    }
    if (readProbe) {
      try {
        const readOnly = async path => {
          if (!server.leaseId || !isLoopbackHttp(targetOrigin) || !account.active() || !browser.isConnected()) {
            throw Error('QA read lease changed')
          }
          return accountApi(path, { method: 'GET' })
        }
        await check()
        const ok = await testReadService(readProbe, session.user.id, readOnly, catalog)
        await check()
        return { ok, kind: readProbe, sha }
      } finally {
        await browser.close()
      }
    }
    const validateImport = async (manifest, assets) => {
      if (!creator || !/^http:\/\/127\.0\.0\.1:\d+$/.test(targetOrigin) || candidate || fixture) {
        throw Error('Import validation requires a managed local Creator session')
      }
      const body = importValidationBody(manifest, assets)
      await check()
      const data = await accountApi('/api/creator/imports/validate', { method: 'POST', ...body })
      return { status: 200, ...data }
    }
    const generationStatus = async () => {
      const waiver = await verifyAccount(true)
      if (waiver?.packId !== packId || !['held', 'used'].includes(waiver.status)) {
        throw Error('QA reconnect does not match the original free story')
      }
      // Completed drafts disappear from the list of in-flight generations.
      const result = await accountApi('/api/creator/packs/' + packId + '/status')
      if (result?.packId !== packId) throw Error('QA reconnect returned a different pack')
      return result
    }
    const review = freeReviewGuard(session.user.id, verifyAccount, accountApi)
    const stream = { status: null, failure: null }
    let ephemeralId
    let creationRequest
    const generationEvidence = async () => {
      if (!ephemeralId) throw Error('No submitted private playtest')
      const waiver = await verifyAccount(true)
      const bound = waiver?.packId === ephemeralId && ['held','used'].includes(waiver.status)
      return { ...stream, slot, bound, ...(bound ? { packId: ephemeralId } : {}) }
    }
    let submitted = false
    let submitting = false
    let confirmation
    const { blocked, blockedCounts, recordBlock } = blockedRequests(targetOrigin)
    const trials = new Set()
    const dialogues = new Set()
    await context.route('**/*', async route => {
      const req = route.request()
      if (['GET', 'HEAD', 'OPTIONS'].includes(req.method())) return route.continue()
      const url = new URL(req.url())
      const path = url.pathname
      let isPackCreate = false
      try {
        if (publishedStory || originalSaveIssue) throw new GuardDenial('Original story verification is read-only')
        const previewResponse = await sandbox?.initialize(req)
        if (previewResponse) return route.fulfill(previewResponse)
        if (url.origin !== targetOrigin) {
          if (!rtcHandshake(url, req.method(), req.headers(), targetOrigin)) throw new GuardDenial('Outside dev QA write scope')
          const response = await route.fetch({ maxRedirects: 0 }).catch(() => { throw new GuardDenial('RTC handshake failed') })
          if (response.status() >= 300 && response.status() < 400) throw new GuardDenial('RTC redirect refused')
          return route.fulfill({ response })
        }
        if (req.method() === 'DELETE' && /^\/api\/game\/save\/?$/.test(path)) {
          throw new GuardDenial('Use ensureSaveSpace for full QA accounts')
        }
        if (/^\/api\/(billing|payments?|checkout|entitlements|auth|ops)(\/|$)/.test(path)) {
          const post = req.method() === 'POST' && req.headers().authorization === 'DokiSession ' + session.session_id
          const body = path.endsWith('/reserve') && post ? req.postDataJSON() : null
          if (post && freeRequest(path, body, trials, dialogues)) {
            if (!path.endsWith('/reserve')) return route.continue()
            const live = path === '/api/billing/live-chat/reserve'
            if (live && !(await check()).freeCall) throw new GuardDenial('Free live trial unavailable')
            const response = await fetchSameOriginRoute(route, targetOrigin, context.request).catch(() => { throw new GuardDenial('Reservation failed') })
            if (response.status() >= 300 && response.status() < 400) throw new GuardDenial('Reservation redirect refused')
            if (response.ok()) {
              const receipt = await response.json().catch(() => { throw new GuardDenial('Invalid reservation receipt') })
              if (live) {
                if (!freeReceipt(receipt)) throw new GuardDenial('Unverified live trial receipt')
                trials.add(receipt.chargeId)
              } else {
                if (!freeDialogue(receipt, body)) throw new GuardDenial('Unverified dialogue receipt')
                dialogues.add(receipt.chargeId)
              }
            }
            return route.fulfill({ response })
          }
          throw new GuardDenial('Outside dev QA write scope')
        }
        if (reconnect && /^\/api\/(creator|studio)(\/|$)/.test(path)) {
          throw new GuardDenial('QA reconnect forbids creator writes')
        }
        if (/^\/api\/creator\/packs(?:\/stream)?\/?$/.test(path)) {
          isPackCreate = true
          if (!creator || !confirmation || submitted || submitting || req.method() !== 'POST' ||
              req.headers().authorization !== 'DokiSession ' + session.session_id ||
              req.postDataJSON()?.durationTier !== 'short') {
            throw new GuardDenial('Only one free short story per QA Run')
          }
          submitting = true
          try {
            if (!(await check()).freeStory) throw new GuardDenial('Free first short story unavailable')
            if (!confirmation || submitted) throw new GuardDenial('Free confirmation expired')
            if (confirmation.preview) {
              await route.abort('blockedbyclient')
              confirmation?.resolve()
              return
            }
            if (recovery && (recovery.status !== 'clear' || req.postDataJSON().ephemeralPlaytest !== true)) {
              throw new GuardDenial('Only a cleared private generation may proceed')
            }
            if (req.postDataJSON().ephemeralPlaytest === true) {
              const key = req.headers()['idempotency-key']
              review.arm(key)
              creationRequest = req
              ephemeralId = 'creator_playtest_' + createHash('sha256').update(session.user.id + ':' + key).digest('hex').slice(0, 32)
            }
            else if (freeStoryIssue) {
              const key = req.headers()['idempotency-key']
              requireRun(key)
              generationKey = key
            }
            submitted = true
            confirmation.resolve()
          } finally {
            submitting = false
          }
        } else if (/^\/api\/creator\/packs\/[^/]+\/(resume|art|generation-checkpoint)(\/|$)/.test(path)) {
          const isCheckpoint = /^\/api\/creator\/packs\/[^/]+\/generation-checkpoint$/.test(path)
          const isResumeStream = /^\/api\/creator\/packs\/[^/]+\/resume\/stream$/.test(path)
          if (!creator || url.search || req.headers().authorization !== 'DokiSession ' + session.session_id ||
              (!isCheckpoint && !isResumeStream)) throw new GuardDenial('Paid retries and extra media are disabled')
          if (!submitted) await review.adopt()
          if (isCheckpoint) {
            const payload = req.postDataJSON()
            await review.approve(path, req.method(), payload)
            const response = await fetchSameOriginRoute(route, targetOrigin, context.request).catch(() => { throw new GuardDenial('QA review failed') })
            if (response.status() >= 300 && response.status() < 400) throw new GuardDenial('QA review redirect refused')
            if (response.status() >= 400 && response.status() < 500) review.releaseApproval(payload?.stage)
            return route.fulfill({ response })
          }
          await review.resume(path, req.method(), req.headers(), req.postData() ? req.postDataJSON() : null)
        } else if (/^\/api\/(creator|studio)(\/|$)/.test(path)) {
          // Only allow non-publishing draft playtest/framework reads or explicit helpers via accountApi;
          // block browser-initiated publish, delete, fork, or media generation mutations, except
          // clearing the UI layout binding on a verified mutable private draft.
          if (/\/(publish|unpublish|fork|delete|regenerate|media|voice|tts|video|image)(\/|$)/i.test(path)) {
            throw new GuardDenial('Outside dev QA creator/studio write scope')
          }
          if (req.method() === 'DELETE') {
            if (!creatorUiArtifactPath.test(path)) {
              throw new GuardDenial('Outside dev QA creator/studio write scope')
            }
            const body = typeof req.postDataJSON === 'function' ? req.postDataJSON() : null
            const target = parseCreatorUiArtifactClear(req.url(), req.method(), req.headers(), body, session.session_id)
            if (!target) throw new GuardDenial('Outside dev QA creator/studio write scope')
            const summary = await accountApi('/api/creator/packs/summary')
            if (!isMutableDraftForUiClear(summary, target.packId, target.versionId, catalog)) {
              throw new GuardDenial('Outside dev QA creator/studio write scope')
            }
          }
        }
      } catch (error) {
        const reason = error instanceof GuardDenial ? error.message
          : error instanceof SyntaxError ? 'Invalid request body' : 'QA request failed'
        const message = recordBlock(req.method(), url, reason)
        if (isPackCreate) confirmation?.reject(Error(message))
        return route.abort('blockedbyclient')
      }
      return route.continue()
    })
    const page = await context.newPage()
    if (reads) {
      page.on('request', req => reads.record(req.url(), req.method(), 'start'))
      page.on('requestfailed', req => reads.record(req.url(), req.method(), 'failed'))
      page.on('response', res => {
        const status = res.status()
        if (status >= 400 || (status >= 200 && status < 300)) {
          reads.record(res.url(), res.request().method(), status < 300 ? 'ok' : status >= 500 ? 'failed' : 'denied')
        }
      })
    }
    if (freeStoryIssue) {
      const creation = req => req === creationRequest
      page.on('response', response => {
        if (creation(response.request())) stream.status = response.status()
      })
      page.on('requestfailed', req => {
        if (creation(req)) stream.failure = /^net::ERR_[A-Z_]+$/.test(req.failure()?.errorText)
          ? req.failure().errorText : 'transport'
      })
    }
    const runtimeEvidence = sandbox && sandboxRuntimeEvidence(page, targetOrigin, sandbox.boundPlayUrl)
    if (entryPath === '/' && !creator && [reconnect, publishedStory, freeStoryIssue, sandboxReload, fixture,
        candidate, originalSaveIssue, readProbe].every(v => v === undefined)) entryPath = profile?.resources.entry ?? '/'
    const home = await page.goto(targetOrigin + (entryPath === '/' ? '' : entryPath), { waitUntil: 'domcontentloaded' })
    if (!home?.ok() || new URL(page.url()).origin !== targetOrigin || page.url().includes('/gate.html')) {
      throw Error('dev homepage gate failed')
    }
    if (originalSaveIssue) {
      const { originalSaveProbe } = await import('./doki_original_save.mjs')
      const inspect = originalSaveProbe(accountApi, async () => {
        if (!server.active?.() || !account.active() || !browser.isConnected()) throw Error('Original save lease expired')
        checkOriginalSave()
        await check()
      }, slot)
      return { slot, origin: targetOrigin, browser, context, page, inspectOriginalSave: inspect, blocked, blockedCounts }
    }
    if (reviewed) {
      let pinnedVersion, pinnedPack
      const checkCandidate = async () => {
        if (!server.active?.() || !account.active() || !browser.isConnected()) throw Error('Candidate lease expired')
        await check()
        const { projects } = await accountApi('/api/studio/projects')
        const { selectDraft } = await import('./doki_candidate.mjs')
        const original = selectDraft(projects, reviewed, session.user.id, slot)
        const version = original.currentVersion.id ?? original.currentVersion.versionId
        if (!version || (pinnedVersion && (pinnedVersion !== version || pinnedPack !== original.packId)))
          throw Error('Original draft revision changed')
        pinnedVersion = version
        pinnedPack = original.packId
        const fresh = verifyTree()
        // The verifier independently checks ancestry and affected files each time.
        // An unrelated tip change must not replace the exact reviewed base.
        if (Object.keys(reviewed).some(k => k !== 'tip' && fresh[k] !== reviewed[k])) throw Error('Candidate tree changed')
        return pinnedPack
      }
      const original = await checkCandidate()
      const { attachFrontend } = await import('./doki_candidate.mjs')
      return await attachFrontend(browser, context.request, session, targetOrigin, reviewed, original, pinnedVersion, checkCandidate, slot)
    }
    if (publishedStory) {
      await check()
      const published = await publishedStoryEvidence(accountApi, packHash)
      return { slot, origin: targetOrigin, browser, context, page, published, blocked, blockedCounts }
    }
    if (reconnect) {
      const generation = await generationStatus()
      return { slot, origin: targetOrigin, browser, context, page, check, generation, generationStatus, blocked, blockedCounts }
    }
    await check()
    // Only the visible, zero-diamond confirmation can arm the generation request.
    const confirmFree = async ({ preview = false } = {}) => {
      if (recovery && recovery.status !== 'clear') throw Error('No new generation during reconciliation')
      if (!creator || submitted || confirmation || new URL(page.url()).origin !== targetOrigin) {
        throw Error('QA generation not permitted')
      }
      const dialog = page.getByRole('dialog', { name: /^(Confirm free generation|确认免费生成|確認免費生成)$/ })
      await dialog.waitFor({ state: 'visible', timeout: 5000 })
      const row = dialog.locator('tr').filter({ hasText: /Charged now|本次实扣|本次實扣/ })
      if (!await row.isVisible() || !/^(Charged now|本次实扣|本次實扣)\s+0$/.test((await row.innerText()).trim())) {
        throw Error('Free story quote missing or nonzero')
      }
      const button = dialog.getByRole('button', { name: /^(Generate my story for free|免费生成我的故事|免費生成我的故事)$/ })
      const result = new Promise((resolve, reject) => { confirmation = { resolve, reject, preview } })
      const timer = setTimeout(() => confirmation?.reject(Error('Free confirmation timed out')), 15000)
      try {
        await Promise.all([
          result,
          button.click({ timeout: 5000 }),
        ])
      } finally {
        clearTimeout(timer)
        confirmation = undefined
      }
    }
    const ensureSaveSpace = saveSpaceGuard(check, accountApi)
    const prepare = async (language, existingOnly) => {
      await check()
      return ensureStory(language, session.user.id, accountApi, { existingOnly, catalog })
    }
    const pending = new Map()
    const story = (language, { existingOnly = false } = {}) => {
      if (profile && !profile.resources.story_locales.includes(language === 'zh' ? 'zh-TW' : language)) {
        throw Error('Unavailable QA story language')
      }
      const key = JSON.stringify([language, existingOnly])
      if (!pending.has(key)) pending.set(key, prepare(language, existingOnly).finally(() => pending.delete(key)))
      return pending.get(key)
    }
    const reviews = new Map()
    const reviewDraft = language => {
      if (!reviews.has(language)) {
        reviews.set(
          language,
          check()
            .then(() => ensureReviewDraft(language, session.user.id, accountApi, check, catalog))
            .finally(() => reviews.delete(language)),
        )
      }
      return reviews.get(language)
    }
    let fallbackPending
    const fallbackDraft = async scenario => {
      if (!creator || reviewed || reconnect || publishedStory || freeStoryIssue || sandboxReload ||
          process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR ||
          !sandboxCliSha.test(sha) || !isLoopbackHttp(targetOrigin)) {
        throw Error('Fallback draft requires the managed local creator QA lease')
      }
      if (fallbackPending) throw Error('Fallback QA draft preparation already in progress')
      const checkLease = async () => {
        if (!server.active?.() || !account.active() || !browser.isConnected()) {
          throw Error('Fallback QA lease is no longer active')
        }
        await check()
      }
      fallbackPending = ensureFallbackDraft(scenario, session.user.id, accountApi, checkLease, catalog)
      try { return await fallbackPending } finally { fallbackPending = undefined }
    }
    const routeRecap = language => ensureRouteRecap(language, session.user.id, accountApi, check, catalog)
    const skipPrologue = async () => {
      if (!creator || !new URL(page.url()).pathname.startsWith('/create/playtest/') ||
          new URL(page.url()).origin !== targetOrigin) throw Error('Expected private playtest')
      const button = page.getByRole('button', { name: /^(Skip prologue|跳過序章|跳过序章)$/i })
      await button.click({ timeout: 30000 })
      await button.waitFor({ state: 'hidden', timeout: 15000 })
    }
    return { slot, origin: targetOrigin, browser, context, page, check, story, routeRecap, reviewDraft, fallbackDraft, ensureSaveSpace, confirmFree, skipPrologue, recovery, generationEvidence, validateImport,
      firstStory, storyEvidence, blocked, blockedCounts, ...(sandbox && { runSandboxReload: sandbox.run, sandboxReloadEvidence: sandbox.evidence, runtimeEvidence }) }
  } catch (error) {
    if (browser) await browser.close()
    else {
      try { account?.release() } finally { server.release() }
    }
    throw error
  } finally {
    await client?.dispose()
  }
}

export const DOKI_330_PINNED = Object.freeze({
  issue: '01a2bc00-7d3a-71b4-99e4-d44625256c72',
  slot: 1,
  packId: 'proj_dbf8560c00d89294',
  versionId: 'pv_566deca815bd47a7a736d2e45660d28a',
  baseSha: '75cdc85b27d87e172c103c340d1198c30a7fc1e5',
  tree: 'dd33ad550c698fc467d50189423e61e08ea007a8',
})

export function validatePinnedDraftMetadata({ summary, versions, preview, framework }) {
  const { packId, versionId } = DOKI_330_PINNED
  const summaries = (summary?.packs ?? summary)
  const matchedSummary = Array.isArray(summaries) ? summaries.filter(row => row?.packId === packId) : []
  if (matchedSummary.length !== 1 || matchedSummary[0].visibility !== 'private' ||
      matchedSummary[0].published !== false || matchedSummary[0].versionKind !== 'draft' ||
      (matchedSummary[0].draftVersionId ?? matchedSummary[0].versionId) !== versionId) {
    throw Error('DOKI-330 summary does not match pinned private draft')
  }
  const matchedVersion = Array.isArray(versions)
    ? versions.filter(row => row?.id === versionId)
    : []
  if (matchedVersion.length !== 1 || matchedVersion[0].status !== 'draft' ||
      matchedVersion[0].isDraft !== true || matchedVersion[0].actionRulesVersion !== 3) {
    throw Error('DOKI-330 version list does not confirm pinned draft version')
  }
  if (preview?.packId !== packId || preview.versionId !== versionId ||
      preview.visibility !== 'private' || preview.published !== false ||
      preview.canEdit !== true || preview.versionKind !== 'draft' ||
      preview.actionRulesVersion !== 3 || !/^[0-9a-f]{64}$/.test(preview.contentHash ?? '')) {
    throw Error('DOKI-330 deck preview does not match pinned private draft')
  }
  if (framework?.editable !== true || framework.actionRulesVersion !== 3 ||
      framework.questDesignVersion !== 3 || !/^[0-9a-f]{64}$/.test(framework.baseline ?? '') ||
      !Array.isArray(framework.toolFramework?.tools) ||
      !framework.toolFramework.tools.some(t => t?.id === 'inspect_lantern')) {
    throw Error('DOKI-330 v3-framework does not match editable pinned draft')
  }
  return { baseline: framework.baseline, contentHash: preview.contentHash }
}

// Single-issue read-only snapshot verification for DOKI-330's pinned private draft version.
// Never exposes session credentials, never proxies arbitrary endpoints, never writes the live draft.
export async function verifyDoki330PinnedDraft(repo, runId, sha, overrides) {
  if (overrides !== undefined) throw Error('DOKI-330 pinned verification does not accept custom targets')
  requireRun(runId)
  if (typeof sha !== 'string' || !sandboxCliSha.test(sha)) throw Error('Invalid QA deployment SHA')
  if (process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR) {
    throw Error('DOKI-330 pinned verification requires the default managed local server')
  }
  const { issue, slot: pinnedSlot, packId, versionId, baseSha, tree } = DOKI_330_PINNED
  const server = ensureLocalServer(repo, sha)
  const targetOrigin = server.origin
  const profile = server.settings?.accounts
  let client, browser, account
  try {
    if (!server.active?.() || !/^[a-f0-9]{32}$/.test(server.leaseId) ||
        !server.backendPython || !isLoopbackHttp(targetOrigin) || !new URL(targetOrigin).port) {
      throw Error('Managed local server lease unavailable for DOKI-330 pinned verification')
    }
    const { chromium, request } = qaPlaywright(repo, server)
    const code = fixedCode(repo, server)
    client = await request.newContext({ storageState: { origins: [], cookies: gateCookies(targetOrigin, server) } })
    verifyDeployment(await json(client, server.deployPath, {}, targetOrigin), sha, server.settings?.branch)
    account = await acquireAccount({ slot: pinnedSlot, profile, waitMs: profile?.review_wait_ms ?? 180000, pollMs: profile?.poll_ms ?? 2000, runId, issue })
    if (account.slot !== pinnedSlot) throw Error('Expected exclusive QA slot 1')
    const { email } = account
    await json(client, '/api/auth/email/send-code', { method: 'POST', data: { email } }, targetOrigin)
    const session = await json(client, '/api/auth/email/verify', {
      method: 'POST', headers: { 'X-Doki-Session-Mode': 'cookie' }, data: { email, code },
    }, targetOrigin)
    if (!/^[0-9a-f]{32}$/.test(session.session_id) || session.user?.email !== email) {
      throw Error('Invalid dev browser login')
    }
    await checkAccount(client, session, email, undefined, targetOrigin)
    const state = await client.storageState()
    state.origins = [{ origin: targetOrigin, localStorage: [
      { name: 'dokiworlds:session-id', value: session.session_id },
      { name: 'dokiworlds:user', value: JSON.stringify(session.user) },
    ] }]
    browser = await chromium.launch()
    const context = await browser.newContext({ storageState: state, locale: 'en', serviceWorkers: 'block' })
    await context.route('**/*', route =>
      ['GET', 'HEAD', 'OPTIONS'].includes(route.request().method()) ? route.continue() : route.abort('blockedbyclient'))
    const readApi = path => json(context.request, path, {
      headers: { Authorization: 'DokiSession ' + session.session_id },
    }, targetOrigin)

    const summary = await readApi('/api/creator/packs/summary')
    const versions = await readApi('/api/creator/packs/' + packId + '/versions')
    const preview = await readApi('/api/creator/packs/' + packId + '/deck-preview')
    const framework = await readApi('/api/creator/packs/' + packId + '/v3-framework')
    const { baseline, contentHash } = validatePinnedDraftMetadata({ summary, versions, preview, framework })

    // Observe the formal logged-in UI issuing its own authenticated read-only deck-preview request.
    const page = await context.newPage()
    let uiObserved = null
    page.on('response', async res => {
      try {
        const u = new URL(res.url())
        if (u.origin !== targetOrigin || res.request().method() !== 'GET' ||
            u.pathname !== '/api/creator/packs/' + packId + '/deck-preview') return
        if (res.status() === 200) {
          const body = await res.json().catch(() => null)
          if (body?.packId === packId && body.versionId === versionId && body.contentHash === contentHash) {
            uiObserved = { status: 200, versionId: body.versionId, contentHash: body.contentHash }
          }
        }
      } catch {}
    })
    const nav = await page.goto(targetOrigin + '/create/deck/' + packId, { waitUntil: 'domcontentloaded', timeout: 90000 })
    if (!nav?.ok() || new URL(page.url()).origin !== targetOrigin) throw Error('Formal Creator UI unavailable')
    const deadline = Date.now() + 30000
    while (!uiObserved && Date.now() < deadline) {
      await page.waitForTimeout(250)
    }
    if (!uiObserved) throw Error('Formal Creator UI did not observe authenticated pinned deck-preview 200')

    const operation = {
      action: 'pinned_replay',
      issue,
      run: runId,
      repo: resolve(repo),
      sha,
      slot: pinnedSlot,
      user: String(session.user.id),
      origin: targetOrigin,
      lease: server.leaseId,
      pid: process.pid,
      packId,
      versionId,
      baseSha,
      tree,
      baseline,
      contentHash,
    }
    const invoke = async request => {
      const output = await account.withStoryRequest(request, input => new Promise((resolveOut, rejectOut) => {
        const child = execFile(server.backendPython, ['-I', '-B', '-X', 'utf8', ISOLATED_SCRIPT, '--doki-330-pinned-replay'], {
          encoding: 'utf8', windowsHide: true, timeout: 420000,
        }, (error, stdout) => error ? rejectOut(error) : resolveOut(stdout))
        child.stdin.on('error', rejectOut)
        child.stdin.end(input)
      }))
      return JSON.parse(output)
    }
    const replay = await invoke(operation).catch(() => { throw Error('DOKI-330 isolated pinned replay failed') })

    // Confirm the live shared private draft remained completely untouched.
    const after = await readApi('/api/creator/packs/' + packId + '/deck-preview')
    if (after?.packId !== packId || after.versionId !== versionId || after.contentHash !== contentHash) {
      throw Error('Live private draft changed during isolated replay')
    }
    if (replay.verifiedTarget) {
      const confirmation = await invoke({ ...operation, action: 'confirm_pinned_replay' })
      if (confirmation.confirmed !== replay.verifiedTarget || confirmation.tree !== replay.verifiedTree) {
        throw Error('Stage-two replay receipt mismatch')
      }
    }
    return {
      ...replay,
      liveUiReadOnly: {
        route: '/create/deck/' + packId,
        deckPreviewStatus: uiObserved.status,
        versionId: uiObserved.versionId,
        contentHash: uiObserved.contentHash,
        unchangedAfterReplay: true,
      },
    }
  } finally {
    try { await browser?.close() } finally {
      try { await client?.dispose() } finally {
        try { account?.release() } finally { server.release() }
      }
    }
  }
}

export const DOKI_321_ORIGINAL_PLAY = Object.freeze({
  issue: '01a2bbdd-69fb-7701-a431-fc5adbc60525',
  identifier: 'DOKI-321',
  slot: 2,
  saveSlot: 2,
  title: '退票單上的妹妹',
  baseSha: '07aab06e836486a7c588051617b9f89eb364da0b',
  tree: 'ec7402d51601924fd755185388606af52171b6c8',
})

const DOKI_321_PACK_ID_PATTERN = /^[a-zA-Z0-9_-]{1,100}$/
const DOKI_321_SAFE_HEADERS = [
  'accept', 'accept-language', 'x-doki-content-language', 'content-type',
  'x-doki-state-mode', 'x-doki-ambient-npc-actions',
]
const DOKI_321_READ_PATHS = new Set([
  '/api/auth/me', '/api/billing/me', '/api/billing/subscription-catalog/v2', '/api/billing/play-chat/quote',
  '/api/settlements/me', '/api/deploy-info', '/api/health', '/api/public-runtime-config.js',
  '/api/home', '/api/home/character-access', '/api/home/genre-counts', '/api/home/interests',
  '/api/home/recommendations', '/api/cabinet/cards', '/api/plaza', '/api/worlds/catalog',
  '/api/world/recommendations', '/api/game/packs', '/api/game/slots', '/api/game/library',
  '/api/community/works/script', '/api/community/works/script/likes',
])
const DOKI_321_PACK_READ_PATHS = new Set([
  '/api/game/pack', '/api/game/pack-opening', '/api/game/pack-preview',
  '/api/game/bootstrap', '/api/game/save', '/api/game/journal', '/api/game/backup',
  '/api/game/step-presentation', '/api/game/content-version',
  '/api/game/operation-view', '/api/game/ordinary-content', '/api/game/battle/narration/log',
])
const DOKI_321_AUX_PLAY_POST_PATHS = new Set([
  '/api/game/chapter-openings', '/api/game/chapter-openings/refresh',
  '/api/game/scene-agent', '/api/game/quest-agent', '/api/game/quest-accept-speech',
  '/api/game/interaction-consent', '/api/game/ordinary-content', '/api/game/ordinary-content/records',
  '/api/game/random-events/presentation', '/api/game/random-events/dismiss',
  '/api/game/scene-object/narration', '/api/game/battle/moves', '/api/game/battle/narration',
  '/api/director/warm', '/api/director/turn/stream', '/api/director/settle',
  '/api/director/intent', '/api/director/template', '/api/director/recommendations/retry', '/api/director/retry',
])
const DOKI_321_ACTION_KEYS = new Set([
  'actionId', 'targetId', 'clientStateVersion', 'idempotencyKey', 'input',
  'capability', 'approach', 'itemInstanceId',
])
const DOKI_321_JOURNAL_KEYS = new Set(['journal', 'stateRevision', 'expectedJournalVersion'])

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

export function doki321CandidateHeaders(headers = {}) {
  const normalized = Object.fromEntries(
    Object.entries(headers ?? {}).map(([k, v]) => [k.toLowerCase(), v]),
  )
  return Object.fromEntries(
    DOKI_321_SAFE_HEADERS.filter(k => typeof normalized[k] === 'string' && normalized[k]).map(k => [k, normalized[k]]),
  )
}

export function permittedDoki321Api(url, method, packId, data, dialogues = new Set()) {
  if (typeof packId !== 'string' || !DOKI_321_PACK_ID_PATTERN.test(packId) ||
      packId.startsWith('playtest_') || packId.startsWith('lab_')) {
    return false
  }
  const path = url.pathname
  if (/%|\\|\/\//.test(path)) return false
  const packIds = url.searchParams.getAll('packId')
  const saveSlots = url.searchParams.getAll('saveSlot')
  if (packIds.length && (packIds.length !== 1 || packIds[0] !== packId)) return false
  if (saveSlots.length && (saveSlots.length !== 1 || saveSlots[0] !== String(DOKI_321_ORIGINAL_PLAY.saveSlot))) {
    return false
  }
  if (method === 'GET' || method === 'HEAD') {
    if (DOKI_321_READ_PATHS.has(path)) return true
    if (/^\/api\/plaza\/covers\/[\w-]+$/.test(path)) return true
    if (/^\/api\/home\/avatars\/[\w-]+\/soul-portrait$/.test(path)) return true
    return packIds.length === 1 && DOKI_321_PACK_READ_PATHS.has(path)
  }
  if (method !== 'POST') return false

  if (path === '/api/game/action') {
    if (packIds.length !== 1 || saveSlots.length !== 1 || !isPlainObject(data)) return false
    const keys = Object.keys(data)
    if (!keys.every(key => DOKI_321_ACTION_KEYS.has(key))) return false
    if (typeof data.actionId !== 'string' || !data.actionId || data.actionId.length > 200 ||
        data.actionId === 'action_system_debug_console_framework') return false
    if (typeof data.targetId !== 'string' || !data.targetId || data.targetId.length > 200) return false
    if (!Number.isSafeInteger(data.clientStateVersion) || data.clientStateVersion < 0) return false
    if (typeof data.idempotencyKey !== 'string' || !data.idempotencyKey || data.idempotencyKey.length > 512) {
      return false
    }
    if (data.input !== undefined && data.input !== null && !isPlainObject(data.input)) return false
    for (const opt of ['capability', 'approach', 'itemInstanceId']) {
      if (data[opt] !== undefined && (typeof data[opt] !== 'string' || data[opt].length > 200)) return false
    }
    return true
  }
  if (path === '/api/game/journal') {
    if (packIds.length !== 1 || saveSlots.length !== 1 || !isPlainObject(data)) return false
    const keys = Object.keys(data)
    if (!keys.every(key => DOKI_321_JOURNAL_KEYS.has(key))) return false
    return isPlainObject(data.journal) &&
      Number.isSafeInteger(data.stateRevision) && data.stateRevision >= 0 &&
      Number.isSafeInteger(data.expectedJournalVersion) && data.expectedJournalVersion >= 0
  }
  if (DOKI_321_AUX_PLAY_POST_PATHS.has(path)) {
    return packIds.length === 1 && saveSlots.length === 1 && (data === undefined || isPlainObject(data))
  }
  if (path === '/api/billing/play-chat/quote') {
    return data === undefined || (isPlainObject(data) && (data.packId === undefined || data.packId === packId))
  }
  if (path === '/api/billing/play-chat/reserve') {
    return isPlainObject(data) && data.packId === packId &&
      data.amountMax === 0 && !data.paidConfirmed && ['free', 'launch', 'video'].includes(data.feeSource)
  }
  const charge = /^\/api\/billing\/charges\/(ch_[a-f0-9]{24})\/(?:settle|release)$/.exec(path)
  return Boolean(charge && dialogues.has(charge[1]))
}

export function extractDoki321ActionRevision(parsed, beforeRevision) {
  if (!Number.isSafeInteger(beforeRevision) || beforeRevision < 0) {
    throw Error('Invalid DOKI-321 beforeRevision')
  }
  let next
  if (Number.isSafeInteger(parsed?.state?.revision)) {
    next = parsed.state.revision
  } else if (Array.isArray(parsed?.resolution?.patch)) {
    const revPatch = parsed.resolution.patch.find(entry => entry?.path === '/revision' && Number.isSafeInteger(entry.after))
    if (revPatch) next = revPatch.after
  }
  if (next === undefined) return beforeRevision
  if (!Number.isSafeInteger(next) || next < beforeRevision) {
    throw Error('Unexpected DOKI-321 save revision regression')
  }
  return next
}

export function validateOriginalSaveSnapshot({ listing, contentVersion, pinned = null }) {
  const rows = Array.isArray(listing) ? listing : listing?.slots
  if (!Array.isArray(rows)) throw Error('Unknown original save listing format')
  const matches = rows.filter(row =>
    row?.slot === DOKI_321_ORIGINAL_PLAY.saveSlot && row.packTitle === DOKI_321_ORIGINAL_PLAY.title,
  )
  if (matches.length !== 1) throw Error('Expected unique original world and save slot 2')
  const [row] = matches
  if (row.status !== 'ready' || typeof row.packId !== 'string' ||
      !DOKI_321_PACK_ID_PATTERN.test(row.packId) || row.packId.startsWith('playtest_') ||
      row.packId.startsWith('lab_') || !Number.isSafeInteger(row.revision) || row.revision < 0) {
    throw Error('Original save slot 2 is not in a ready playable state')
  }
  const contentHash = typeof contentVersion?.contentHash === 'string' ? contentVersion.contentHash.trim() : ''
  if (!contentHash || contentHash.length > 128) throw Error('Original content version hash unavailable')
  const versionId = typeof contentVersion?.versionId === 'string' && contentVersion.versionId
    ? contentVersion.versionId : null
  const packContentVersion = typeof row.contentVersion === 'string' && row.contentVersion
    ? row.contentVersion : null
  if (pinned) {
    if (row.packId !== pinned.packId || contentHash !== pinned.contentHash ||
        versionId !== pinned.versionId || packContentVersion !== pinned.contentVersion) {
      throw Error('Original work or content version changed during candidate play')
    }
    if (row.revision < pinned.minRevision) {
      throw Error('Original save revision regressed during candidate play')
    }
  }
  const packHash = createHash('sha256').update(row.packId).digest('hex')
  const summaryHash = createHash('sha256').update(JSON.stringify(row)).digest('hex')
  return {
    packId: row.packId,
    packHash,
    title: DOKI_321_ORIGINAL_PLAY.title,
    slot: DOKI_321_ORIGINAL_PLAY.slot,
    saveSlot: DOKI_321_ORIGINAL_PLAY.saveSlot,
    revision: row.revision,
    contentVersion: packContentVersion,
    contentHash,
    versionId,
    summaryHash,
    hasBackup: row.hasBackup === true,
    currentObjective: typeof row.currentObjective === 'string' ? row.currentObjective : null,
    currentObjectiveDetail: typeof row.currentObjectiveDetail === 'string' ? row.currentObjectiveDetail : null,
    chapterTitle: typeof row.chapterTitle === 'string' ? row.chapterTitle : null,
    roomName: typeof row.roomName === 'string' ? row.roomName : null,
  }
}

// Managed candidate-frontend bridge for DOKI-321 original-save gameplay verification.
// Real QA slot 2 credentials stay solely inside the managed APIRequestContext; the candidate
// loopback frontend receives only a random placeholder session and whitelisted same-origin proxying.
export async function openDoki321CandidatePlay(repo, runId, sha, stateDir, overrides) {
  if (overrides !== undefined) throw Error('DOKI-321 candidate play does not accept custom targets')
  requireRun(runId)
  if (typeof sha !== 'string' || !sandboxCliSha.test(sha)) throw Error('Invalid QA deployment SHA')
  if (typeof stateDir !== 'string' || !stateDir.trim()) throw Error('Candidate isolated stack stateDir required')
  if (process.env.MTW_DOKI_QA_ORIGIN || process.env.MTW_DOKI_LOCAL_SERVER_DIR) {
    throw Error('DOKI-321 candidate play requires the default managed local server')
  }
  const { issue, slot: pinnedSlot, saveSlot, baseSha, tree } = DOKI_321_ORIGINAL_PLAY
  const resolvedRepo = resolve(repo)
  const resolvedStateDir = resolve(stateDir)
  const server = ensureLocalServer(resolvedRepo, sha)
  const managedOrigin = server.origin
  const profile = server.settings?.accounts
  let client, browser, account
  try {
    if (!server.active?.() || !/^[a-f0-9]{32}$/.test(server.leaseId) ||
        !server.backendPython || !isLoopbackHttp(managedOrigin) || !new URL(managedOrigin).port) {
      throw Error('Managed local server lease unavailable for DOKI-321 candidate play')
    }
    const { chromium, request } = qaPlaywright(resolvedRepo, server)
    const code = fixedCode(resolvedRepo, server)
    client = await request.newContext({ storageState: { origins: [], cookies: gateCookies(managedOrigin, server) } })
    verifyDeployment(await json(client, server.deployPath, {}, managedOrigin), sha, server.settings?.branch)
    account = await acquireAccount({ slot: pinnedSlot, profile, waitMs: profile?.review_wait_ms ?? 180000, pollMs: profile?.poll_ms ?? 2000, runId, issue })
    if (account.slot !== pinnedSlot) throw Error('Expected exclusive QA slot 2')
    const { email } = account
    await json(client, '/api/auth/email/send-code', { method: 'POST', data: { email } }, managedOrigin)
    const session = await json(client, '/api/auth/email/verify', {
      method: 'POST', headers: { 'X-Doki-Session-Mode': 'cookie' }, data: { email, code },
    }, managedOrigin)
    if (!/^[0-9a-f]{32}$/.test(session.session_id) || session.user?.email !== email) {
      throw Error('Invalid dev browser login')
    }
    await checkAccount(client, session, email, undefined, managedOrigin)

    const managedApi = (path, options = {}) => json(client, path, {
      ...options,
      headers: {
        'X-Doki-Content-Language': 'zh-TW',
        ...options.headers,
        Authorization: 'DokiSession ' + session.session_id,
      },
    }, managedOrigin)

    let pendingAuth
    const authorizeLive = () => {
      if (!pendingAuth) {
        pendingAuth = (async () => {
          if (!server.active?.() || !account.active() || (browser && !browser.isConnected())) {
            throw Error('DOKI-321 candidate play lease or slot lock expired')
          }
          const operation = {
            action: 'doki_321_candidate_play',
            issue,
            run: runId,
            repo: resolvedRepo,
            sha,
            slot: pinnedSlot,
            saveSlot,
            user: String(session.user.id),
            origin: managedOrigin,
            lease: server.leaseId,
            pid: process.pid,
            stateDir: resolvedStateDir,
            baseSha,
            tree,
          }
          const output = await account.withStoryRequest(operation, input => new Promise((resolveOut, rejectOut) => {
            const child = execFile(server.backendPython, ['-I', '-B', '-X', 'utf8', ISOLATED_SCRIPT, '--doki-321-candidate-play'], {
              encoding: 'utf8', windowsHide: true, timeout: 90000,
            }, (error, stdout) => error ? rejectOut(error) : resolveOut(stdout))
            child.stdin.on('error', rejectOut)
            child.stdin.end(input)
          }))
          return JSON.parse(output)
        })().finally(() => { pendingAuth = undefined })
      }
      return pendingAuth
    }

    const authorized = await authorizeLive()
    const candidateOrigin = authorized.origin
    if (managedOrigin === candidateOrigin ||
        ![managedOrigin, candidateOrigin].every(u => /^http:\/\/127\.0\.0\.1:\d+$/.test(u))) {
      throw Error('Separate loopback services required for DOKI-321 candidate play')
    }

    const readManagedOriginalSave = async (pinned = null) => {
      const listing = await managedApi('/api/game/slots?allWorlds=true&currentJourney=true&includeOtherLanguageSaves=true&includeQuestHint=true')
      const rows = Array.isArray(listing) ? listing : listing?.slots
      const match = Array.isArray(rows)
        ? rows.find(row => row?.slot === saveSlot && row.packTitle === DOKI_321_ORIGINAL_PLAY.title)
        : null
      if (!match?.packId || !DOKI_321_PACK_ID_PATTERN.test(match.packId)) {
        throw Error('Expected unique original world and save slot 2')
      }
      const cv = await managedApi(
        '/api/game/content-version?packId=' + encodeURIComponent(match.packId) + '&saveSlot=' + saveSlot,
      )
      return validateOriginalSaveSnapshot({ listing, contentVersion: cv, pinned })
    }

    const initialSnapshot = await readManagedOriginalSave()
    const originalPackId = initialSnapshot.packId
    let lastConfirmedRevision = initialSnapshot.revision
    const pinnedState = {
      packId: originalPackId,
      contentHash: initialSnapshot.contentHash,
      versionId: initialSnapshot.versionId,
      contentVersion: initialSnapshot.contentVersion,
      get minRevision() { return lastConfirmedRevision },
    }

    const check = async () => {
      verifyDeployment(await json(client, server.deployPath, {}, managedOrigin), sha, server.settings?.branch)
      await checkAccount(client, session, email, undefined, managedOrigin)
      const freshAuth = await authorizeLive()
      if (freshAuth.origin !== candidateOrigin || freshAuth.tree !== tree ||
          freshAuth.stackRunId !== authorized.stackRunId) {
        throw Error('DOKI-321 candidate stack identity changed')
      }
      const snapshot = await readManagedOriginalSave(pinnedState)
      if (snapshot.revision > lastConfirmedRevision) lastConfirmedRevision = snapshot.revision
      return {
        issue: DOKI_321_ORIGINAL_PLAY.identifier,
        slot: pinnedSlot,
        saveSlot,
        tree,
        stackRunId: authorized.stackRunId,
        packHash: snapshot.packHash,
        revision: snapshot.revision,
        contentVersion: snapshot.contentVersion,
        contentHash: snapshot.contentHash,
        doctor: freshAuth.doctor,
      }
    }

    const readOriginalSaveSummary = async () => {
      await check()
      const snapshot = await readManagedOriginalSave(pinnedState)
      const { packId: _hiddenPackId, ...sanitized } = snapshot
      return sanitized
    }

    browser = await chromium.launch()
    const releaseAll = () => {
      try { account?.release() } finally { server.release() }
    }
    const rawClose = browser.close.bind(browser)
    let closed = false
    const cleanup = async () => {
      if (closed) return
      closed = true
      try { await client?.dispose() } finally { releaseAll() }
    }
    browser.close = async (...args) => {
      try { return await rawClose(...args) } finally { await cleanup() }
    }
    browser.once('disconnected', () => { void cleanup().catch(() => {}) })

    const context = await browser.newContext({
      storageState: {
        cookies: [{
          name: 'NEXT_LOCALE', value: 'zh-TW', domain: '127.0.0.1', path: '/',
          secure: false, httpOnly: false, sameSite: 'Lax', expires: -1,
        }],
        origins: [{
          origin: candidateOrigin,
          localStorage: [
            { name: 'dokiworlds:session-id', value: randomUUID().replaceAll('-', '') },
            { name: 'dokiworlds:user', value: JSON.stringify(session.user) },
          ],
        }],
      },
      locale: 'zh-TW',
      extraHTTPHeaders: { 'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8' },
      serviceWorkers: 'block',
    })

    const page = await context.newPage()
    page.setDefaultTimeout(90000)
    const { blocked, blockedCounts, recordBlock } = blockedRequests(candidateOrigin)
    const dialogues = new Set()
    const receipts = []

    await context.route('**/*', async route => {
      const req = route.request()
      const method = req.method()
      let url
      try { url = new URL(req.url()) } catch { return route.abort('blockedbyclient') }
      if (url.origin !== candidateOrigin) {
        if (['GET', 'HEAD'].includes(method) && ['image', 'media', 'font'].includes(req.resourceType())) {
          return route.continue()
        }
        if (method !== 'GET' && method !== 'HEAD') recordBlock(method, url, 'Outside candidate origin')
        return route.abort('blockedbyclient')
      }
      if (!url.pathname.startsWith('/api/')) {
        if (['GET', 'HEAD'].includes(method)) return route.continue()
        recordBlock(method, url, 'Candidate non-API write denied')
        return route.abort('blockedbyclient')
      }
      let data
      try {
        if (method === 'POST') {
          const raw = req.postData()
          data = raw ? req.postDataJSON() : undefined
        }
      } catch {
        recordBlock(method, url, 'Invalid JSON body')
        return route.abort('blockedbyclient')
      }
      if (!permittedDoki321Api(url, method, originalPackId, data, dialogues)) {
        recordBlock(method, url, 'Outside DOKI-321 original-save play scope')
        return route.abort('blockedbyclient')
      }
      try {
        if (method === 'POST' && (url.pathname.startsWith('/api/game/') || url.pathname.startsWith('/api/director/'))) {
          const pageUrl = new URL(page.url())
          const expectedPaths = ['/scripts/' + originalPackId, '/scripts/' + encodeURIComponent(originalPackId)]
          if (pageUrl.origin !== candidateOrigin || !expectedPaths.includes(pageUrl.pathname)) {
            recordBlock(method, url, 'Play mutation requires original script page')
            return route.abort('blockedbyclient')
          }
        }
        if (method === 'POST' && url.pathname === '/api/game/action') {
          await check()
          if (data.clientStateVersion !== lastConfirmedRevision) {
            recordBlock(method, url, 'Action clientStateVersion does not match confirmed save revision')
            return route.abort('blockedbyclient')
          }
        }
        const headers = {
          ...doki321CandidateHeaders(req.headers()),
          Origin: managedOrigin,
          'Sec-Fetch-Site': 'same-origin',
          Authorization: 'DokiSession ' + session.session_id,
        }
        const cookie = await loopbackCookieHeader(client, managedOrigin, url.pathname + url.search, headers)
        if (cookie) headers.Cookie = cookie
        const response = await client.fetch(managedOrigin + url.pathname + url.search, {
          method, headers, ...(data !== undefined ? { data } : {}), timeout: 60000, maxRedirects: 0,
        })
        if (response.status() >= 300 && response.status() < 400) {
          recordBlock(method, url, 'Managed backend redirect refused')
          return route.abort('blockedbyclient')
        }
        const reply = { ...response.headers() }
        delete reply['set-cookie']
        const rawBody = await response.body()
        if (method === 'POST' && url.pathname === '/api/billing/play-chat/reserve' && response.ok()) {
          const receipt = JSON.parse(rawBody.toString('utf8'))
          if (!freeDialogue(receipt, data)) {
            recordBlock(method, url, 'Unverified free play-chat receipt')
            return route.abort('blockedbyclient')
          }
          dialogues.add(receipt.chargeId)
        }
        if (method === 'POST' && url.pathname === '/api/game/action') {
          let parsed = null
          try { parsed = JSON.parse(rawBody.toString('utf8')) } catch { parsed = null }
          const nextRevision = response.ok() && parsed
            ? extractDoki321ActionRevision(parsed, data.clientStateVersion)
            : data.clientStateVersion
          if (nextRevision > lastConfirmedRevision) lastConfirmedRevision = nextRevision
          receipts.push({
            status: response.status(),
            ok: response.ok() && parsed?.resolution?.ok === true,
            actionId: data.actionId,
            targetId: data.targetId,
            beforeRevision: data.clientStateVersion,
            afterRevision: nextRevision,
            revisionAdvanced: response.ok() && parsed?.resolution?.ok === true && nextRevision > data.clientStateVersion,
          })
        }
        if (method === 'GET' && response.ok() &&
            (url.pathname === '/api/game/save' || url.pathname === '/api/game/bootstrap')) {
          try {
            const parsed = JSON.parse(rawBody.toString('utf8'))
            const rev = url.pathname === '/api/game/bootstrap' ? parsed?.save?.state?.revision : parsed?.state?.revision
            if (Number.isSafeInteger(rev) && rev > lastConfirmedRevision) lastConfirmedRevision = rev
          } catch {}
        }
        await route.fulfill({ status: response.status(), headers: reply, body: rawBody })
      } catch {
        recordBlock(method, url, 'Bridge request failed')
        await route.abort('failed').catch(() => {})
      }
    })

    return {
      slot: pinnedSlot,
      saveSlot,
      origin: candidateOrigin,
      browser,
      context,
      page,
      tree,
      title: DOKI_321_ORIGINAL_PLAY.title,
      packHash: initialSnapshot.packHash,
      contentVersion: initialSnapshot.contentVersion,
      contentHash: initialSnapshot.contentHash,
      stackRunId: authorized.stackRunId,
      check,
      readOriginalSaveSummary,
      actionReceipts: () => receipts.map(row => ({ ...row })),
      blocked,
      blockedCounts,
    }
  } catch (error) {
    if (browser) await browser.close()
    else {
      try { await client?.dispose() } finally {
        try { account?.release() } finally { server.release() }
      }
    }
    throw error
  }
}
