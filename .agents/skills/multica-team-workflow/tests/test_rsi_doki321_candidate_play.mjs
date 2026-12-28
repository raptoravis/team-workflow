import assert from 'node:assert/strict'
import test from 'node:test'
import {
  DOKI_321_ORIGINAL_PLAY,
  doki321CandidateHeaders,
  extractDoki321ActionRevision,
  openDoki321CandidatePlay,
  permittedDoki321Api,
  validateOriginalSaveSnapshot,
} from '../scripts/doki_qa.mjs'

const PACK = 'creator_original_sister_1234'
const OTHER_PACK = 'creator_other_world_9999'
const VALID_RUN = '01a2bd54-5212-70ad-a67b-579185c61a32'
const VALID_SHA = 'd'.repeat(40)
const ORIGIN = 'http://127.0.0.1:15180'

test('DOKI-321 original-save play constants are frozen and bound to exact identifiers', () => {
  assert.equal(Object.isFrozen(DOKI_321_ORIGINAL_PLAY), true)
  assert.deepEqual(DOKI_321_ORIGINAL_PLAY, {
    issue: '01a2bbdd-69fb-7701-a431-fc5adbc60525',
    identifier: 'DOKI-321',
    slot: 2,
    saveSlot: 2,
    title: '退票單上的妹妹',
    baseSha: '07aab06e836486a7c588051617b9f89eb364da0b',
    tree: 'ec7402d51601924fd755185388606af52171b6c8',
  })
})

test('doki321CandidateHeaders strips credentials and forwards only safe business headers', () => {
  const filtered = doki321CandidateHeaders({
    Accept: 'application/json',
    'Accept-Language': 'zh-TW',
    'X-Doki-Content-Language': 'zh-TW',
    'Content-Type': 'application/json',
    'X-Doki-State-Mode': 'patch-v2',
    'X-Doki-Ambient-Npc-Actions': '1',
    Authorization: 'DokiSession leaked',
    Cookie: '__Secure-dokiworlds_session=leaked',
    'X-Guest-Key': 'guest-leaked',
    'X-Card-Confirmation': 'paid',
    'X-Doki-Debug-Action-Failure': '1',
  })
  assert.deepEqual(filtered, {
    accept: 'application/json',
    'accept-language': 'zh-TW',
    'x-doki-content-language': 'zh-TW',
    'content-type': 'application/json',
    'x-doki-state-mode': 'patch-v2',
    'x-doki-ambient-npc-actions': '1',
  })
})

test('permittedDoki321Api allows exact original-save reads and actions and blocks unsafe mutations', () => {
  const u = path => new URL(ORIGIN + path)
  const dialogues = new Set(['ch_' + 'a'.repeat(24)])

  // Allowed read-only endpoints.
  for (const path of [
    '/api/auth/me',
    '/api/home',
    '/api/home?avatarId=av_1',
    '/api/billing/me?includeCatalog=false',
    '/api/settlements/me',
    '/api/game/slots?allWorlds=true&currentJourney=true',
    `/api/game/slots?allWorlds=false&packId=${PACK}&saveSlot=2`,
    `/api/game/bootstrap?packId=${PACK}&saveSlot=2`,
    `/api/game/save?packId=${PACK}&saveSlot=2`,
    `/api/game/pack?packId=${PACK}`,
    `/api/game/content-version?packId=${PACK}&saveSlot=2`,
    `/api/game/operation-view?packId=${PACK}&saveSlot=2&targetId=npc_1&stateRevision=1`,
    `/api/game/ordinary-content?packId=${PACK}&saveSlot=2&targetId=npc_1&stateRevision=1`,
    '/api/plaza/covers/ver_123',
    '/api/home/avatars/av_1/soul-portrait',
  ]) {
    assert.equal(permittedDoki321Api(u(path), 'GET', PACK, undefined, dialogues), true, path)
  }

  // Allowed POST /api/game/action strictly bound to original pack & saveSlot 2.
  const validAction = {
    actionId: 'action_ask_debt',
    targetId: 'npc_mouse_immortal',
    clientStateVersion: 1,
    idempotencyKey: 'turn-1-uuid',
    input: {},
    capability: 'social',
  }
  assert.equal(
    permittedDoki321Api(u(`/api/game/action?packId=${PACK}&saveSlot=2`), 'POST', PACK, validAction, dialogues),
    true,
  )
  assert.equal(
    permittedDoki321Api(
      u(`/api/game/action?packId=${PACK}&saveSlot=2`),
      'POST',
      PACK,
      { ...validAction, input: null },
      dialogues,
    ),
    true,
  )

  // Allowed POST /api/game/journal and normal gameplay auxiliary POSTs strictly bound to pack & saveSlot 2.
  assert.equal(
    permittedDoki321Api(
      u(`/api/game/journal?packId=${PACK}&saveSlot=2`),
      'POST',
      PACK,
      { journal: { sessionId: 's1', entries: {} }, stateRevision: 2, expectedJournalVersion: 1 },
      dialogues,
    ),
    true,
  )
  for (const path of [
    `/api/game/scene-agent?packId=${PACK}&saveSlot=2`,
    `/api/game/quest-agent?packId=${PACK}&saveSlot=2`,
    `/api/game/chapter-openings?packId=${PACK}&saveSlot=2`,
    `/api/game/scene-object/narration?packId=${PACK}&saveSlot=2`,
    `/api/game/random-events/dismiss?packId=${PACK}&saveSlot=2`,
    `/api/director/warm?packId=${PACK}&saveSlot=2`,
    `/api/director/turn/stream?packId=${PACK}&saveSlot=2`,
    `/api/director/settle?packId=${PACK}&saveSlot=2`,
  ]) {
    assert.equal(permittedDoki321Api(u(path), 'POST', PACK, { stateRevision: 1 }, dialogues), true, path)
  }

  // Allowed zero-cost play-chat billing protocol for original pack only.
  assert.equal(
    permittedDoki321Api(u(`/api/billing/play-chat/quote?packId=${PACK}`), 'POST', PACK, undefined, dialogues),
    true,
  )
  assert.equal(
    permittedDoki321Api(
      u('/api/billing/play-chat/reserve'),
      'POST',
      PACK,
      { packId: PACK, amountMax: 0, paidConfirmed: false, feeSource: 'free' },
      dialogues,
    ),
    true,
  )
  assert.equal(
    permittedDoki321Api(u(`/api/billing/charges/${'ch_' + 'a'.repeat(24)}/settle`), 'POST', PACK, {}, dialogues),
    true,
  )

  // Forbidden paths, methods, slots, packs, paid billing, auth proxies, creator writes, and traversals.
  const denied = [
    ['GET', `/api/game/save?packId=${OTHER_PACK}&saveSlot=2`, undefined],
    ['GET', `/api/game/save?packId=${PACK}&saveSlot=1`, undefined],
    ['GET', `/api/game/save?packId=${PACK}&packId=${OTHER_PACK}&saveSlot=2`, undefined],
    ['GET', '/api/auth/tokens', undefined],
    ['GET', '/api/creator/packs/summary', undefined],
    ['GET', '/api/studio/projects', undefined],
    ['GET', '/api/ops/world-action-presentations', undefined],
    ['GET', `/api/game/content-version/stream?packId=${PACK}&saveSlot=2`, undefined],
    ['GET', '/api/game/%61ction', undefined],
    ['GET', '/api//home', undefined],
    ['DELETE', `/api/game/save?packId=${PACK}&saveSlot=2`, { confirm: true }],
    ['POST', `/api/game/recover?packId=${PACK}&saveSlot=2`, {}],
    ['POST', `/api/game/new?packId=${PACK}&saveSlot=2`, { confirm: false }],
    ['POST', `/api/game/import-guest?packId=${PACK}`, { confirm: true }],
    ['POST', `/api/game/action?packId=${PACK}`, validAction],
    ['POST', `/api/game/action?packId=${PACK}&saveSlot=1`, validAction],
    ['POST', `/api/game/action?packId=${OTHER_PACK}&saveSlot=2`, validAction],
    ['POST', `/api/game/action?packId=${PACK}&saveSlot=2`, { ...validAction, actionId: 'action_system_debug_console_framework' }],
    ['POST', `/api/game/action?packId=${PACK}&saveSlot=2`, { ...validAction, clientStateVersion: -1 }],
    ['POST', `/api/game/action?packId=${PACK}&saveSlot=2`, { ...validAction, input: 'bad' }],
    ['POST', `/api/game/action?packId=${PACK}&saveSlot=2`, { ...validAction, unexpected: true }],
    ['POST', `/api/director/turn/stream?packId=${PACK}`, { stateRevision: 1 }],
    ['POST', `/api/director/turn/stream?packId=${PACK}&saveSlot=1`, { stateRevision: 1 }],
    ['POST', '/api/auth/email/send-code', { email: 'a@b.c' }],
    ['POST', '/api/auth/cli/device/approve', { userCode: 'DK-123456' }],
    ['POST', '/api/creator/packs/stream', { durationTier: 'short' }],
    ['PUT', `/api/creator/packs/${PACK}/v3-framework`, {}],
    ['POST', '/api/billing/play-chat/reserve', { packId: PACK, amountMax: 10, paidConfirmed: false, feeSource: 'free' }],
    ['POST', '/api/billing/play-chat/reserve', { packId: PACK, amountMax: 0, paidConfirmed: true, feeSource: 'free' }],
    ['POST', '/api/billing/play-chat/reserve', { packId: OTHER_PACK, amountMax: 0, paidConfirmed: false, feeSource: 'free' }],
    ['POST', '/api/billing/quotes', { capability: 'play.chat', amountMax: 0 }],
    ['POST', '/api/billing/charges', { quoteId: 'qt_1', amount: 0 }],
    ['POST', `/api/billing/charges/${'ch_' + 'b'.repeat(24)}/settle`, {}],
    ['POST', '/api/billing/live-chat/reserve', { expectedFree: true }],
    ['POST', '/api/billing/subscriptions/free/claim', {}],
  ]
  for (const [method, path, body] of denied) {
    assert.equal(permittedDoki321Api(u(path), method, PACK, body, dialogues), false, `${method} ${path}`)
  }

  // Playtest/lab pack IDs are never valid original published works.
  assert.equal(permittedDoki321Api(u('/api/home'), 'GET', 'playtest_abc', undefined, dialogues), false)
  assert.equal(permittedDoki321Api(u('/api/home'), 'GET', 'lab_abc', undefined, dialogues), false)
})

test('validateOriginalSaveSnapshot and extractDoki321ActionRevision enforce identity, content version, and monotonic revision', () => {
  const row = {
    slot: 2,
    packId: PACK,
    packTitle: '退票單上的妹妹',
    status: 'ready',
    revision: 1,
    contentVersion: '1.2.3',
    hasBackup: true,
    currentObjective: '問清鼠仙討債的依據與代價',
    currentObjectiveDetail: '詢問鼠仙',
    chapterTitle: '指名退票單',
    roomName: '月臺候車區',
  }
  const cv = { contentHash: 'a'.repeat(64), versionId: 'pv_orig_1' }
  const snap = validateOriginalSaveSnapshot({ listing: { slots: [row] }, contentVersion: cv })
  assert.equal(snap.packId, PACK)
  assert.equal(snap.revision, 1)
  assert.equal(snap.contentHash, cv.contentHash)
  assert.equal(snap.versionId, cv.versionId)

  const pinned = {
    packId: snap.packId,
    contentHash: snap.contentHash,
    versionId: snap.versionId,
    contentVersion: snap.contentVersion,
    minRevision: 1,
  }
  const advanced = validateOriginalSaveSnapshot({
    listing: { slots: [{ ...row, revision: 2, currentObjective: '新目標' }] },
    contentVersion: cv,
    pinned,
  })
  assert.equal(advanced.revision, 2)

  // Reject content version drift, pack drift, missing/duplicate save, or revision regression.
  assert.throws(() => validateOriginalSaveSnapshot({
    listing: { slots: [row] },
    contentVersion: { ...cv, contentHash: 'b'.repeat(64) },
    pinned,
  }), /content version changed/)
  assert.throws(() => validateOriginalSaveSnapshot({
    listing: { slots: [{ ...row, revision: 0 }] },
    contentVersion: cv,
    pinned: { ...pinned, minRevision: 1 },
  }), /revision regressed/)
  assert.throws(() => validateOriginalSaveSnapshot({
    listing: { slots: [row, row] },
    contentVersion: cv,
  }), /unique original world/)
  assert.throws(() => validateOriginalSaveSnapshot({
    listing: { slots: [{ ...row, packId: 'playtest_123' }] },
    contentVersion: cv,
  }), /not in a ready playable state/)

  // Revision extraction supports full and patch-v2 responses and rejects regressions.
  assert.equal(extractDoki321ActionRevision({ state: { revision: 2 }, resolution: { ok: true } }, 1), 2)
  assert.equal(extractDoki321ActionRevision({
    stateMode: 'patch-v2',
    resolution: { ok: true, patch: [{ path: '/revision', before: 1, after: 2 }] },
  }, 1), 2)
  assert.equal(extractDoki321ActionRevision({ resolution: { ok: false, patch: [] } }, 1), 1)
  assert.throws(() => extractDoki321ActionRevision({ state: { revision: 0 } }, 1), /regression/)
})

test('openDoki321CandidatePlay fails closed on overrides, invalid arguments, and env overrides', async () => {
  await assert.rejects(
    openDoki321CandidatePlay('.', VALID_RUN, VALID_SHA, 'C:/tmp/state', { slot: 1 }),
    /does not accept custom targets/,
  )
  await assert.rejects(
    openDoki321CandidatePlay('.', 'not-a-uuid', VALID_SHA, 'C:/tmp/state'),
    /Invalid QA Run UUID/,
  )
  await assert.rejects(
    openDoki321CandidatePlay('.', VALID_RUN, 'not-a-sha', 'C:/tmp/state'),
    /Invalid QA deployment SHA/,
  )
  await assert.rejects(
    openDoki321CandidatePlay('.', VALID_RUN, VALID_SHA, '   '),
    /stateDir required/,
  )
  const prevOrigin = process.env.MTW_DOKI_QA_ORIGIN
  const prevDir = process.env.MTW_DOKI_LOCAL_SERVER_DIR
  try {
    process.env.MTW_DOKI_QA_ORIGIN = 'http://127.0.0.1:9999'
    await assert.rejects(
      openDoki321CandidatePlay('.', VALID_RUN, VALID_SHA, 'C:/tmp/state'),
      /default managed local server/,
    )
    delete process.env.MTW_DOKI_QA_ORIGIN
    process.env.MTW_DOKI_LOCAL_SERVER_DIR = '/tmp/override'
    await assert.rejects(
      openDoki321CandidatePlay('.', VALID_RUN, VALID_SHA, 'C:/tmp/state'),
      /default managed local server/,
    )
  } finally {
    if (prevOrigin === undefined) delete process.env.MTW_DOKI_QA_ORIGIN
    else process.env.MTW_DOKI_QA_ORIGIN = prevOrigin
    if (prevDir === undefined) delete process.env.MTW_DOKI_LOCAL_SERVER_DIR
    else process.env.MTW_DOKI_LOCAL_SERVER_DIR = prevDir
  }
})
