// Opt-in, process-local Discover fixture configuration. Never edits the product config.
import Module, { createRequire } from 'node:module'
import { writeFileSync } from 'node:fs'
import { join, resolve } from 'node:path'

const mode = process.env.DOKI_DISCOVER_VERIFY_MODE
if (mode !== undefined) {
  if (!['managed', 'unmanaged'].includes(mode)) throw Error('Discover config preflight: invalid verification mode')
  const frontend = process.env.DOKI_DISCOVER_VERIFY_FRONTEND
  const evidence = process.env.DOKI_DISCOVER_VERIFY_EVIDENCE
  if (!frontend || !evidence) throw Error('Discover config preflight: missing frontend or evidence directory')
  const require = createRequire(join(resolve(frontend), 'package.json'))
  const loader = require.resolve('next/dist/server/config')
  const originalLoad = Module._load
  const wrapped = new WeakMap()
  Module._load = function (request, parent, isMain) {
    const exports = originalLoad.call(this, request, parent, isMain)
    if (!request.includes('config') || Module._resolveFilename(request, parent, isMain) !== loader) return exports
    if (wrapped.has(exports)) return wrapped.get(exports)
    if (typeof exports.default !== 'function') throw Error('Discover config preflight: unsupported Next config loader export')
    // Next exposes default through a non-configurable getter. Wrap its export object,
    // not that property, and leave other exports and the cached source object intact.
    const descriptors = Object.getOwnPropertyDescriptors(exports)
    descriptors.default = { enumerable: true, value: async function (phase, dir, options) {
      const config = await exports.default.call(this, phase, dir, options)
      if (resolve(dir) !== resolve(frontend) || options?.rawConfig) return config
      const record = {
        format: 'doki-discover-config-v1', mode, phase, frontend: resolve(frontend),
        buildTarget: process.env.DOKI_BUILD_TARGET,
        scope: 'Isolated V3 acceptance process only; not the DEV product release scope.',
        overriddenKeys: ['NEXT_PUBLIC_PHONE_WORKS_ONLY', 'NEXT_PUBLIC_DISCOVER_RELEASES'],
        original: { env: config.env, aliases: config.turbopack?.resolveAlias }, passed: false,
      }
      try {
        const managed = mode === 'managed'
        if (record.buildTarget !== (managed ? 'dev' : 'test')) throw Error('unexpected build target')
        for (const key of record.overriddenKeys) {
          if (!['0', '1'].includes(config.env?.[key])) throw Error('missing or invalid config.env.' + key)
        }
        if (config.env.NEXT_PUBLIC_INTERNAL_WORLDS !== (managed ? '1' : '0')) {
          throw Error('StaticWork mode disagrees with NEXT_PUBLIC_INTERNAL_WORLDS; check target/branch drift')
        }
        const alias = config.turbopack?.resolveAlias?.['@/components/mobile-home/StaticWork']
        if (managed ? alias !== undefined : typeof alias !== 'string' || !alias.endsWith('/StaticWorkDisabled.ts')) {
          throw Error('StaticWork alias drift; cannot exercise the requested distribution mode')
        }
        const effective = { ...config, env: { ...config.env,
          NEXT_PUBLIC_PHONE_WORKS_ONLY: '0', NEXT_PUBLIC_DISCOVER_RELEASES: '0' } }
        record.effective = { env: effective.env, aliases: effective.turbopack?.resolveAlias }
        record.passed = true
        return effective
      } catch (error) {
        record.error = 'Discover config preflight: ' + error.message
        throw Error(record.error, { cause: error })
      } finally {
        writeFileSync(join(evidence, `config-${process.pid}.json`), JSON.stringify(record, null, 2))
      }
    } }
    const result = Object.defineProperties({}, descriptors)
    wrapped.set(exports, result)
    return result
  }
}
