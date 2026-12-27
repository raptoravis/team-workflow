import assert from 'node:assert/strict'
import { copyFileSync, mkdtempSync, readFileSync, rmSync, rmdirSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import test from 'node:test'
import { openGuestQA } from '../scripts/doki_qa.mjs'

const pathId = 'guest-mobile-feed-language'
const sha = 'a'.repeat(40)

test('mobile feed fixture rejects explicit QA origin overrides through the guest entrypoint', async t => {
  const previous = process.env.MTW_DOKI_QA_ORIGIN
  t.after(() => {
    if (previous === undefined) delete process.env.MTW_DOKI_QA_ORIGIN
    else process.env.MTW_DOKI_QA_ORIGIN = previous
  })
  for (const origin of ['https://dev.aimeng.ai', 'http://127.0.0.1:35179']) {
    process.env.MTW_DOKI_QA_ORIGIN = origin
    await assert.rejects(
      openGuestQA('.', '01234567-1234-1234-1234-0123456789ab', sha, { mobileFeedFixture: pathId }),
      /dedicated managed local server/,
    )
  }
})

test('mobile feed fixture uses the dedicated server selector on ensure and release', async t => {
  const directory = mkdtempSync(join(tmpdir(), 'mtw-mobile-bridge-'))
  t.after(() => {
    for (const file of ['calls.jsonl', 'doki_local_server.py', 'doki_qa.mjs']) {
      rmSync(join(directory, file), { force: true })
    }
    rmdirSync(directory)
  })
  const previous = process.env.MTW_DOKI_QA_ORIGIN
  delete process.env.MTW_DOKI_QA_ORIGIN
  t.after(() => {
    if (previous !== undefined) process.env.MTW_DOKI_QA_ORIGIN = previous
  })
  const helper = join(directory, 'doki_qa.mjs')
  copyFileSync(new URL('../scripts/doki_qa.mjs', import.meta.url), helper)
  writeFileSync(join(directory, 'doki_local_server.py'), [
    'import json, sys',
    'from pathlib import Path',
    'with Path(__file__).with_name("calls.jsonl").open("a", encoding="utf-8") as log:',
    '    log.write(json.dumps(sys.argv[1:]) + "\\n")',
    'if sys.argv[1] == "ensure":',
    '    print(json.dumps(dict(origin="http://127.0.0.1:35188", sha=sys.argv[5], lease_id="test")))',
    '',
  ].join('\n'))
  const { ensureLocalServer } = await import(pathToFileURL(helper))
  const server = ensureLocalServer(directory, sha, { mobileFeedFixture: pathId })
  server.release()
  const [ensure, release] = readFileSync(join(directory, 'calls.jsonl'), 'utf8').trim().split('\n').map(JSON.parse)
  assert.deepEqual(ensure, [
    'ensure', '--repo', directory, '--sha', sha, '--mobile-feed-fixture', '--holder-pid', String(process.pid),
  ])
  assert.deepEqual(release, ['release', '--lease', 'test', '--mobile-feed-fixture'])
})
