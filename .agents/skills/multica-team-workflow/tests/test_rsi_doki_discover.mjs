import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, writeFileSync, readdirSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { spawnSync } from 'node:child_process'
import { releaseBindings } from '../scripts/doki_discover_catalog.mjs'

const preload = new URL('../scripts/doki_discover_preload.mjs', import.meta.url).href

function load(mode, { active = true, drift = false, otherDirectory = false } = {}) {
  const root = mkdtempSync(join(tmpdir(), 'discover config with spaces-'))
  try {
    const frontend = join(root, 'frontend')
    const loader = join(frontend, 'node_modules/next/dist/server/config.js')
    mkdirSync(dirname(loader), { recursive: true })
    const managed = mode === 'managed'
    const env = { NEXT_PUBLIC_PHONE_WORKS_ONLY: '1', NEXT_PUBLIC_DISCOVER_RELEASES: managed ? '0' : '1',
      NEXT_PUBLIC_INTERNAL_WORLDS: managed ? '1' : '0', UNRELATED: 'retained' }
    const aliases = managed ? {} : { '@/components/mobile-home/StaticWork': './src/components/mobile-home/StaticWorkDisabled.ts' }
    if (drift) env.NEXT_PUBLIC_INTERNAL_WORLDS = managed ? '0' : '1'
    writeFileSync(loader, `const source = Object.freeze({ env: Object.freeze(${JSON.stringify(env)}),
      turbopack: { resolveAlias: ${JSON.stringify(aliases)} }, other: 'keep' });
      Object.defineProperty(exports, 'default', { enumerable: true, get: () => async () => source });
      exports.source = source; exports.normalizeConfig = 'unchanged';`)
    const zero = join(root, 'zero dotenv.cjs')
    writeFileSync(zero, "process.env.ZERO_DOTENV_PRELOAD = 'retained'")
    const childEnv = { ...process.env }
    for (const key of Object.keys(childEnv)) if (key.startsWith('DOKI_DISCOVER_VERIFY_') || key === 'NODE_OPTIONS') delete childEnv[key]
    Object.assign(childEnv, { DOKI_BUILD_TARGET: managed ? 'dev' : 'test',
      NODE_OPTIONS: `--require="${zero.replaceAll('\\', '/')}" --import="${preload}"` })
    if (active) Object.assign(childEnv, { DOKI_DISCOVER_VERIFY_MODE: mode,
      DOKI_DISCOVER_VERIFY_FRONTEND: frontend, DOKI_DISCOVER_VERIFY_EVIDENCE: root })
    const script = `const loader = require(${JSON.stringify(loader)});
      loader.default('phase-development-server', ${JSON.stringify(otherDirectory ? root : frontend)}).then(config => {
        console.log(JSON.stringify({config, source: loader.source, normal: loader.normalizeConfig,
          zero: process.env.ZERO_DOTENV_PRELOAD, target: process.env.DOKI_BUILD_TARGET}));
      }).catch(e => { console.error(e.message); process.exitCode = 1 });`
    const child = spawnSync(process.execPath, ['-e', script], { env: childEnv, encoding: 'utf8', timeout: 10000 })
    assert.ifError(child.error)
    const records = readdirSync(root).filter(name => /^config-.*\.json$/.test(name)).map(name => JSON.parse(readFileSync(join(root, name), 'utf8')))
    return { child, records, output: child.status === 0 ? JSON.parse(child.stdout.trim()) : undefined, env, aliases }
  } finally { rmSync(root, { recursive: true, force: true }) }
}

for (const mode of ['managed', 'unmanaged']) {
  test(`${mode}: actual preload wraps the read-only Next loader export without changing its source`, () => {
    const { child, output, records, env, aliases } = load(mode)
    assert.equal(child.status, 0, child.stderr)
    assert.deepEqual(output.source.env, env)
    assert.deepEqual(output.config.env, { ...env, NEXT_PUBLIC_PHONE_WORKS_ONLY: '0', NEXT_PUBLIC_DISCOVER_RELEASES: '0' })
    assert.deepEqual(output.config.turbopack.resolveAlias, aliases)
    assert.equal(output.config.other, 'keep')
    assert.equal(output.normal, 'unchanged')
    assert.equal(output.zero, 'retained')
    assert.equal(output.target, mode === 'managed' ? 'dev' : 'test')
    assert.equal(records.length, 1)
    assert.equal(records[0].passed, true)
    assert.deepEqual(records[0].original.env, env)
    assert.deepEqual(records[0].effective.env, output.config.env)
    assert.deepEqual(records[0].original.aliases, records[0].effective.aliases)
  })
  test(`${mode}: ordinary invocations and other frontend directories remain unchanged`, () => {
    for (const options of [{ active: false }, { otherDirectory: true }]) {
      const { child, output, records } = load(mode, options)
      assert.equal(child.status, 0, child.stderr)
      assert.deepEqual(output.config, output.source)
      assert.deepEqual(records, [])
    }
  })
  test(`${mode}: target/module drift fails with diagnostic evidence before rendering`, () => {
    const { child, records } = load(mode, { drift: true })
    assert.notEqual(child.status, 0)
    assert.match(child.stderr, /Discover config preflight: StaticWork mode disagrees/)
    assert.equal(records[0].passed, false)
    assert.match(records[0].error, /target\/branch drift/)
  })
}

function catalog() {
  const items = Array.from({ length: 19 }, (_, i) => ({ packId: i === 8 ? 'fourteenth_floor' : `clone_${i}`,
    releaseId: `backend-release-${i}`, contentHash: `backend-hash-${i}`, contentVersion: `1.${i}.0` }))
  return { fixtures: { query: '第', items }, packs: items.map(item => ({ ...item,
    manifest: { actionRulesVersion: 3, language: 'zh-CN', presentation: { campaign_title: '第十四层' } } })) }
}

test('managed bindings use each real backend release and hash, including after reorder', () => {
  const { fixtures, packs } = catalog()
  const original = structuredClone(packs)
  const rows = releaseBindings(packs, fixtures)
  rows.forEach((row, i) => assert.deepEqual(row, { id: 'v3:' + packs[i].packId,
    version: packs[i].releaseId, release: packs[i].releaseId, contentHash: packs[i].contentHash }))
  assert.deepEqual(releaseBindings([...packs.slice(-5), ...packs.slice(0, -5)], fixtures), [...rows.slice(-5), ...rows.slice(0, -5)])
  assert.deepEqual(packs, original)
})

for (const field of ['releaseId', 'contentHash', 'contentVersion']) {
  test(`missing or stale backend ${field} fails before simulated distribution`, () => {
    for (const value of [undefined, 'stale']) {
      const { fixtures, packs } = catalog()
      packs[8][field] = value
      assert.throws(() => releaseBindings(packs, fixtures), new RegExp('Discover fixture preflight: fourteenth_floor .*' + field))
    }
  })
}

test('missing, duplicate, non-V3 and non-searchable cards fail preflight', () => {
  for (const mutate of [packs => packs.pop(), packs => { packs[1] = packs[0] },
    packs => { packs[8].manifest.actionRulesVersion = 2 },
    packs => { packs[8].manifest.presentation.campaign_title = 'Unsearchable' }]) {
    const { fixtures, packs } = catalog()
    mutate(packs)
    assert.throws(() => releaseBindings(packs, fixtures), /Discover fixture preflight:/)
  }
})
