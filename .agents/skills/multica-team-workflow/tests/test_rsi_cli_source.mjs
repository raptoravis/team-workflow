import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import test from 'node:test'
import { pathToFileURL } from 'node:url'
import { stageSandboxReloadCli } from '../scripts/doki_qa.mjs'

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'mtw-rsi-cli-test-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const repo = join(root, 'repo')
  const staging = join(root, 'staging')
  mkdirSync(repo)
  mkdirSync(staging)
  const git = (...args) => execFileSync('git', args, {
    cwd: repo, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'],
  }).trim()
  git('init', '--quiet', '--object-format=sha1')
  git('config', 'user.name', 'QA Fixture')
  git('config', 'user.email', 'qa@example.invalid')
  git('config', 'commit.gpgsign', 'false')
  const pkg = join(repo, 'packages', 'doki-cli')
  mkdirSync(join(pkg, 'src'), { recursive: true })
  writeFileSync(join(pkg, 'package.json'), '{"version":"1.0.0"}')
  writeFileSync(join(pkg, 'src', 'commands.mjs'), "export { version } from './version.mjs'")
  const version = join(pkg, 'src', 'version.mjs')
  const commit = message => {
    git('add', '.')
    git('commit', '--quiet', '-m', message)
    return git('rev-parse', 'HEAD')
  }
  writeFileSync(version, "export const version = 'old'")
  const old = commit('old CLI')
  return { repo, staging, pkg, version, old, git, commit }
}

test('stages the deployment commit and resolves relative imports with a lagging QA HEAD', async t => {
  const { repo, staging, version, old, git, commit } = fixture(t)
  writeFileSync(version, "export const version = 'deployed'")
  const deployed = commit('deployed CLI')
  git('switch', '--quiet', '--detach', old)
  const cli = stageSandboxReloadCli(repo, deployed, staging)
  try {
    assert.equal((await import(pathToFileURL(cli.entry))).version, 'deployed')
    assert.equal(JSON.parse(readFileSync(join(dirname(cli.entry), '..', 'package.json'), 'utf8')).version, '1.0.0')
    assert.equal(git('rev-parse', 'HEAD'), old)
    assert.equal(readFileSync(version, 'utf8'), "export const version = 'old'")
    assert.equal(git('status', '--porcelain'), '')
  } finally {
    cli.close()
  }
  assert.equal(existsSync(cli.entry), false)
  assert.deepEqual(readdirSync(staging), [])
})

test('rejects invalid, unavailable and non-commit SHA values without staging files', t => {
  const { repo, staging, old, git } = fixture(t)
  for (const invalid of ['HEAD', '--help', old.slice(0, 12), old + '\n']) {
    assert.throws(() => stageSandboxReloadCli(repo, invalid, staging), /Invalid QA CLI deployment SHA/)
  }
  for (const unavailable of ['0'.repeat(40), git('rev-parse', 'HEAD^{tree}')]) {
    assert.throws(() => stageSandboxReloadCli(repo, unavailable, staging), /deployment commit is unavailable/)
  }
  assert.deepEqual(readdirSync(staging), [])
})

test('rejects symlinks and env files in the CLI source tree before staging', t => {
  const { repo, staging, pkg, old, git, commit } = fixture(t)
  const linkTarget = git('rev-parse', 'HEAD:packages/doki-cli/src/version.mjs')
  git('update-index', '--add', '--cacheinfo', '120000,' + linkTarget + ',packages/doki-cli/src/link.mjs')
  git('commit', '--quiet', '-m', 'symlink')
  assert.throws(() => stageSandboxReloadCli(repo, git('rev-parse', 'HEAD'), staging), /Unexpected file/)
  git('switch', '--quiet', '--detach', old)
  writeFileSync(join(pkg, 'src', '.env'), 'SYNTHETIC_FIXTURE=1')
  git('add', '-f', 'packages/doki-cli/src/.env')
  assert.throws(() => stageSandboxReloadCli(repo, commit('env fixture'), staging), /Unexpected file/)
  assert.deepEqual(readdirSync(staging), [])
})
