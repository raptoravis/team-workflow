import assert from 'node:assert/strict'
import test from 'node:test'
import { ensureFallbackDraft } from '../scripts/doki_qa.mjs'

const packId = 'proj_0123456789abcdef'
const path = '/api/creator/packs/' + packId
const title = 'QA DOKI-343 explicit \u00b7 The Rescue Window'
const owner = 'qa-owner'

function compactPreviewApi({ language = 'en', detailVersion = 'draft-1' } = {}) {
  const draft = { packId, visibility: 'private', published: false, canEdit: true, versionKind: 'draft' }
  let tools = [{ id: 'original' }]
  const writes = []
  const api = async (route, options) => {
    switch (route) {
      case '/api/studio/projects':
        return { projects: [{ ...draft, title, ownerUserId: owner, currentVersion: { status: 'draft' } }] }
      case '/api/creator/packs/summary':
        return { packs: [{ ...draft, title }] }
      case path + '/deck-preview':
        return { ...draft, versionId: 'draft-1', actionRulesVersion: 3,
          manifest: { actionRulesVersion: 3, tools } }
      case path:
        return { ...draft, versionId: detailVersion, manifest: { language } }
      case path + '/v3-framework':
        if (!options) return { editable: true, actionRulesVersion: 3, baseline: {}, toolFramework: { tools } }
        assert.equal(options.method, 'PUT')
        tools = options.data.toolFramework.tools
        writes.push(tools)
        return
      default:
        assert.fail('Unexpected API path ' + route)
    }
  }
  return { api, writes }
}

test('compact preview uses full draft language and confirms the saved fallback tool', async () => {
  const { api, writes } = compactPreviewApi()
  const result = await ensureFallbackDraft('explicit', owner, api, async () => {})
  assert.equal(writes.length, 1)
  const [original, fallback] = writes[0]
  assert.equal(original.id, 'original')
  assert.equal(fallback.id, result.toolId)
  assert.equal(fallback.revealBeat, result.revealBeat)
})

test('compact preview rejects a non-English or mismatched draft before saving', async () => {
  for (const detail of [{ language: 'zh-TW' }, { detailVersion: 'draft-2' }]) {
    const { api, writes } = compactPreviewApi(detail)
    await assert.rejects(ensureFallbackDraft('explicit', owner, api, async () => {}), /draft language or version/)
    assert.equal(writes.length, 0)
  }
})


test('preview and detail cannot match by both omitting the version ID', async () => {
  const { api, writes } = compactPreviewApi()
  const withoutVersion = async (route, options) => {
    const response = await api(route, options)
    if (route === path || route === path + '/deck-preview') delete response.versionId
    return response
  }
  await assert.rejects(ensureFallbackDraft('explicit', owner, withoutVersion, async () => {}),
    /draft language or version/)
  assert.equal(writes.length, 0)
})
