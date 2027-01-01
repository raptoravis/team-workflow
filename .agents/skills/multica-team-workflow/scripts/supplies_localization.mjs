// Copied into the disposable frontend/tests/browser tree by isolated_qa.py.
// Only exercise the read side of the real mall and gift prompt.
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { expect, test } from '@playwright/test'

const load = path => JSON.parse(readFileSync(new URL(path, import.meta.url), 'utf8'))
const sample = load('../fixtures/commerce-accessibility-storefront.json')
const seed = load('../../../backend/app/commerce/default_config.json').tables
const ids = ['bundle_player', 'bundle_creator']
const bundles = seed.Bundle.filter(row => ids.includes(row.BundleID))
const tables = {
  ...sample.tables,
  MainTab: [...sample.tables.MainTab.filter(row => row.TabID !== 'bundles'),
    ...seed.MainTab.filter(row => row.TabID === 'bundles')],
  Banner: seed.Banner.filter(row => row.TabID === 'bundles' && ids.includes(row.TargetID)),
  Bundle: bundles,
  Item: seed.Item,
  RewardItem: seed.RewardItem.filter(row => bundles.some(b => b.RewardPackID === row.RewardPackID)),
  PaymentSKU: [...sample.tables.PaymentSKU, ...seed.PaymentSKU
    .filter(sku => bundles.some(b => b.SKUID === sku.SKUID))
    .map(sku => ({ ...sku, IsEffective: true, SaleIntent: true }))],
  Asset: [],
}
const titles = {
  en: ['Traveler Starter Bundle', 'Creator Starter Bundle'],
  'zh-CN': ['旅人启程礼', '创作启程礼'],
  'zh-TW': ['旅人啟程禮', '創作啟程禮'],
}
// The seed banners have no overrides. Also exercise a fully localized storefront
// so a catalog fallback can be distinguished from an ignored explicit translation.
const pitch = {
  en: ['3 NPC video experiences', 'Create 1 Standard and 1 Starter story'],
  'zh-CN': ['3次NPC数字人体验', '1部Standard＋1部Starter作品创作'],
  'zh-TW': ['3次NPC數字人體驗', '1部Standard＋1部Starter作品創作'],
}
const wallet = {
  currency: 'diamond', balance: 0, bonusBalance: 0, available: 0,
  dailyGift: {
    eligible: true, claimed: false, amount: 10, remaining: 0, planId: 'plus',
    businessDay: '2026-12-14', expiresAt: '2026-12-15T08:00:00Z',
    timeZone: 'America/Los_Angeles', unavailableReason: null,
  },
}

for (const [locale, names] of Object.entries(titles)) {
  const messages = load('../../messages/' + locale + '.json')
  const { commerce, dailyGift } = messages
  for (const [width, height] of [[390, 844], [1440, 900]]) {
    test('supplies-' + locale + '-' + width, async ({ page, context, baseURL }) => {
      const errors = []
      const untranslated = []
      const reads = new Set()
      const localized = { ...sample, tables: { ...tables, Banner: tables.Banner.map(row => ({
        ...row, Translations: { [locale]: { UsageText: pitch[locale][ids.indexOf(row.TargetID)] } },
      })) } }
      const data = new Map([
        ['/api/commerce/storefront', locale === 'zh-TW' ? localized : { ...sample, tables }],
        ['/api/commerce/claims', { claimedOfferIds: [], login: {}, chainNodes: {}, ownedSkus: [], inventory: {} }],
        ['/api/billing/skus', { provider: 'stripe', stripeTestMode: true }],
        ['/api/billing/me', wallet],
      ])
      await page.setViewportSize({ width, height })
      await page.addInitScript(() => {
        Object.assign(window, { __SDW_1353_PREVIEW_USER__: { id: '42', permissions: [] } })
      })
      page.on('pageerror', () => errors.push('uncaught'))
      page.on('requestfailed', request => {
        if (request.resourceType() === 'fetch' && request.failure()?.errorText !== 'net::ERR_ABORTED') errors.push('fetch failed')
      })
      page.on('console', msg => { if (msg.type() === 'error') errors.push('console') })
      page.on('response', response => { if (response.status() >= 400) errors.push(response.status()) })
      await context.route('**/*', route => {
        const req = route.request()
        const url = new URL(req.url())
        if (req.method() !== 'GET' || url.origin !== baseURL) {
          errors.push('blocked write or external request')
          return route.abort()
        }
        if (!url.pathname.startsWith('/api/')) return route.continue()
        if (!data.has(url.pathname)) {
          errors.push('unexpected API')
          return route.abort()
        }
        reads.add(url.pathname)
        return route.fulfill({ json: data.get(url.pathname) })
      })
      const entry = '/commerce-accessibility.html?locale=' + locale
      const openBundles = async () => {
        await page.goto(entry)
        await page.getByRole('button', { name: commerce.navigation.bundles, exact: true }).click()
      }
      await openBundles()
      await expect(page.locator('article[data-mall-card]')).toHaveCount(2)
      for (const [i, kind] of ['player', 'creator'].entries()) {
        const card = page.locator('[data-mall-card="banner_bundle_' + kind + '"]')
        await expect(card.getByRole('heading')).toHaveText(names[i])
        const visible = (await card.innerText()).replace(/\s+/g, ' ')
        expect(visible).toContain(commerce.diamondPermanent)
        expect(visible).toContain(i ? '400' : '150')
        if (!i) {
          expect(visible).toContain('3 ' + commerce.diamondSaveSlots)
        }
        const usage = card.locator('small:visible')
        await expect(usage).toHaveCount(1)
        const text = (await usage.innerText()).replace(/\s+/g, '')
        if (locale === 'en') {
          if (/\p{Script=Han}/u.test(text)) untranslated.push(ids[i])
        } else expect(text).toBe(pitch[locale][i].replace(/\s+/g, ''))
        const price = new Intl.NumberFormat(locale, { style: 'currency', currency: 'USD' }).format(i ? 1.99 : 0.99)
        await expect(card.locator('strong')).toContainText(price)
        const buy = card.getByRole('button', { name: commerce.buy + ' →', exact: true })
        await expect(buy).toBeEnabled()
        await buy.click({ trial: true })
      }
      expect(reads.has('/api/commerce/storefront') && reads.has('/api/commerce/claims')).toBe(true)
      if (width === 1440) await page.screenshot({ path: join(process.env.MTW_SUPPLIES_EVIDENCE, locale + '-bundles.png'), fullPage: true })
      if (locale === 'en') {
        data.set('/api/commerce/storefront', localized)
        await openBundles()
        for (const [i, kind] of ['player', 'creator'].entries()) {
          await expect(page.locator('[data-mall-card="banner_bundle_' + kind + '"] small:visible')).toHaveText(pitch.en[i])
        }
      }
      reads.clear()
      await page.goto(entry + '&mode=gift')
      const dialog = page.getByRole('dialog', { name: dailyGift.title })
      await expect(dialog).toBeVisible()
      expect(reads.has('/api/billing/me')).toBe(true)
      await expect(dialog).toContainText('10')
      const claim = dialog.getByRole('button', { name: dailyGift.claim, exact: true })
      await expect(claim).toBeEnabled()
      await claim.click({ trial: true })
      expect(await dialog.evaluate(element => {
        const box = element.getBoundingClientRect()
        return element.matches(':modal') && box.left >= 0 && box.top >= 0
          && box.right <= innerWidth && box.bottom <= innerHeight
          && Math.abs(box.x + box.width / 2 - innerWidth / 2) <= 1
          && Math.abs(box.y + box.height / 2 - innerHeight / 2) <= 1
          && element.contains(document.elementFromPoint(innerWidth / 2, innerHeight / 2))
      })).toBe(true)
      if (width === 390) await page.screenshot({ path: join(process.env.MTW_SUPPLIES_EVIDENCE, locale + '-gift.png') })
      await dialog.getByRole('button', { name: dailyGift.close, exact: true }).click()
      await expect(dialog).toHaveCount(0)
      expect(errors).toEqual([])
      console.log('MTW_UNTRANSLATED ' + JSON.stringify(untranslated))
      console.log('MTW_EVENTS ' + JSON.stringify(errors))
    })
  }
}
