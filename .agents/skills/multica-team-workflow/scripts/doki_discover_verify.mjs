// Run via doki_discover_verify.py in an isolated, seeded candidate stack.
import assert from 'node:assert/strict'
import { readFile, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { releaseBindings } from './doki_discover_catalog.mjs'

const [url, evidence, mode] = process.argv.slice(2)
assert.equal(new URL(url).hostname, '127.0.0.1')
const { chromium } = createRequire(join(process.cwd(), 'package.json'))('playwright')
const managed = mode === 'managed'
const browser = await chromium.launch()

async function journey(reorder) {
  const name = reorder ? 'reordered' : 'unchanged'
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, locale: 'zh-TW',
    isMobile: true, hasTouch: true, reducedMotion: 'reduce' })
  const button = name => page.getByRole('button', { name, exact: true }).first()
  const input = page.getByRole('searchbox')
  const card = page.locator('button[data-id="fourteenth_floor"]')
  const cards = page.locator('button[data-id][data-version]')
  const report = { mode, name, fixture: 'fourteenth_floor', simulatedDistribution: managed,
    scope: 'Isolated V3 fixture acceptance only; not the DEV product release scope.',
    distributionReads: 0, newGame: false, settled: false, errors: [], passed: false }
  page.on('pageerror', err => report.errors.push(err.name))
  page.on('response', response => {
    const path = new URL(response.url()).pathname
    if (path === '/api/mobile-works') report.distributionReads++
    if (response.ok() && path === '/api/game/new') report.newGame = true
    if (response.ok() && path === '/api/game/settlement') report.settled = true
    if (response.status() >= 500) report.errors.push(path + ' ' + response.status())
  })
  const measure = async () => ({
    query: await input.inputValue(),
    count: await cards.count(),
    index: await cards.evaluateAll(rows => rows.findIndex(e => e.dataset.id === 'fourteenth_floor')),
    ...await card.evaluate(e => {
      const list = e.closest('section')
      return { offset: e.getBoundingClientRect().top - list.getBoundingClientRect().top,
        scroll: list.scrollTop, version: e.dataset.version }
    })
  })
  async function assertCardSet(stage) {
    try {
      await page.waitForFunction(() => document.querySelectorAll('button[data-id][data-version]').length === 19,
        undefined, { timeout: 15000 })
      assert.deepEqual((await cards.evaluateAll(rows => rows.map(e => e.dataset.id))).sort(),
        report.fixtures.items.map(item => item.packId).sort(), 'Discover fixture preflight: rendered card identity drift')
    } catch (error) {
      const visible = await cards.evaluateAll(rows => rows.map(e => ({ id: e.dataset.id, version: e.dataset.version })))
      throw Error(`Discover fixture/config preflight (${stage}): expected 19 V3 cards, got ${JSON.stringify(visible)}; inspect config-*.json and fixture bindings`, { cause: error })
    }
  }
  let returning = false
  try {
    const fixtures = JSON.parse(await readFile(join(evidence, 'fixtures.json'), 'utf8'))
    const response = await page.request.get(url + '/api/game/packs', {
      headers: { 'X-Doki-Content-Language': 'zh-TW' }, timeout: 15000 })
    assert.ok(response.ok(), 'Discover fixture preflight: /api/game/packs HTTP ' + response.status())
    const items = releaseBindings(await response.json(), fixtures)
    report.fixtures = fixtures
    report.bindings = items
    report.preflightPassed = true
    if (managed) {
      // Simulate only distribution order; real backend release IDs/hashes and game APIs stay intact.
      report.simulatedRoutes = ['/api/mobile-works', '/internal-worlds/hosted/catalog']
      await page.route('**/api/mobile-works?*', route => route.fulfill({ json: {
        items: returning && reorder ? [...items.slice(-5), ...items.slice(0, -5)] : items
      } }))
      await page.route('**/internal-worlds/hosted/catalog*', route => route.fulfill({ json: [] }))
    }
    await page.goto(url, { timeout: 60000 })
    await button('發現').click()
    await input.fill(fixtures.query)
    await assertCardSet('initial')
    report.covers = []
    // Covers are lazy-loaded. Visit every card before setting the measured anchor;
    // never do this on return, where scrolling would mask a restoration defect.
    for (const row of await cards.all()) {
      await row.scrollIntoViewIfNeeded()
      const handle = await row.elementHandle()
      try {
        await page.waitForFunction(element => {
          const images = [...element.querySelectorAll('img')]
          return images.length > 0 && images.every(image => image.complete)
        }, handle, { timeout: 15000 })
      } finally {
        await handle.dispose()
      }
      const cover = await row.evaluate(element => ({ id: element.dataset.id,
        images: [...element.querySelectorAll('img')].map(image => ({
          src: image.currentSrc || image.src, complete: image.complete, naturalWidth: image.naturalWidth })) }))
      report.covers.push(cover)
      assert.ok(cover.images.length > 0 && cover.images.every(image => image.complete && image.naturalWidth > 0),
        'Discover cover preflight: unloaded/broken card cover ' + JSON.stringify(cover))
    }
    assert.equal(report.covers.length, 19)
    await card.evaluate(e => {
      const list = e.closest('section')
      list.scrollTop += e.getBoundingClientRect().top - list.getBoundingClientRect().top - 248
    })
    await page.waitForTimeout(500)
    report.before = await measure()
    assert.equal(report.before.query, fixtures.query)
    assert.equal(report.before.count, 19)
    const original = fixtures.items.find(item => item.packId === 'fourteenth_floor')
    assert.deepEqual(JSON.parse(report.before.version).slice(-2), [original.releaseId, original.contentHash])
    assert.ok(report.before.scroll > 0 && Math.abs(report.before.offset - 248) <= 2)
    await page.screenshot({ path: join(evidence, name + '-before.png') })
    await card.click()
    const leave = button('返回大廳')
    const chapter = page.getByTestId('chapter-transition')
    const advance = button(/^(跳過序章|跳過演出|開始遊玩|開始遊戲|開始旅程|繼續旅程|跳過指引|跳過教學|我知道了)$/)
    const deadline = Date.now() + 90000
    while (Date.now() < deadline) {
      await page.waitForTimeout(700)
      if (await chapter.isVisible()) await chapter.click()
      else if (await advance.isVisible()) await advance.click()
      else if (await leave.isVisible()) {
        await leave.click()
        break
      } else if (await button('場景').isVisible()) await button('場景').click()
    }
    returning = true
    await button('返回平臺').click({ timeout: 15000 })
    await input.waitFor()
    await assertCardSet('returned')
    // Let the list settle. Never scroll the restored card into view before measuring.
    await page.waitForTimeout(1500)
    report.after = await measure()
    await page.screenshot({ path: join(evidence, name + '-after.png') })
    assert.ok(report.newGame && report.settled)
    assert.equal(report.distributionReads > 0, managed)
    assert.deepEqual(report.errors, [])
    assert.equal(report.after.query, fixtures.query)
    assert.equal(report.after.count, 19)
    assert.equal(report.after.version, report.before.version)
    assert.equal(report.after.index, report.before.index + (reorder ? 5 : 0))
    assert.ok(Math.abs(report.after.offset - report.before.offset) <= 2)
    if (reorder) assert.ok(report.after.scroll > report.before.scroll)
    report.passed = true
  } catch (error) {
    report.failure = error.message
    throw error
  } finally {
    if (!report.passed) await page.screenshot({ path: join(evidence, name + '-failure.png') }).catch(() => {})
    await writeFile(join(evidence, name + '.json'), JSON.stringify(report, null, 2))
    console.log(JSON.stringify(report))
    await page.close()
  }
}

try {
  await journey(false)
  if (managed) await journey(true)
} finally {
  await browser.close()
}
