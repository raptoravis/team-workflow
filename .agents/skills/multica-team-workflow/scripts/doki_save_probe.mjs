// No live account. Request and UI checks both use the disposable SQLite server.
import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { openQA } from './doki_qa.mjs'

const [repo, sha, fixture] = process.argv.slice(2)
assert.ok(['offered-quests', 'full-slots'].includes(fixture))
const full = fixture === 'full-slots'
const qa = await openQA(repo, randomUUID(), sha, { fixture })
const { page, context, origin } = qa
const failures = []
const locales = []
page.on('pageerror', () => failures.push('pageerror'))
page.on('response', r => {
  if (new URL(r.url()).origin === origin && r.status() >= 400) failures.push(r.status())
})
try {
  for (const lang of ['en', 'zh-TW']) {
    const en = lang === 'en'
    await context.addCookies([{ name: 'NEXT_LOCALE', value: lang, url: origin }])
    const response = await qa.fixtureApi('/api/game/slots?allWorlds=true&currentJourney=true&contentLanguage=' + lang,
      { headers: { 'X-Doki-Content-Language': lang } })
    assert.equal(response.status(), 200)
    const listing = await response.json()
    assert.equal(listing.quota.used, 2)
    assert.equal(listing.quota.limit, listing.capacity.free)
    const slot = listing.slots.find(s => s.packId === 'mtw_journey_' + lang.slice(0, 2) && s.status === 'ready')
    assert.ok(slot)
    const path = full ? '/scripts/mtw_destination_' + lang.slice(0, 2) : '/home'
    assert.equal((await page.goto(origin + path, { timeout: 90000 })).status(), 200)
    if (full) {
      await page.getByText(en ? /Slots in use\s*·\s*2/ : /當前存檔\s*2/).first().waitFor({ timeout: 45000 })
      await page.getByText(en ? /Save slots for mtw_destination_en/ : /為進入《mtw_destination_zh》/).first().waitFor()
    } else {
      assert.ok(slot.offeredObjective?.title && slot.currentObjective === null)
      const card = page.getByTestId('home-journey')
      await card.getByText(en ? 'Quest available to accept' : '待接取任務', { exact: true }).waitFor({ timeout: 45000 })
      assert.ok((await card.innerText()).includes(slot.offeredObjective.title))
      assert.equal(await card.getByText(en ? 'Current goal' : '當前目標', { exact: true }).count(), 0)
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    }
    locales.push(lang)
  }
  if (full) {
    const cleared = await qa.ensureSaveSpace()
    assert.ok(cleared.deleted && cleared.quota.used === 1)
    const [newGame] = await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === '/api/game/new' && r.request().method() === 'POST',
        { timeout: 90000 }),
      page.goto(origin + '/scripts/mtw_destination_zh', { timeout: 90000 }),
    ])
    assert.equal(newGame.status(), 200)
    const after = await (await qa.fixtureApi('/api/game/slots?allWorlds=true&contentLanguage=zh-TW',
      { headers: { 'X-Doki-Content-Language': 'zh-TW' } })).json()
    assert.ok(after.quota.used === 2 && after.slots.some(s => s.packId === 'mtw_destination_zh' && s.status === 'ready'))
  }
  await qa.check()
  assert.deepEqual(failures, [])
  console.log(JSON.stringify({ fixture, sha, locales, passed: true, isolated: true, reopened: full }))
} finally {
  await qa.browser.close()
}
