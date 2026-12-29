// Load the real loopback document and chunks directly. Only the original
// browser context has QA cookies. Never forward its credentials to the frontend.
import { createHash, randomUUID } from 'node:crypto'
import { openQA, loopbackCookieHeader } from './doki_qa.mjs'

const portraitIssue = '01a2c15d-8663-7663-865a-ab804be54ab1'

export function selectDraft(projects, reviewed, owner, slot) {
  const portrait = reviewed.portrait === portraitIssue
  const named = projects.filter(p => p.title === reviewed.title)
  const drafts = named.filter(p => p.visibility === 'private' && owner &&
    String(p.ownerUserId) === String(owner) && p.currentVersion?.status === 'draft' &&
    (portrait ? named.length === 1 && slot === 1 && reviewed.slot === 1 &&
      reviewed.title === 'QA · Escape from Manhattan' && /^proj_[a-f0-9]{16}$/.test(p.packId)
      : createHash('sha256').update(p.packId).digest('hex').slice(0, 10) === reviewed.packHash))
  if (drafts.length !== 1) throw Error('Original draft identity not confirmed')
  return drafts[0]
}

// The right half of the packed video is the matte. Project its top into the
// object-contain box, not the CSS frame, which can be taller than the video.
export function portraitEvidence(sample, step, previous) {
  const {width, height, lang, frame, clip, controls, maskTop, current, loaded, documentId} = sample
  if (!['390x844','320x568'].includes(width+'x'+height) ||
      !['scene','zh','reload'].includes(step) || (step === 'scene' ? lang !== 'en' : lang !== 'zh-CN') ||
      (step !== 'scene' && (!previous || previous.width !== width ||
        (step === 'reload' && previous.documentId === documentId))) ||
      !loaded || ![width,height,frame.top,frame.width,frame.height,clip.top,clip.bottom,
        controls,maskTop,current,documentId].every(Number.isFinite) ||
      frame.width <= 0 || frame.height <= 0 || clip.bottom <= clip.top || maskTop < 0 || maskTop >= 1)
    throw Error('Original portrait evidence incomplete')
  const contentHeight = Math.min(frame.height, frame.width * 1920 / 1072)
  const top = frame.top + contentHeight * maskTop
  if (top < Math.max(clip.top, 0) - 2 || top >= clip.bottom || clip.bottom > Math.min(controls, height) + 2)
    throw Error('Portrait clipped or overlapping controls')
  return {width,height,step,lang,documentId,top,clip,controls,current}
}

function portraitChecks(page, origin, version, check) {
  const samples = new Map()
  async function capturePortrait(step) {
    const url = new URL(page.url())
    if (url.origin !== origin || url.pathname !== '/create/playtest/' + encodeURIComponent(version))
      throw Error('Unexpected portrait playtest')
    const npc = page.getByTestId('mobile-npc')
    await npc.locator('[data-stage-portrait] canvas[data-ready="true"]').waitFor({state:'visible',timeout:30000})
    const sample = await npc.evaluate(async el => {
      const root = el.querySelector('[data-stage-portrait]')
      const source = root.querySelector('video')
      const canvas = root.querySelector('canvas[data-ready="true"]')
      const footer = document.querySelector('footer[data-toast-avoid="bottom"]')
      const initial = source.currentTime
      await new Promise(resolve => setTimeout(resolve, 500))
      const mask = document.createElement('canvas')
      mask.width = 144
      mask.height = 256
      const ctx = mask.getContext('2d')
      ctx.drawImage(source,1072,0,1072,1920,0,0,144,256)
      const pixels = ctx.getImageData(0,0,144,256).data
      let first = -1
      for (let y=0; y<256; y++) {
        let count = 0
        for (let x=0; x<144; x++) if (pixels[(y*144+x)*4] >= 128) count++
        if (count >= 3) { first = y; break }
      }
      const {top,width,height} = canvas.getBoundingClientRect()
      const clip = root.getBoundingClientRect()
      // V3 applies the story language before publishing a site-wide locale.
      const lang = el.closest('[lang]')?.lang
      return {width:innerWidth, height:innerHeight, lang,
        frame:{top,width,height},clip:{top:clip.top,bottom:clip.bottom},controls:footer.getBoundingClientRect().top,
        documentId:performance.timeOrigin, maskTop:first/256, current:source.currentTime,
        loaded:source.videoWidth===2144 && source.videoHeight===1920 && source.readyState>=2 &&
          !source.paused && source.currentTime!==initial && canvas.width===1072 && canvas.height===1920 &&
          Number(getComputedStyle(canvas).opacity)>0 && el.isConnected &&
          (lang !== 'en' || el.getAttribute('aria-label')?.includes('Richard Vance'))}
    })
    const proof = portraitEvidence(sample, step, samples.get(sample.width + (step === 'reload' ? 'zh' : 'scene')))
    if (step === 'scene') samples.delete(sample.width+'zh')
    if (step !== 'reload') samples.delete(sample.width+'reload')
    samples.set(sample.width+step, proof)
    return proof
  }
  return {capturePortrait, async check() {
    await check()
    if (samples.size !== 6) throw Error('Both portrait viewport sequences required')
    return {samples:[...samples.values()]}
  }}
}

export function candidateHeaders(headers) {
  const allowed = ['accept', 'accept-language', 'x-doki-content-language', 'content-type']
  return Object.fromEntries(allowed.filter(k => headers[k]).map(k => [k, headers[k]]))
}

export function permittedApi(url, method, pack, version, data) {
  if (/%|\\|\/\//.test(url.pathname)) return false
  const ids = url.searchParams.getAll('packId')
  // The editor uses the project ID. The game uses the owner's pinned draft version.
  const game = url.pathname.startsWith('/api/game/')
  if (!version || (ids.length && (ids.length !== 1 || ids[0] !== (game ? 'playtest_' + version : pack)))) return false
  if (method === 'POST') {
    return url.pathname === '/api/game/new' && ids.length === 1 &&
      data?.confirm === false && [undefined, true].includes(data.includeBootstrap) &&
      ['undefined', 'string'].includes(typeof data.avatarId) &&
      Object.keys(data).every(key => ['confirm', 'avatarId', 'includeBootstrap'].includes(key))
  }
  if (!['HEAD', 'GET'].includes(method)) return false
  const path = url.pathname
  if (['/api/auth/me', '/api/billing/me', '/api/home', '/api/studio/invites', '/api/studio/projects',
    '/api/creator/settings', '/api/creator/missing-media', '/api/creator/packs',
    '/api/creator/packs/generations', '/api/creator/packs/summary', '/api/creator/packs/upgrade-alerts',
    '/api/game/packs', '/api/game/slots', '/api/cabinet/cards', '/api/deploy-info'].includes(path)) return true
  if (path.startsWith('/api/creator/packs/' + pack + '/')) return true
  if (/^\/api\/creator\/packs\/[\w-]+\/versions$/.test(path)) return true
  return ids.length === 1 && /^\/api\/game\/(playtest-entry|playtest-content|bootstrap|save|pack)$/.test(path)
}

export async function attachFrontend(browser, client, session, managed, candidate, pack, version, check, slot) {
  const origin = candidate.origin
  if (managed === origin || ![managed, origin].every(url => /^http:\/\/127\.0\.0\.1:\d+$/.test(url))) {
    throw Error('Separate loopback services required')
  }
  const context = await browser.newContext({
    storageState: { cookies: [], origins: [{ origin, localStorage: [
      { name: 'dokiworlds:session-id', value: randomUUID().replaceAll('-', '') },
      { name: 'dokiworlds:user', value: JSON.stringify(session.user) },
    ] }] },
    locale: 'en', serviceWorkers: 'block',
  })
  const page = await context.newPage()
  page.setDefaultTimeout(90000)
  const media = { images: 0, videos: 0, failed: 0, cors: 0, analytics: 0, journalDenied: 0 }
  page.on('console', msg => {
    if (msg.type() === 'error' && /CORS/i.test(msg.text()) && /playtest-media|static-doki/.test(msg.text())) media.cors++
  })
  page.on('response', response => {
    const url = new URL(response.url())
    if (url.origin !== origin || url.pathname !== '/ui/playtest-media' || response.request().method() !== 'GET') return
    const type = response.headers()['content-type'] || ''
    if (!response.ok()) media.failed++
    else if (type.startsWith('image/')) media.images++
    else if (type.startsWith('video/')) media.videos++
    else media.failed++
  })
  let opened = false
  const portrait = candidate.portrait === portraitIssue
  const checks = portrait && portraitChecks(page, origin, version, check)
  await context.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== origin) {
      if (req.method() === 'POST') media.analytics++
      return route.abort('blockedbyclient')
    }
    if (!url.pathname.startsWith('/api/')) {
      return ['GET', 'HEAD'].includes(req.method()) ? route.continue() : route.abort('blockedbyclient')
    }
    try {
      // The read-only bridge must not upload a playtest journal. An aborted
      // fetch looks like an AI network outage to the game and opens a modal.
      // Report the guard's own denial explicitly. Do not claim a backend save.
      if (req.method() === 'POST' && url.pathname === '/api/game/journal' &&
          url.searchParams.getAll('packId').length === 1 && url.searchParams.get('packId') === 'playtest_' + version) {
        media.journalDenied++
        return route.fulfill({ status: 403, contentType: 'application/json',
          headers: { 'Cache-Control': 'no-store', 'X-MTW-QA-Policy': 'read-only' },
          body: JSON.stringify({ detail: { code: 'mtw_qa_journal_denied' } }) })
      }
      const data = req.method() === 'POST' ? req.postDataJSON() : undefined
      if (!permittedApi(url, req.method(), pack, version, data)) return route.abort('blockedbyclient')
      if (req.method() === 'POST') {
        if (opened || new URL(page.url()).pathname !== '/create/playtest/' + encodeURIComponent(version)) return route.abort('blockedbyclient')
        opened = true
        await check()
      }
      const headers = { ...candidateHeaders(req.headers()), Origin: managed, 'Sec-Fetch-Site': 'same-origin',
        Authorization: 'DokiSession ' + session.session_id }
      const cookie = await loopbackCookieHeader(client, managed, url.pathname, headers)
      if (cookie) headers.Cookie = cookie
      const response = await client.fetch(managed + url.pathname + url.search, {
        method: req.method(), headers, data, timeout: 60000, maxRedirects: 0,
      })
      if (response.status() >= 300 && response.status() < 400) return route.abort('blockedbyclient')
      const reply = response.headers()
      delete reply['set-cookie']
      await route.fulfill({ response, headers: reply })
    } catch {
      await route.abort('failed').catch(() => {})
    }
  })
  return { origin, page, browser, title: candidate.title, slot,
    ...(portrait ? {capturePortrait: checks.capturePortrait} : {}),
    openWorks: async () => {
      await openWorks(page, origin, candidate.title)
      const card = page.locator('article').filter({has: page.locator('a[href="/create/deck/' + pack + '"]')})
      await card.waitFor({ state: 'visible', timeout: 30000 })
      return card
    },
    playOriginal: card => playOriginal(page, card, origin, pack, candidate.title, version),
    returnToEditor: () => returnToEditor(page, origin, pack, version),
    check: async () => {
      const proof = portrait ? await checks.check() : await check()
      if ((!portrait && (!media.images || !media.videos)) || media.failed || media.cors)
        throw Error('Candidate media evidence incomplete')
      return { tree: candidate.tree, ...media, ...(portrait ? proof : {}) }
    } }
}

async function clearPlaytestOverlay(page) {
  const frame = page.locator('[data-testid="conversation-frame"]:visible').first()
  const chapter = page.getByTestId('chapter-transition')
  const panel = page.locator('[data-system-panel="true"]:visible, [data-object-conversation="true"]:visible, [role="dialog"]:visible').first()
  if (await chapter.isVisible()) {
    await chapter.getByRole('button', { name: /^(Continue|繼續|继续)$/i }).click({ timeout: 5000 })
    await chapter.waitFor({ state: 'hidden', timeout: 10000 })
  } else if (await frame.isVisible()) {
    const next = frame.getByTestId('opening-arrival-continue')
    const close = frame.getByRole('button', { name: /^(Close conversation|Back to scene|End conversation|Leave conversation|關閉對話|結束對話)$/i }).first()
    if (await next.isVisible()) await next.click({ timeout: 5000 })
    else if (await close.isVisible()) await close.click({ timeout: 5000 })
    else await page.keyboard.press('Escape')
    await frame.waitFor({ state: 'hidden', timeout: 10000 })
  } else if (await panel.isVisible()) {
    // Dismiss only. Never accept a dialog, submit a form or force a click through it.
    await page.keyboard.press('Escape')
    await panel.waitFor({ state: 'hidden', timeout: 5000 })
  } else return false
  return true
}

export async function returnToEditor(page, origin, pack, version) {
  const current = new URL(page.url())
  if (current.origin !== origin || current.pathname !== '/create/playtest/' + encodeURIComponent(version) ||
      current.searchParams.getAll('packId').length !== 1 ||
      current.searchParams.get('packId') !== pack) throw Error('Not on the original playtest')
  // Scope both controls to the toolbar. A nested "details a" filter searches
  // for a second details element and cannot find the menu it is filtering.
  let step = 'desktop'
  try {
    await page.getByTestId('mobile-stage').waitFor({ state: 'hidden', timeout: 25000 })
    await page.getByTestId('world-layout').waitFor({ state: 'visible', timeout: 25000 })
    const toolbar = page.getByRole('complementary', { name: /^(Playtest|試玩|试玩)$/i })
    const menu = toolbar.locator('details')
    // The desktop portal may mount before a chapter or conversation takes focus.
    // Re-evaluate overlays while waiting for a genuinely interactive toolbar.
    for (let attempt = 0; attempt < 12; attempt++) {
      if (page.url() !== current.href) throw Error('Playtest changed')
      step = 'opening'
      if (await clearPlaytestOverlay(page)) continue
      step = 'toolbar-visible'
      if (!await menu.isVisible() || !await toolbar.evaluate(el => {
        const style = getComputedStyle(el)
        return style.pointerEvents !== 'none' && Number(style.opacity) > 0
      })) {
        await page.waitForTimeout(400)
        continue
      }
      step = 'toolbar-toggle'
      if (!await menu.evaluate(el => el.open)) {
        const summary = menu.locator('summary')
        await summary.press('Enter', { timeout: 5000 })
      }
      if (await menu.evaluate(el => el.open)) break
    }
    if (!await menu.evaluate(el => el.open, undefined, { timeout: 3000 })) throw Error('Toolbar did not open')
    step = 'return-link'
    const path = '/create/deck/' + encodeURIComponent(pack)
    const back = menu.getByRole('link', { name: /^(Back to editor|返回編輯器|回到編輯器|返回编辑器)$/i })
    await back.waitFor({ state: 'visible', timeout: 15000 })
    const href = new URL(await back.getAttribute('href'), origin)
    if (page.url() !== current.href || href.origin !== origin || href.pathname !== path ||
        href.username || href.password || href.search || href.hash) throw Error('Editor target mismatch')
    // A cold editor route may compile for longer than the click's actionability
    // deadline. Observe the one real click separately from the navigation it starts.
    step = 'editor-activation'
    const committed = page.waitForURL(url => url.origin === origin && url.pathname === path,
      { waitUntil: 'commit', timeout: 150000 })
    await Promise.all([
      committed,
      back.click({ noWaitAfter: true, timeout: 20000 }).then(() => { step = 'editor-navigation' }),
    ])
    step = 'editor-ready'
    const editor = page.getByRole('navigation', { name: /^(Workbench modules|工作台模块|工作臺模組)$/i }).filter({
      has: page.getByRole('button', { name: /^(Story|故事)$/i }),
    })
    await editor.first().waitFor({ state: 'visible', timeout: 60000 })
    const loaded = new URL(page.url())
    if (loaded.origin !== origin || loaded.pathname !== path) throw Error('Editor changed')
    return true
  } catch {
    throw Error('Candidate return failed: ' + step)
  }
}

export async function playOriginal(page, card, origin, pack, title, version) {
  // Newer works cards use a button and onPlay, older builds used a link.
  // Pick a single control in the fingerprint-matched card. Never replay a click.
  const button = card.getByRole('button', { name: 'Play ' + title, exact: true })
  const link = card.locator('a[href^="/create/playtest/"]')
  const control = await button.count() === 1 ? button : link
  if (await control.count() !== 1) throw Error('Original draft play control missing or ambiguous')
  await control.click({ timeout: 30000 })
  await page.waitForURL(url => url.origin === origin && url.pathname === '/create/playtest/' + encodeURIComponent(version) &&
    url.searchParams.getAll('packId').length === 1 && url.searchParams.get('packId') === pack,
  { waitUntil: 'domcontentloaded', timeout: 120000 })
}

export async function openCandidateQA(issue, run, stateDir) {
  return openQA(undefined, run, undefined, { candidate: { issue, stateDir } })
}

export async function openWorks(page, origin, title) {
  // A cold Next compilation can outlive the default navigation deadline.
  // Replay only a safe document GET, never a playtest creation or editor write.
  const url = origin + '/create/works'
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 120000 })
      if (!response?.ok() || new URL(page.url()).origin !== origin) throw Error('Candidate works document unavailable')
      break
    } catch (error) {
      if (attempt || error.name !== 'TimeoutError') throw Error('Candidate works document failed')
    }
  }
  const card = page.getByText(title, { exact: true })
  await card.first().waitFor({ state: 'visible', timeout: 60000 }).catch(() => {
    throw Error('Candidate works document loaded but original draft not visible')
  })
}
