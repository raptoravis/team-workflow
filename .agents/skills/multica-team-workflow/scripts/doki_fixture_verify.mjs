// Verify prepared QA prerequisites through the real HTTP routes and browser.
import assert from 'node:assert/strict'
import { mkdirSync, writeFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { randomUUID } from 'node:crypto'
import { openQA } from './doki_qa.mjs'

const [repo, sha, output] = process.argv.slice(2)
if (!repo || !/^[0-9a-f]{40}$/.test(sha || '') || !output) throw Error('Usage: node doki_fixture_verify.mjs REPO SHA OUTSIDE_EVIDENCE_DIR')
const evidence = resolve(output)
mkdirSync(evidence, { recursive: true })
const report = { sha, started: new Date().toISOString(), checks: [], screenshots: [] }
const qa = await openQA(repo, randomUUID(), sha, { fixture: 'deck-preview-cache-freshness' })
async function read(path, options = {}, worker = 'A') {
  const response = await qa.fixtureApi(path, options, worker)
  assert.equal(response.status(), 200, path + ' HTTP ' + response.status() + ' ' + (await response.text()).slice(0, 250))
  return { response, body: await response.json() }
}
try {
  report.origin = qa.origin
  report.deployment = await qa.check()
  for (const worker of ['A', 'B']) {
    await read('/api/auth/me', {}, worker)
    const { response } = await read('/api/auth/me', {}, worker)
    assert.match(response.headers()['server-timing'] || '', /swr_fresh/)
    report.checks.push({ check: 'SWR positive control', worker, pid: response.headers()['x-mtw-qa-pid'], status: 'passed' })
  }
  const base = '/api/creator/packs/' + qa.fixture.creatorPack
  for (const suffix of ['deck-preview', 'generated-fields/chapters', 'ui', 'versions', 'protagonist', 'field-review']) {
    await read(base + '/' + suffix)
    const { response } = await read(base + '/' + suffix)
    assert.doesNotMatch(response.headers()['server-timing'] || '', /swr_fresh/)
    assert.match(response.headers()['cache-control'] || '', /no-store/)
    report.checks.push({ check: 'Draft bypasses SWR', path: suffix, status: 'passed' })
  }
  let { body: before } = await read(base + '/generated-fields/chapters')
  for (const title of ['Worker B chapter one', 'Worker B chapter two']) {
    const fields = structuredClone(before.fields)
    fields.chapters.chapters[0].title = title
    await read(base + '/generated-fields/chapters', { method: 'PUT', data: { baseline: before.baseline, fields } }, 'B')
    const { body: after } = await read(base + '/generated-fields/chapters')
    assert.equal(after.fields.chapters.chapters[0].title, title)
    assert.notEqual(after.baseline, before.baseline)
    before = after
  }
  report.checks.push({ check: 'Two consecutive B saves immediately visible on A', status: 'passed' })
  const { body: framework } = await read(base + '/v3-framework')
  framework.toolFramework.tools[0].futurePayoffHint = 'Prepared QA cross-worker framework update'
  const { body: saved } = await read(base + '/v3-framework', { method: 'PUT', data: {
    baseline: framework.baseline, toolFramework: framework.toolFramework, quests: framework.quests,
  } }, 'B')
  const { body: preview } = await read(base + '/deck-preview')
  assert.equal(preview.versionId, saved.versionId)
  report.checks.push({ check: 'B framework save invalidates A deck preview', status: 'passed' })
  const dsh = '/api/dsh/authoring/packs/' + qa.fixture.creatorPack
  await read(dsh + '/files', {}, 'B')
  await read(dsh + '/sync-content', { method: 'POST' }, 'B')
  report.checks.push({ check: 'Real DSH workspace and sync-content available', status: 'passed' })
  // DSH owns its source workspace. Continue from its new baseline, rather than
  // expecting a subsequent source synchronization to preserve earlier editor changes.
  const { body: synced } = await read(base + '/generated-fields/chapters')
  const postDshFields = structuredClone(synced.fields)
  postDshFields.chapters.chapters[0].title = 'Worker B chapter two'
  const { body: postDshSaved } = await read(base + '/generated-fields/chapters', { method: 'PUT', data: {
    baseline: synced.baseline, fields: postDshFields,
  } }, 'B')
  const { body: postDsh } = await read(base + '/generated-fields/chapters')
  assert.equal(postDsh.fields.chapters.chapters[0].title, 'Worker B chapter two')
  const { body: latestPreview } = await read(base + '/deck-preview')
  assert.equal(latestPreview.versionId, postDshSaved.versionId)
  report.checks.push({ check: 'Save after DSH synchronization uses the new baseline without 409', status: 'passed' })
  for (const name of ['current', 'wrong-node', 'wrong-status', 'exit', 'failure']) {
    const fixture = await qa.fixture.handover(name)
    assert(!fixture.hand.includes(fixture.bound_card))
    const path = '/api/game/action?packId=' + fixture.pack_id
    const response = await qa.fixtureApi(path, { method: 'POST', headers: { 'X-Doki-State-Mode': 'full' }, data: {
      actionId: fixture.action_id, targetId: fixture.target_id,
      clientStateVersion: fixture.state.revision, idempotencyKey: randomUUID(), input: {},
    } })
    const body = await response.json()
    assert.equal(response.status(), 200, 'Handover ' + name + ': ' + JSON.stringify(body).slice(0, 250))
    assert.equal(body.resolution.ok, name === 'current', JSON.stringify(body.resolution))
    if (name === 'current') assert.equal(body.state.quests[fixture.quest_id].status, 'completed')
    report.checks.push({ check: 'Handover matrix', case: name, status: 'passed' })
  }
  const fixture = await qa.fixture.handover('current')
  const pageErrors = []
  const httpErrors = []
  qa.page.on('pageerror', err => pageErrors.push(err.name + ': ' + err.message.slice(0, 140)))
  qa.page.on('response', response => {
    if (new URL(response.url()).origin === qa.origin && response.status() >= 400) {
      httpErrors.push({ path: new URL(response.url()).pathname, status: response.status() })
    }
  })
  const packResponse = await qa.fixtureApi('/api/game/pack?packId=' + fixture.pack_id)
  assert.equal(packResponse.status(), 200)
  const urls = new Set()
  const visit = value => {
    if (typeof value === 'string' && /^\/assets\/.*\.(png|jpe?g|webp)$/.test(value)) urls.add(value)
    else if (Array.isArray(value)) value.forEach(visit)
    else if (value && typeof value === 'object') Object.values(value).forEach(visit)
  }
  visit(await packResponse.json())
  for (const url of urls) assert.equal((await qa.context.request.get(qa.origin + url)).status(), 200, url)
  await qa.page.evaluate(async ({ origin, urls }) => {
    for (const url of urls) {
      const image = new Image()
      image.src = origin + url
      await image.decode()
      if (!image.naturalWidth || !image.naturalHeight) throw Error('Undecodable fixture image: ' + url)
    }
  }, { origin: qa.origin, urls: [...urls] })
  report.checks.push({ check: 'All fixture image URLs return HTTP 200 and decode in Chromium', assets: urls.size, status: 'passed' })
  await qa.page.goto(qa.origin + fixture.path, { waitUntil: 'domcontentloaded', timeout: 120000 })
  await qa.page.locator('[data-testid="game-shell"], [data-testid="conversation-view"], [data-testid="mobile-stage"]').first().waitFor({ state: 'visible', timeout: 45000 })
  const gameplay = join(evidence, 'handover-browser.png')
  await qa.page.screenshot({ path: gameplay, fullPage: true })
  report.screenshots.push(gameplay)
  report.gameplayText = (await qa.page.locator('body').innerText()).slice(0, 1600)
  await qa.page.goto(qa.origin + '/create/deck/' + qa.fixture.creatorPack, { waitUntil: 'domcontentloaded', timeout: 120000 })
  await qa.page.waitForTimeout(2000)
  const creator = join(evidence, 'creator-browser.png')
  await qa.page.screenshot({ path: creator, fullPage: true })
  report.screenshots.push(creator)
  report.creatorText = (await qa.page.locator('body').innerText()).slice(0, 1600)
  // The outline renders the world name, not individual chapter titles. Its
  // revision must match the last saved and independently read-back draft.
  assert.match(report.creatorText, new RegExp('(Revision|修訂|修订)\\s*' + latestPreview.revision))
  report.creatorRevision = latestPreview.revision
  report.pageErrors = pageErrors
  report.httpErrors = httpErrors
  assert.deepEqual(pageErrors, [])
  assert.deepEqual(httpErrors, [])
  report.status = 'passed'
} catch (error) {
  report.status = 'failed'
  report.error = error.message
  report.failureText = (await qa.page.locator('body').innerText().catch(() => '')).slice(0, 1800)
  await qa.page.screenshot({ path: join(evidence, 'failure.png'), fullPage: true }).catch(() => {})
  throw error
} finally {
  report.finished = new Date().toISOString()
  writeFileSync(join(evidence, 'readiness.json'), JSON.stringify(report, null, 2) + '\n')
  console.log(JSON.stringify(report))
  await qa.browser.close()
}
