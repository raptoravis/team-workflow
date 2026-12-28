import assert from 'node:assert/strict'
import test from 'node:test'
import { DOKI_330_PINNED, validatePinnedDraftMetadata, verifyDoki330PinnedDraft } from '../scripts/doki_qa.mjs'

const VALID_HASH = 'a'.repeat(64)
const VALID_BASELINE = 'b'.repeat(64)
const VALID_RUN = '01a2bcf2-11b4-7901-ba5f-85537fcfdee4'
const VALID_SHA = 'd'.repeat(40)

function validMetadata() {
  return {
    summary: {
      packs: [{
        packId: DOKI_330_PINNED.packId,
        visibility: 'private',
        published: false,
        versionKind: 'draft',
        draftVersionId: DOKI_330_PINNED.versionId,
      }],
    },
    versions: [{
      id: DOKI_330_PINNED.versionId,
      status: 'draft',
      isDraft: true,
      actionRulesVersion: 3,
    }],
    preview: {
      packId: DOKI_330_PINNED.packId,
      versionId: DOKI_330_PINNED.versionId,
      visibility: 'private',
      published: false,
      canEdit: true,
      versionKind: 'draft',
      actionRulesVersion: 3,
      contentHash: VALID_HASH,
    },
    framework: {
      editable: true,
      actionRulesVersion: 3,
      questDesignVersion: 3,
      baseline: VALID_BASELINE,
      toolFramework: {
        tools: [{ id: 'inspect_lantern', revealBeat: 'original' }],
      },
    },
  }
}

test('DOKI-330 pinned constants are frozen and bound to exact identifiers', () => {
  assert.equal(Object.isFrozen(DOKI_330_PINNED), true)
  assert.deepEqual(DOKI_330_PINNED, {
    issue: '01a2bc00-7d3a-71b4-99e4-d44625256c72',
    slot: 1,
    packId: 'proj_dbf8560c00d89294',
    versionId: 'pv_566deca815bd47a7a736d2e45660d28a',
    baseSha: '75cdc85b27d87e172c103c340d1198c30a7fc1e5',
    tree: 'dd33ad550c698fc467d50189423e61e08ea007a8',
  })
})

test('validatePinnedDraftMetadata accepts only exact private draft metadata and hashes', () => {
  const valid = validMetadata()
  assert.deepEqual(validatePinnedDraftMetadata(valid), {
    baseline: VALID_BASELINE,
    contentHash: VALID_HASH,
  })

  const cases = [
    ['wrong summary version', d => { d.summary.packs[0].draftVersionId = 'pv_other' }],
    ['public summary', d => { d.summary.packs[0].visibility = 'public' }],
    ['published summary', d => { d.summary.packs[0].published = true }],
    ['missing pinned version in versions', d => { d.versions = [] }],
    ['non-draft version entry', d => { d.versions[0].isDraft = false }],
    ['wrong preview version', d => { d.preview.versionId = 'pv_other' }],
    ['non-editable preview', d => { d.preview.canEdit = false }],
    ['bad contentHash', d => { d.preview.contentHash = 'not-a-hash' }],
    ['non-editable framework', d => { d.framework.editable = false }],
    ['bad baseline', d => { d.framework.baseline = 'short' }],
    ['missing inspect_lantern', d => { d.framework.toolFramework.tools = [{ id: 'other' }] }],
  ]
  for (const [label, mutate] of cases) {
    const sample = validMetadata()
    mutate(sample)
    assert.throws(() => validatePinnedDraftMetadata(sample), Error, label)
  }
})

test('verifyDoki330PinnedDraft rejects custom overrides, invalid IDs, and origin overrides', async () => {
  await assert.rejects(
    verifyDoki330PinnedDraft('.', VALID_RUN, VALID_SHA, { packId: 'proj_other' }),
    /does not accept custom targets/,
  )
  await assert.rejects(
    verifyDoki330PinnedDraft('.', 'not-a-uuid', VALID_SHA),
    /Invalid QA Run UUID/,
  )
  await assert.rejects(
    verifyDoki330PinnedDraft('.', VALID_RUN, 'not-a-sha'),
    /Invalid QA deployment SHA/,
  )
  const prevOrigin = process.env.MTW_DOKI_QA_ORIGIN
  const prevDir = process.env.MTW_DOKI_LOCAL_SERVER_DIR
  try {
    process.env.MTW_DOKI_QA_ORIGIN = 'http://127.0.0.1:9999'
    await assert.rejects(
      verifyDoki330PinnedDraft('.', VALID_RUN, VALID_SHA),
      /default managed local server/,
    )
    delete process.env.MTW_DOKI_QA_ORIGIN
    process.env.MTW_DOKI_LOCAL_SERVER_DIR = '/tmp/override'
    await assert.rejects(
      verifyDoki330PinnedDraft('.', VALID_RUN, VALID_SHA),
      /default managed local server/,
    )
  } finally {
    if (prevOrigin === undefined) delete process.env.MTW_DOKI_QA_ORIGIN
    else process.env.MTW_DOKI_QA_ORIGIN = prevOrigin
    if (prevDir === undefined) delete process.env.MTW_DOKI_LOCAL_SERVER_DIR
    else process.env.MTW_DOKI_LOCAL_SERVER_DIR = prevDir
  }
})
