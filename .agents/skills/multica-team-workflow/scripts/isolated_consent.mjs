// Replay actual isolated TestClient responses through the unmodified operation UI.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { build, preview } from 'vite'
import { chromium, expect } from '@playwright/test'

const config = {
  root: resolve('mtw-consent'), configFile: false, envFile: false, publicDir: false,
  resolve: { alias: { '@': resolve('src') }, dedupe: ['react', 'react-dom'] },
  define: { 'process.env': '{}' }, logLevel: 'error',
  build: { minify: false, reportCompressedSize: false },
  preview: { host: '127.0.0.1', port: 0 },
}
await build(config)
const server = await preview(config)
try {
  const origin = new URL(server.resolvedUrls.local[0]).origin
  const browser = await chromium.launch({headless: true})
  try {
    const errors = [], unexpected = []
    for (const decision of ['refuse', 'agree']) {
      const data = JSON.parse(readFileSync(resolve(config.root, decision + '.json'), 'utf8'))
      const context = await browser.newContext({serviceWorkers:'block'})
      const page = await context.newPage()
      page.on('pageerror', e => errors.push(e.name))
      page.on('console', e => { if (e.type() === 'error') errors.push('console') })
      page.on('response', res => { if (res.status() >= 400) unexpected.push(res.status()) })
      let asked = 0, refreshed = 0
      await context.route('**/*', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.origin === origin) {
          const path = url.pathname, q = url.searchParams
          if (request.method() === 'GET' && !path.startsWith('/api/')) return route.continue()
          if (request.method() === 'GET' && path === '/api/game/operation-view' &&
              q.get('actionId') === data.aid && q.get('targetId') === data.npc) {
            const view = asked ? data.refreshed : data.initial
            if (q.get('stateRevision') === String(view.stateRevision)) {
              if (asked) refreshed++
              return route.fulfill({json:view})
            }
          }
          if (!asked && request.method() === 'POST' && path === '/api/game/interaction-consent') {
            const body = request.postDataJSON()
            if (body.actionId === data.aid && body.targetId === data.npc && body.requestId &&
                body.stateRevision === data.before.revision && q.get('packId') === data.pack.packId) {
              asked++
              return route.fulfill({json:data.result})
            }
          }
          if (request.method() === 'GET' && path.endsWith('/step-presentations'))
            return route.fulfill({json:{apps:[],selected:null}})
        }
        unexpected.push(url.pathname)
        return route.abort()
      })
      await page.goto(origin + '/index.html?' + decision)
      const ask = page.getByRole('button',{name:'Ask permission'})
      const confirm = page.getByRole('button',{name:'Confirm',exact:true})
      if (decision === 'agree') {
        await expect(ask).toBeEnabled()
        await ask.click()
        await expect.poll(() => refreshed).toBeGreaterThan(0)
        await page.getByRole('button',{name:/Material/}).click({timeout:5000})
        await expect(confirm).toBeEnabled()
      } else {
        // A relationship below the prerequisite is already disabled by operation-view.
        // The HTTP test separately submits it to prove the server also refuses.
        expect(data.initial.action.universal.preparable).toBe(false)
        expect(data.result.decision.decision).toBe('refuse')
        await expect(ask).toBeDisabled()
        await expect(page.getByText(data.initial.action.lockedReasons[0],{exact:false})).toBeVisible()
        await expect(confirm).toHaveCount(0)
      }
      await expect(page.getByTestId('commands')).toHaveText('[]')
      await page.screenshot({path:resolve(process.argv[2],decision + '.png')})
      if (decision === 'agree') {
        await confirm.click()
        await expect(page.getByTestId('commands')).not.toHaveText('[]')
        const commands = JSON.parse(await page.getByTestId('commands').textContent())
        expect(commands).toHaveLength(1)
        expect(commands[0]).toMatchObject({phase:'finish',event:{kind:'item',item_id:'item_b2',revision:data.after.revision}})
      }
      expect(asked).toBe(decision === 'agree' ? 1 : 0)
      await context.close()
    }
    expect(errors).toEqual([])
    expect(unexpected).toEqual([])
    console.log(JSON.stringify({surface:'OperationWindow',transport:'isolated_http_replay',
      agree:'confirmed',refuse:'blocked',console_errors:errors,unexpected_http:unexpected}))
  } finally {
    await browser.close()
  }
} finally {
  await server.close()
}
