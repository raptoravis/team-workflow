// Isolated DOKI-699 acceptance: real gameplay UI, authoritative saves, and explicit HTTP replay.
import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { mkdirSync, mkdtempSync, realpathSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { openQA } from './doki_qa.mjs'

const [repo, sha, output, ...extra] = process.argv.slice(2)
if (!repo || !/^[0-9a-f]{40}$/.test(sha || '') || extra.length) {
  throw Error('Usage: node doki_travel_verify.mjs REPO SHA [OUTSIDE_EVIDENCE_DIR]')
}
const productRoot = realpathSync(resolve(repo))
const workflowRoot = realpathSync(resolve(dirname(fileURLToPath(import.meta.url)), '../../../..'))
const inside = (root, path) => {
  const part = relative(root, path)
  return part === '' || (!isAbsolute(part) && part !== '..' && !part.startsWith('..\\') && !part.startsWith('../'))
}
const evidence = output ? resolve(output) : mkdtempSync(join(tmpdir(), 'mtw-travel-preview-'))
assert.ok(![productRoot, workflowRoot].some(root => inside(root, evidence)), 'Evidence must be outside both repositories')
mkdirSync(evidence, { recursive: true })
assert.ok(![productRoot, workflowRoot].some(root => inside(root, realpathSync(evidence))), 'Evidence must not link into a repository')

function sanitize(value) {
  return String(value)
    .replace(/https?:\/\/[^\s<>"')]+/gi, raw => {
      try { return '[origin]' + new URL(raw).pathname } catch { return '[url]' }
    })
    .replace(/(?:DokiSession|Bearer)\s+\S+/gi, '[authorization]')
    .replace(/\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/gi, '[email]')
    .replace(/((?:session[_-]?id|token|password|cookie|authorization)["']?\s*[:=]\s*["']?)[^\s,"';}]+/gi, '$1[redacted]')
    .replace(/\b[0-9a-f]{32,}\b/gi, '[identifier]')
    .slice(0, 900)
}
const names = [
  'SHA-pinned isolated two-worker deployment',
  'Fixture has nonzero paid travel and distinct room NPCs',
  'Ordinary map shows reachable and visibly locked destinations',
  'Ordinary map Escape cancels without action writes or save changes',
  'Fullscreen map parity and Escape cancellation',
  'Map close button cancels without action writes or save changes',
  'Real rejected locked POST leaves both workers unchanged',
  'UI confirms paid travel and reaches a durable unpaid checkpoint',
  'Reload restores the same paused journey without another departure',
  'UI resumes and arrives with fare/time settled once, native V3 action points unchanged, and new room/NPCs',
  'Raw HTTP replay of the UI finish does not charge again',
  'No unexpected browser, console or HTTP errors',
]
const report = {
  sha, isolated: true, fixture: 'travel-preview', evidence, started: new Date().toISOString(), passed: false,
  scope: 'Disposable synthetic-user fixture only; no shared story_zh or online-account acceptance is claimed.',
  checks: names.map(check => ({ check, status: 'not-run' })), screenshots: [],
  pageErrors: [], consoleErrors: [], httpErrors: [], requestErrors: [], expectedRejections: [], expectedCancellations: [],
  proofs: { uiInteractions: [], rawHttp: [] },
}
let qa, activeCheck
const uiWrites = []
function pass(index, details = {}) {
  Object.assign(report.checks[index], details, { status: 'passed' })
  activeCheck = undefined
}
function begin(index) { activeCheck = index }
function safePath(url) { try { return sanitize(new URL(url).pathname) } catch { return '[invalid-url]' } }
function commandFrom(request) {
  try { return request.postDataJSON() } catch { return null }
}
function gameAction(request) {
  return request.method() === 'POST' && safePath(request.url()) === '/api/game/action'
}
function actionRequest(actionId) {
  return response => gameAction(response.request()) && commandFrom(response.request())?.actionId === actionId
}
async function read(path, options = {}, worker = 'A') {
  const response = await qa.fixtureApi(path, options, worker)
  if (response.status() >= 400) report.httpErrors.push({ source: 'fixtureApi', worker, path: path.split('?')[0], status: response.status() })
  assert.equal(response.status(), 200, 'Unexpected HTTP status for ' + path.split('?')[0])
  const body = await response.json()
  return { response, body }
}
async function screenshot(name) {
  const filename = name + '.png'
  await qa.page.screenshot({ path: join(evidence, filename), fullPage: true })
  report.screenshots.push(filename)
}
async function responseOkay(response, stage) {
  assert.equal(response.status(), 200, stage + ': action HTTP status')
  const result = await response.json()
  assert.equal(result.resolution?.ok, true, stage + ': action was not accepted')
  return result
}

try {
  begin(0)
  qa = await openQA(productRoot, randomUUID(), sha, { fixture: 'travel-preview' })
  const { page, context } = qa
  page.setDefaultTimeout(20000)
  await page.setViewportSize({ width: 1440, height: 1000 })
  // No mocked routes, injected game state, forced clicks, or animation-clock overrides.
  page.on('pageerror', error => report.pageErrors.push(sanitize(error.name + ': ' + error.message)))
  page.on('console', message => {
    if (message.type() === 'error') report.consoleErrors.push(sanitize(message.text()))
  })
  context.on('response', response => {
    if (response.status() >= 400) report.httpErrors.push({ source: 'browser', path: safePath(response.url()), status: response.status() })
  })
  context.on('requestfailed', request => {
    const path = safePath(request.url()), error = request.failure()?.errorText || 'Request failed'
    // These read effects are cancelled by the product during hydration/reload.
    if (request.method() === 'GET' && error === 'net::ERR_ABORTED' &&
      ['/api/public/launch-promo', '/api/cabinet/cards', '/api/billing/me'].includes(path)) {
      report.expectedCancellations.push({ method: 'GET', path, reason: 'Product read effect cancelled' })
    } else report.requestErrors.push({ path, error: sanitize(error) })
  })
  context.on('request', request => {
    if (gameAction(request)) uiWrites.push({ command: commandFrom(request) })
  })
  assert.equal(qa.fixture.kind, 'travel-preview')
  report.deployment = await qa.check()
  assert.equal(report.deployment.sha, sha)
  assert.equal(report.deployment.workers, 2)
  assert.equal(report.deployment.ownerVerified, true)
  pass(0, { deployment: report.deployment })

  begin(1)
  const fixture = await qa.fixture.travelPreview()
  assert.equal(fixture.pack_id, 'mtw_travel_preview')
  assert.ok(fixture.fare > 0, 'Fixture must exercise a nonzero fare')
  assert.equal(fixture.daily_cost, 0, 'Native V3 canonical movement intentionally does not charge daily action points')
  report.actionPointSemantics = 'Native V3 canonical movement costs zero daily action points: points/spent must remain unchanged. Paid travel is proved by nonzero currency fare and authored time advance; no product rule is overridden.'
  for (const key of ['world_id', 'origin_id', 'destination_id', 'locked_id', 'origin_name', 'destination_name', 'locked_name', 'action_id', 'target_id', 'route_id', 'locked_action_id', 'locked_target_id', 'locked_route_id', 'currency_id', 'origin_npc_id', 'destination_npc_id', 'locked_reason']) {
    assert.equal(typeof fixture[key], 'string', 'Missing fixture metadata: ' + key)
    assert.ok(fixture[key].length > 0, 'Empty fixture metadata: ' + key)
  }
  assert.notEqual(fixture.origin_id, fixture.destination_id)
  assert.notEqual(fixture.origin_npc_id, fixture.destination_npc_id)
  assert.ok(!fixture.state.visitedRooms.includes(fixture.locked_id), 'Locked destination must not be pre-visited')
  const entry = new URL(fixture.path, qa.origin)
  assert.equal(entry.origin, qa.origin)
  assert.equal(entry.pathname, '/scripts/' + fixture.pack_id)
  assert.equal(entry.searchParams.get('saveSlot'), '1')
  assert.equal(entry.searchParams.get('resume'), '1')
  // Use the product's own per-browser opt-out; no analytics requests leave this isolated run.
  entry.searchParams.set('posthog', '0')
  report.analytics = 'Disabled with the product-supported posthog=0 query toggle; no global configuration changed.'
  const savePath = '/api/game/save?packId=' + encodeURIComponent(fixture.pack_id) + '&saveSlot=1'
  const actionPath = '/api/game/action?packId=' + encodeURIComponent(fixture.pack_id) + '&saveSlot=1'
  const { body: packBody } = await read('/api/game/pack?packId=' + encodeURIComponent(fixture.pack_id))
  const pack = packBody.pack || packBody
  assert.ok(Array.isArray(pack.entities), 'Real gameplay pack missing entities')
  const npcs = pack.entities.filter(entity => entity.kind === 'npc')
  function projection(state) {
    return {
      currentRoomId: state.currentRoomId, currency: state.currency[fixture.currency_id],
      points: state.daily.points, spent: state.daily.spent, timeSlotIndex: state.timeSlotIndex,
      npcIds: npcs.filter(npc => (state.npcLocations[npc.id] ?? npc.room_id) === state.currentRoomId).map(npc => npc.id).sort(),
    }
  }
  function assertExpected(state, stage) {
    assert.deepEqual(projection(state), fixture.expected[stage], stage + ': persisted room/resources/time/NPCs')
  }
  async function save(worker = 'A') {
    const { body } = await read(savePath, {}, worker)
    assert.equal(body.hasSave, true, 'Authoritative fixture save must exist')
    assert.equal(body.integrity, true, 'Authoritative fixture save integrity')
    assert.ok(body.state && Number.isInteger(body.state.revision), 'Authoritative save missing state')
    return body.state
  }
  async function unchangedBoth(before, stage) {
    for (const worker of ['A', 'B']) assert.deepEqual(await save(worker), before, stage + ': worker ' + worker + ' save changed')
  }
  const initial = await save()
  assertExpected(initial, 'initial')
  assert.deepEqual(initial.visitedRooms, fixture.expected.initialVisitedRooms, 'Fixture must not pre-visit the locked destination')
  assert.ok(fixture.expected.arrived.currency === fixture.expected.initial.currency - fixture.fare)
  assert.ok(fixture.expected.arrived.points === fixture.expected.initial.points - fixture.daily_cost)
  assert.ok(fixture.expected.arrived.spent === fixture.expected.initial.spent + fixture.daily_cost)
  assert.ok(fixture.expected.arrived.timeSlotIndex > fixture.expected.initial.timeSlotIndex, 'Fixture must advance time on arrival')
  assert.ok(fixture.expected.initial.npcIds.includes(fixture.origin_npc_id))
  assert.ok(!fixture.expected.initial.npcIds.includes(fixture.destination_npc_id))
  assert.ok(fixture.expected.arrived.npcIds.includes(fixture.destination_npc_id))
  assert.ok(!fixture.expected.arrived.npcIds.includes(fixture.origin_npc_id))
  pass(1, { initial: projection(initial), expectedArrival: fixture.expected.arrived, fare: fixture.fare, actionPointCost: fixture.daily_cost })

  const drawer = page.getByTestId('drawer-map')
  const map = drawer.getByTestId('journey-map')
  const details = map.getByTestId('map-place-details')
  const npc = id => page.locator(['marker-', 'roster-', 'figure-name-'].map(prefix => '[data-testid=' + JSON.stringify(prefix + id) + ']:visible').join(',')).first()
  async function openMap() {
    const rail = page.getByTestId('rail-map')
    if (await rail.isVisible()) await rail.click()
    else await page.getByRole('button', { name: /^(地圖|輿圖|世界地圖)$/ }).first().click()
    await map.waitFor({ state: 'visible' })
  }
  async function select(id, name) {
    const node = map.getByTestId('world-map-location-' + id)
    await node.waitFor({ state: 'visible' })
    assert.ok((await node.innerText()).includes(name), 'Map node must show its actual location name')
    await node.click()
    await details.getByRole('heading', { name, exact: true }).waitFor({ state: 'visible' })
  }
  async function inspectMap(mode) {
    await select(fixture.destination_id, fixture.destination_name)
    const travel = details.getByRole('button', { name: '前往' + fixture.destination_name, exact: true })
    assert.equal(await travel.isEnabled(), true, mode + ': reachable travel button')
    const values = await details.locator('dl').evaluate(element => Object.fromEntries([...element.querySelectorAll('dt')].map(dt => [dt.textContent.trim(), dt.nextElementSibling?.textContent.trim()])))
    assert.match(values['路費'] || '', new RegExp('^' + fixture.fare + '\\s+\\S'), mode + ': actual nonzero fare is visible')
    assert.ok((values['移動消耗'] || '').includes(String(fixture.daily_cost)), mode + ': action-point preview missing')
    await screenshot(mode + '-reachable')
    await select(fixture.locked_id, fixture.locked_name)
    const blocked = details.getByRole('button', { name: '前往' + fixture.locked_name, exact: true })
    assert.equal(await blocked.isDisabled(), true, mode + ': locked travel must be disabled')
    await details.getByText(fixture.locked_reason, { exact: true }).waitFor({ state: 'visible' })
    await screenshot(mode + '-locked')
    return { reachable: fixture.destination_name, locked: fixture.locked_name, reason: fixture.locked_reason, fare: values['路費'], cost: values['移動消耗'] }
  }
  async function noWrite(beforeCount, beforeState, stage) {
    // Rendering/close state is awaited first; a real save read then observes all preceding UI requests.
    assert.equal(uiWrites.length, beforeCount, stage + ': unexpected action request')
    await unchangedBoth(beforeState, stage)
    assert.equal(uiWrites.length, beforeCount, stage + ': delayed action request')
  }
  await page.goto(entry.href, { waitUntil: 'domcontentloaded', timeout: 120000 })
  await page.getByTestId('game-shell').waitFor({ state: 'visible', timeout: 45000 })
  await npc(fixture.origin_npc_id).waitFor({ state: 'visible' })
  assert.equal(await npc(fixture.destination_npc_id).count(), 0, 'Destination NPC must not appear at origin')
  assert.deepEqual(await save(), initial, 'Opening gameplay must not mutate the fixture')
  await screenshot('origin-gameplay')

  begin(2)
  const cancelCount = uiWrites.length
  await openMap()
  pass(2, { mode: 'ordinary', ...await inspectMap('ordinary') })
  begin(3)
  await select(fixture.destination_id, fixture.destination_name)
  await map.getByTestId('world-map-viewport').focus()
  await page.keyboard.press('Escape')
  await drawer.waitFor({ state: 'hidden' })
  await noWrite(cancelCount, initial, 'Ordinary Escape')
  report.proofs.uiInteractions.push({ case: 'ordinary-map-escape', actionWrites: 0, persistedStateUnchanged: true })
  pass(3, { actionWrites: 0, unchangedWorkers: ['A', 'B'] })

  begin(4)
  await openMap()
  const fullscreen = map.getByRole('button', { name: '全屏檢視地圖', exact: true })
  if (await fullscreen.count()) {
    await fullscreen.click()
    assert.equal(await map.getAttribute('role'), 'dialog')
    const parity = await inspectMap('fullscreen')
    await select(fixture.destination_id, fixture.destination_name)
    await map.getByTestId('world-map-viewport').focus()
    await page.keyboard.press('Escape')
    await fullscreen.waitFor({ state: 'visible' })
    assert.equal(await map.getAttribute('role'), null, 'Escape must exit fullscreen, not travel')
    await noWrite(cancelCount, initial, 'Fullscreen Escape')
    report.proofs.uiInteractions.push({ case: 'fullscreen-map-escape', actionWrites: 0, persistedStateUnchanged: true })
    pass(4, { available: true, ...parity, actionWrites: 0 })
  } else pass(4, { available: false, reason: 'Native map exposes no fullscreen control' })

  begin(5)
  await select(fixture.destination_id, fixture.destination_name)
  await drawer.getByTestId('system-drawer-header').getByRole('button', { name: /^關閉.+面板$/ }).click()
  await drawer.waitFor({ state: 'hidden' })
  await noWrite(cancelCount, initial, 'Map close button')
  report.proofs.uiInteractions.push({ case: 'map-close-button', actionWrites: 0, persistedStateUnchanged: true })
  pass(5, { actionWrites: 0, unchangedWorkers: ['A', 'B'] })

  begin(6)
  const rejected = {
    actionId: fixture.locked_action_id, targetId: fixture.locked_target_id,
    clientStateVersion: initial.revision, idempotencyKey: randomUUID(), input: {
      journeyStart: true, operation: { version: 1, phase: 'finish', event: {
        version: 1, kind: 'move', revision: initial.revision, route_id: fixture.locked_route_id,
      } },
    },
  }
  const locked = await read(actionPath, { method: 'POST', headers: { 'X-Doki-State-Mode': 'full' }, data: rejected }, 'B')
  // A legal canonical command must fail the actual native gate, not schema/version validation.
  assert.equal(locked.response.status(), 200, 'Locked route must return a real rules rejection, not an invalid-command HTTP error')
  assert.equal(locked.body.resolution?.ok, false)
  assert.ok(locked.body.resolution.lockedReasons?.length > 0, 'Native restriction reason must accompany rejection')
  assert.deepEqual(locked.body.state, initial, 'Rejected action response must retain the entire state')
  await unchangedBoth(initial, 'Raw locked route rejection')
  report.expectedRejections.push({ source: 'raw-http', actionId: fixture.locked_action_id, status: locked.response.status(), reasons: locked.body.resolution.lockedReasons.map(sanitize) })
  report.proofs.rawHttp.push({ case: 'locked-route-rejection', worker: 'B', unchangedWorkers: ['A', 'B'] })
  pass(6, { httpStatus: locked.response.status(), unchangedWorkers: ['A', 'B'] })

  begin(7)
  await openMap()
  await select(fixture.destination_id, fixture.destination_name)
  const [departureResponse] = await Promise.all([
    page.waitForResponse(actionRequest(fixture.action_id)),
    details.getByRole('button', { name: '前往' + fixture.destination_name, exact: true }).click(),
  ])
  await responseOkay(departureResponse, 'UI departure')
  const departureCommand = commandFrom(departureResponse.request())
  assert.equal(departureCommand.targetId, fixture.target_id)
  assert.equal(departureCommand.input?.journeyStart, true)
  assert.equal(departureCommand.input?.operation?.event?.route_id, fixture.route_id)
  const journey = page.getByTestId('durable-journey')
  await journey.waitFor({ state: 'visible' })
  // The authored checkpoint creates a durable native pause, rather than racing the animation.
  await page.locator('#journey-experience-title').waitFor({ state: 'visible' })
  const checkpoint = await save('B')
  assert.ok(checkpoint.journey, 'Confirmed UI travel must persist a journey')
  assert.equal(checkpoint.journey.phase, 'paused')
  assert.equal(checkpoint.journey.originId, fixture.origin_id)
  assert.equal(checkpoint.journey.destinationId, fixture.destination_id)
  assert.ok(checkpoint.journey.progress > 0 && checkpoint.journey.progress < 1)
  assert.equal(checkpoint.journey.checked, true)
  assertExpected(checkpoint, 'initial')
  await screenshot('ui-paid-travel-paused')
  report.proofs.uiInteractions.push({ case: 'confirm-paid-travel', actionId: fixture.action_id, canonicalRoute: true, pausedBeforeSettlement: true })
  pass(7, { phase: checkpoint.journey.phase, progress: checkpoint.journey.progress, resources: projection(checkpoint) })

  begin(8)
  const departuresBeforeReload = uiWrites.filter(row => row.command?.actionId === fixture.action_id).length
  const writesBeforeReload = uiWrites.length
  await page.reload({ waitUntil: 'domcontentloaded', timeout: 120000 })
  await journey.waitFor({ state: 'visible', timeout: 45000 })
  await page.locator('#journey-experience-title').waitFor({ state: 'visible' })
  await unchangedBoth(checkpoint, 'Reloaded paused journey')
  assert.equal(uiWrites.length, writesBeforeReload, 'Paused reload must not write an action')
  assert.equal(uiWrites.filter(row => row.command?.actionId === fixture.action_id).length, departuresBeforeReload, 'Reload must not depart again')
  await screenshot('reloaded-paused-journey')
  report.proofs.uiInteractions.push({ case: 'reload-paused-journey', actionWrites: 0, sameCheckpoint: true })
  pass(8, { phase: checkpoint.journey.phase, sameJourney: true, actionWrites: 0, unchangedWorkers: ['A', 'B'] })

  begin(9)
  const dismissId = 'action_journey_dismiss__' + fixture.world_id
  const finishId = 'action_journey_finish__' + fixture.world_id
  // This is a product UI dismissal/resumption, not a direct HTTP journey-control shortcut.
  const [dismissResponse, finishResponse] = await Promise.all([
    page.waitForResponse(actionRequest(dismissId)),
    page.waitForResponse(actionRequest(finishId)),
    journey.getByRole('button', { name: /不介入，繼續行程/, exact: false }).click(),
  ])
  await responseOkay(dismissResponse, 'UI resume')
  await responseOkay(finishResponse, 'UI finish')
  const finishCommand = commandFrom(finishResponse.request())
  assert.equal(finishCommand.input?.journeyId, checkpoint.journey.id)
  assert.equal(finishCommand.input?.progress, 1)
  await journey.waitFor({ state: 'hidden' })
  await npc(fixture.destination_npc_id).waitFor({ state: 'visible' })
  assert.equal(await npc(fixture.origin_npc_id).count(), 0, 'Origin NPC must not remain in the destination scene')
  const arrived = await save('B')
  assertExpected(arrived, 'arrived')
  assert.equal(arrived.journey, null)
  assert.equal(arrived.currency[fixture.currency_id], initial.currency[fixture.currency_id] - fixture.fare)
  assert.equal(arrived.daily.points, initial.daily.points, 'Native V3 travel must leave action points unchanged')
  assert.equal(arrived.daily.spent, initial.daily.spent, 'Native V3 travel must leave daily spent unchanged')
  assert.ok(arrived.timeSlotIndex > initial.timeSlotIndex)
  assert.equal(arrived.turn, initial.turn + 1, 'Only arrival may settle the movement turn')
  assert.equal(arrived.visitedRooms.filter(id => id === fixture.destination_id).length, 1)
  assert.ok(!arrived.visitedRooms.includes(fixture.locked_id))
  assert.equal(uiWrites.filter(row => row.command?.actionId === fixture.action_id).length, 1, 'Exactly one UI departure')
  assert.equal(uiWrites.filter(row => row.command?.actionId === dismissId).length, 1, 'Exactly one UI resume/dismiss')
  assert.equal(uiWrites.filter(row => row.command?.actionId === finishId).length, 2, 'Exactly one checkpoint finish and one arrival finish')
  await unchangedBoth(arrived, 'Arrival cross-worker agreement')
  await screenshot('arrived-gameplay')
  report.proofs.uiInteractions.push({ case: 'resume-and-arrive', resumeAction: dismissId, finishAction: finishId, fareCharged: fixture.fare, actionPointsCharged: fixture.daily_cost, npcSceneChanged: true })
  pass(9, { before: projection(initial), after: projection(arrived), movementTurns: arrived.turn - initial.turn, destinationVisits: 1 })

  begin(10)
  const replay = await read(actionPath, { method: 'POST', headers: { 'X-Doki-State-Mode': 'full' }, data: finishCommand }, 'A')
  assert.equal(replay.body.resolution?.ok, true, 'Original UI finish must replay successfully')
  // Action receipts precede read-only GET hydration (for example random-event clock metadata).
  // Compare settlement fields here, then compare both complete GET views below.
  assertExpected(replay.body.state, 'arrived')
  for (const key of ['revision', 'turn', 'journey', 'visitedRooms', 'inventory', 'appliedIdempotencyKeys']) {
    assert.deepEqual(replay.body.state[key], arrived[key], 'Replayed UI finish changed ' + key)
  }
  await unchangedBoth(arrived, 'Exact UI finish replay')
  report.proofs.rawHttp.push({ case: 'replay-ui-finish', worker: 'A', exactOriginalCommand: true, unchangedWorkers: ['A', 'B'], extraFare: 0, extraActionPoints: 0 })
  pass(10, { exactOriginalUiCommand: true, extraFare: 0, extraActionPoints: 0, unchangedWorkers: ['A', 'B'] })

  begin(11)
  report.deploymentAfter = await qa.check()
  assert.deepEqual(report.pageErrors, [], 'Unexpected uncaught page errors')
  assert.deepEqual(report.consoleErrors, [], 'Unexpected console errors')
  assert.deepEqual(report.httpErrors, [], 'Unexpected HTTP errors')
  assert.deepEqual(report.requestErrors, [], 'Unexpected failed browser requests')
  pass(11)
  report.passed = report.checks.every(check => check.status === 'passed')
  report.status = report.passed ? 'passed' : 'failed'
} catch (error) {
  report.status = 'failed'
  report.error = sanitize(error.message)
  if (activeCheck !== undefined) Object.assign(report.checks[activeCheck], { status: 'failed', error: report.error })
  if (qa) {
    try { await screenshot('failure') } catch (captureError) { report.screenshotError = sanitize(captureError.message) }
  }
  process.exitCode = 1
} finally {
  if (qa) {
    try { await qa.browser.close() }
    catch (error) {
      report.passed = false
      report.status = 'failed'
      report.releaseError = sanitize(error.message)
      process.exitCode = 1
    }
  }
  // Closing can surface a late browser error; it must not leave a green acceptance report.
  if (report.pageErrors.length || report.consoleErrors.length || report.httpErrors.length || report.requestErrors.length) {
    report.passed = false
    report.status = 'failed'
    Object.assign(report.checks[11], { status: 'failed', error: 'Unexpected runtime errors were recorded' })
    process.exitCode = 1
  }
  report.finished = new Date().toISOString()
  writeFileSync(join(evidence, 'result.json'), JSON.stringify(report, null, 2) + '\n')
  console.log(JSON.stringify(report))
}
