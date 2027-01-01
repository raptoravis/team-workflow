import test from 'node:test'
import assert from 'node:assert/strict'
import { ensureStory, openQA, testReadService } from '../scripts/doki_qa.mjs'

test('home readiness needs dice, personalized feed and starter on one read-only lease', async () => {
  const expected = ['/api/world/public-dice', '/api/home/recommendations?version=v3&limit=6',
    '/api/home/recommendations?version=v3&surface=starter']
  for (const missing of [-1, 0, 1, 2, 3]) {
    const seen = []
    const ok = await testReadService('home_discovery', 'qa', async (...args) => {
      assert.equal(args.length, 1)
      const index = seen.push(args[0]) - 1
      return { items: index === missing ? [] : [{}], surface: index === 2 && missing !== 3 ? 'starter' : 'feed' }
    })
    assert.deepEqual(seen, expected)
    assert.equal(ok, missing === -1)
  }
})

test('save readiness requires global and pack-filtered inventory on the same dedicated QA account', async () => {
  const pack = 'creator_13d69a1afb2207b2040338c460a2d401'
  for (const variant of ['ok', 'missing', 'other_pack', 'timeout']) {
    const calls = []
    const read = async (...args) => {
      assert.equal(args.length, 1)
      calls.push(args[0])
      if (calls.length === 1) return {slots: [], quota: {used:0,limit:2}, otherLanguageSaves: []}
      if (variant === 'timeout') throw Error('unavailable')
      return {slots: variant === 'missing' ? [] : [{packId: variant === 'ok' ? pack : 'foreign'}]}
    }
    const check = testReadService('save_read', 'test', read)
    if (variant === 'timeout') await assert.rejects(check)
    else assert.equal(await check, variant === 'ok')
    assert.deepEqual(calls, ['/api/game/slots?allWorlds=true&includeOtherLanguageSaves=true',
      '/api/game/slots?allWorlds=false&packId=' + pack])
  }
})

test('story probe cannot create or edit a draft, use another identity or accept mixed versions', async () => {
  const packId = 'proj_' + 'a'.repeat(16)
  const versionId = 'pv_' + '1'.repeat(32)
  const draft = {packId, title:'QA · 奪回我的週末',visibility:'private',currentVersion:{status:'draft'},ownerUserId:'qa'}
  const entry = {packId:'playtest_' + versionId,sourcePackId:packId,versionId}
  for (const key of ['ok','missing','duplicate','foreign','published','switched','content_missing','bad_slots','summary_missing']) {
    const calls = []
    async function request(...args) {
      const [path] = args
      assert.equal(args.length,1)
      assert.ok(!path.includes('/fork'))
      calls.push(path)
      switch (path) {
        case '/api/studio/projects':
          return {projects: key === 'missing' ? [] : key === 'duplicate' ? [draft,draft]
            : [{...draft,ownerUserId: key === 'foreign' ? 'someone' : 'qa'}]}
        case '/api/creator/packs/summary':
          return {packs: key === 'summary_missing' ? [] : [{...draft, versionKind:'draft', published:false}]}
        case '/api/game/owner-playtest?packId=' + packId:
          return {versionId,published:key === 'published'}
        case '/api/game/playtest-content?packId=' + entry.packId:
          return {pack: key === 'content_missing' ? null : {packId},entry}
        case '/api/game/playtest-entry?packId=' + entry.packId:
          return {...entry,versionId:key === 'switched' ? 'old' : versionId, listing:{slots:key === 'bad_slots' ? null:[]}}
        default: throw Error('unexpected request')
      }
    }
    assert.equal(await testReadService('story_load','qa',request),key === 'ok')
    if (['missing','duplicate','foreign'].includes(key)) assert.equal(calls.length,1)
  }
})

test('existing-only gameplay cannot create a second fixture if a previous fork was uncertain', async () => {
  const calls=[]
  await assert.rejects(ensureStory('zh','qa',async path => {
    calls.push(path)
    return {projects:[]}
  }, {existingOnly:true}), /Existing QA draft unavailable/)
  assert.deepEqual(calls, ['/api/studio/projects'])
})

test('readiness checking cannot mix privileges or operate with user-supplied request targets', async () => {
  const run='11111111-1234-1234-1234-123456789012'
  await assert.rejects(testReadService('/api/ops','qa',()=>assert.fail()))
  for (const opts of [{creator:true},{resumeSlot:1},{candidate:{}},{originalSaveIssue:run},{fixture:'full-slots'},
    {readProbe:'invalid'},{publishedStory:{}},{reconnect:{}},{freeStoryIssue:run},{sandboxReload:'special'}]) {
    await assert.rejects(openQA('.',run,'a'.repeat(40),{readProbe:'save_read', ...opts}), /Invalid read probe options/)
  }
})
