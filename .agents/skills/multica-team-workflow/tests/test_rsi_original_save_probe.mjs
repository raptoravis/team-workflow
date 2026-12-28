import test from 'node:test'
import assert from 'node:assert/strict'
import { originalSaveProbe } from '../scripts/doki_original_save.mjs'

const row = {slot: 2, packTitle: '退票單上的妹妹', packId: 'creator_1234', revision: 10,
  currentObjective: '問清鼠仙討債的依據與代價', hasBackup: true}

test('probe reads only the original address and never returns save content', async () => {
  const calls = []; let checks = 0
  const api = async (path, options) => {
    calls.push(path)
    assert.deepEqual(options, {headers: {'X-Doki-Content-Language': 'zh-TW'}})
    return path.includes('/backup?') ? {recovery: {state: {secretPlot: '核對退票單指名者身分'}}} : {slots: [row]}
  }
  const result = await originalSaveProbe(api, async () => { checks++ }, 2)()
  assert.equal(checks, 2)
  assert.deepEqual(calls, ['/api/game/slots?allWorlds=true&includeOtherLanguageSaves=true&includeQuestHint=true',
    '/api/game/backup?saveSlot=2&packId=creator_1234', calls[0]])
  assert.equal(result.backupContainsBeforeText, true)
  assert.equal(result.backupStartVerified, false)
  assert.equal(result.currentAfter, true)
  assert.equal(result.readOnly, true)
  assert.equal(JSON.stringify(result).includes('secretPlot'), false)
  assert.equal(JSON.stringify(result).includes('creator_1234'), false)
})

test('wrong QA account slot, ambiguous worlds and concurrent mutations fail closed', async () => {
  assert.throws(() => originalSaveProbe(() => {}, () => {}, 1))
  for (const rows of [[], [row, row], [{...row, slot: 1}]]) {
    await assert.rejects(originalSaveProbe(async () => ({slots: rows}), async () => {}, 2)())
  }
  let n = 0
  await assert.rejects(originalSaveProbe(async path => path.includes('/backup?') ? {} :
    {slots: [{...row, revision: n++}]}, async () => {}, 2)(), /changed during read/)
})

test('expired claim stops reads before any request', async () => {
  let calls = 0
  await assert.rejects(originalSaveProbe(async () => {calls++}, async () => {throw Error('expired')}, 2)())
  assert.equal(calls, 0)
})

test('historical text is never reported as a verified starting objective', async () => {
  const historic = {...row, currentObjective: 'a later goal', journal: '核對退票單指名者身分'}
  const result = await originalSaveProbe(async path => path.includes('/backup?') ?
    {recovery: {state: {revision: 9}, journal: '核對退票單指名者身分'}} : {slots: [historic]}, async () => {}, 2)()
  assert.equal(result.currentBefore, false)
  assert.equal(result.backupContainsBeforeText, true)
  assert.equal(result.backupStartVerified, false)
  assert.equal(result.backupRevision, 9)
})
