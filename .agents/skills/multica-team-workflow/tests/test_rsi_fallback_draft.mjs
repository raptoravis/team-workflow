import assert from 'node:assert/strict'
import test from 'node:test'
import { ensureFallbackDraft } from '../scripts/doki_qa.mjs'

const packId = 'proj_0123456789abcdef'
const owner = 'qa-owner'
const route = '/api/creator/packs/' + packId

function draftApi(scenario, { writable = true, loseResponse = false, dropWrite = false } = {}) {
  const title = 'QA DOKI-343 ' + scenario + ' · The Rescue Window'
  const base = { id: 'original_tool' }
  let tools = [base]
  const writes = []
  const api = async (path, options) => {
    if (path === '/api/studio/projects') {
      return { projects: [{ packId, title, visibility: 'private', ownerUserId: owner,
        currentVersion: { status: 'draft' } }] }
    }
    if (path === '/api/creator/packs/summary') {
      return { packs: [{ packId, title, versionKind: 'draft', published: false }] }
    }
    if (path === route + '/deck-preview') {
      return { packId, visibility: 'private', published: false, canEdit: writable,
        versionKind: 'draft', actionRulesVersion: 3, manifest: { language: 'en', tools } }
    }
    assert.equal(path, route + '/v3-framework')
    if (!options) return { editable: true, actionRulesVersion: 3, baseline: { revision: 1 }, toolFramework: { tools } }
    assert.equal(options.method, 'PUT')
    assert.deepEqual(options.data.baseline, { revision: 1 })
    assert.deepEqual(options.data.toolFramework.tools[0], base)
    writes.push(options.data.toolFramework.tools[1])
    if (!dropWrite) tools = JSON.parse(JSON.stringify(options.data.toolFramework.tools))
    if (loseResponse) throw Error('response lost')
  }
  return { api, writes }
}

test('only dedicated English draft receives each fixture and a confirmed write is reused', async () => {
  const scenarios = ['explicit', 'derived', 'quoted', 'name', 'period', 'exclamation', 'ellipsis']
  const tools = []
  for (const scenario of scenarios) {
    const { api, writes } = draftApi(scenario, { loseResponse: true })
    const result = await ensureFallbackDraft(scenario, owner, api, async () => {})
    assert.deepEqual(await ensureFallbackDraft(scenario, owner, api, async () => {}), result)
    assert.equal(writes.length, 1)
    const [tool] = writes
    assert.equal(tool.id, result.toolId)
    assert.equal(tool.isFallback, true)
    assert.equal(tool.revealBeat, result.revealBeat)
    assert.deepEqual(tool.successAtoms, [{ kind: 'fact.set', target: result.flag, value: true }])
    tools.push(tool)
  }
  const [explicit, derived, quoted, name, period, exclamation, ellipsis] = tools
  assert.equal(explicit.fallbackText.length, 160)
  assert.equal(derived.fallbackText, undefined)
  assert.equal(derived.label, explicit.fallbackText)
  assert.ok(quoted.fallbackText.length > 160)
  assert.match(quoted.fallbackText, /"[^"]+\. [^"]+"/)
  assert.equal(name.shortLabel, undefined)
  assert.match(name.label, /老秦/)
  assert.equal(period.fallbackText, explicit.fallbackText + '.')
  assert.equal(exclamation.fallbackText, explicit.fallbackText + '!')
  assert.equal(ellipsis.fallbackText, explicit.fallbackText + '...')
})

test('refuses unsafe previews and does not retry unconfirmed writes', async () => {
  const denied = draftApi('explicit', { writable: false })
  await assert.rejects(ensureFallbackDraft('explicit', owner, denied.api, async () => {}), /Unsafe/)
  assert.equal(denied.writes.length, 0)
  const lost = draftApi('explicit', { dropWrite: true })
  await assert.rejects(ensureFallbackDraft('explicit', owner, lost.api, async () => {}), /missing after save/)
  assert.equal(lost.writes.length, 1)
})
