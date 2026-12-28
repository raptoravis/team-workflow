// Private stdin protocol. Neither CLI output nor synthetic tokens enter the report.
import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

async function main(config) {
  const output = process.stdout.write.bind(process.stdout)
  process.stdout.write = () => true
  const { cmdPull } = await import(pathToFileURL(join(config.src, 'packages/doki-cli/src/commands.mjs')))
  const upstream = globalThis.fetch
  const events = []
  let fault = true
  globalThis.fetch = async (input, options) => {
    const url = new URL(input)
    if (url.origin !== config.origin || ![
      '/api/authoring/v1/drafts/' + config.pack + '/pull', '/api/media/oss',
    ].includes(url.pathname) || (options?.method && options.method !== 'GET')) throw Error('Outside pull fixture')
    // Inject a missing frontend proxy by using the real backend directly; never fabricate HTTP.
    const target = fault ? config.backend + url.pathname + url.search : input
    const response = await upstream(target, { ...options, redirect: 'manual', signal: AbortSignal.timeout(30000) })
    if (response.status !== 200) throw Error('Unexpected pull status')
    events.push({ route: url.pathname.endsWith('/pull') ? 'pull' : 'asset', status: response.status, injected: fault })
    return response
  }
  const flags = { dir: config.out, assets: true, json: true, token: config.token, 'api-url': config.origin, lang: 'en' }
  let refused = false
  try { await cmdPull([config.pack], flags) } catch (error) {
    refused = /Unexpected asset origin/.test(error.message)
  }
  if (!refused) throw Error('Missing proxy did not fail origin validation')
  fault = false
  await cmdPull([config.pack], flags)
  const state = JSON.parse(await readFile(join(config.out, '.doki/project.json'), 'utf8'))
  const paths = Object.values(state.remoteAssets)
  if (paths.length !== 1 || !paths[0].startsWith('assets/remote/')) throw Error('Missing asset')
  const bytes = await readFile(join(config.out, paths[0]))
  if (createHash('sha256').update(bytes).digest('hex') !== config.digest ||
      events.filter(e => e.route === 'asset').length !== 1) throw Error('Asset bytes mismatch')
  const { chromium } = createRequire(join(config.src, 'frontend/package.json'))('playwright')
  const browser = await chromium.launch()
  const errors = []
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    await context.route('**/*', route => new URL(route.request().url()).origin === config.origin
      ? route.continue() : route.abort())
    const page = await context.newPage()
    page.on('pageerror', () => errors.push('pageerror'))
    page.on('console', message => {
      if (message.type() === 'error') errors.push(
        /Failed to load resource.*status of (401|403)\b/.test(message.text()) ? 'expected-refusal' : 'console-error')
    })
    const response = await page.goto(config.origin + '/api/authoring/v1/drafts/' + config.pack + '/pull?includeAssets=true', {
      waitUntil: 'load', timeout: 90000,
    })
    // The anonymous negative path must enforce authorization; this browser holds no CLI token.
    if (![401, 403].includes(response.status())) throw Error('Anonymous draft pull was not refused')
    // Chromium reports expected HTTP refusal as a console error. Record it separately.
    const expectedRefusals = errors.filter(e => e === 'expected-refusal').length
    if (errors.some(e => e !== 'expected-refusal') || expectedRefusals > 1) throw Error('Unexpected browser error')
    output(JSON.stringify({ downloaded: 1, digest: config.digest, requests: events,
      console_errors: [], origin_refusal: refused, anonymous_status: response.status(), expected_refusal_console: expectedRefusals }) + '\n')
  } finally {
    await browser.close()
  }
}

let input = ''
for await (const chunk of process.stdin) input += chunk
main(JSON.parse(input)).catch(() => { process.exitCode = 1 })
