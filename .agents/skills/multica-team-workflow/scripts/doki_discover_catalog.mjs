// Validate the actual backend catalog before any browser card waits or routing.
import assert from 'node:assert/strict'

export function releaseBindings(packs, fixtures) {
  const prefix = 'Discover fixture preflight: '
  assert.ok(Array.isArray(packs), prefix + '/api/game/packs must return an array')
  assert.equal(packs.length, 19, prefix + 'expected exactly 19 published V3 fixtures')
  assert.equal(fixtures.items.length, 19, prefix + 'missing seed evidence')
  const expected = new Map(fixtures.items.map(item => [item.packId, item]))
  assert.equal(expected.size, 19, prefix + 'duplicate seed identities')
  const seen = new Set()
  return packs.map(pack => {
    const fixture = expected.get(pack.packId)
    assert.ok(fixture && !seen.has(pack.packId), prefix + 'unexpected/duplicate pack ' + pack.packId)
    seen.add(pack.packId)
    for (const key of ['releaseId', 'contentHash', 'contentVersion']) {
      assert.ok(typeof pack[key] === 'string' && pack[key], prefix + pack.packId + ' missing ' + key)
      assert.equal(pack[key], fixture[key], prefix + pack.packId + ' mismatched ' + key)
    }
    assert.equal(pack.manifest?.actionRulesVersion, 3, prefix + pack.packId + ' is not V3')
    assert.match(pack.manifest?.language ?? '', /^zh(?:-|$)/i, prefix + pack.packId + ' language mismatch')
    assert.ok(pack.manifest?.presentation?.campaign_title?.includes(fixtures.query),
      prefix + pack.packId + ' does not match the search fixture')
    // Both release and contentHash are required by the real matchesRelease contract.
    return { id: 'v3:' + pack.packId, version: pack.releaseId,
      release: pack.releaseId, contentHash: pack.contentHash }
  })
}
