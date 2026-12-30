import assert from 'node:assert/strict'
import test from 'node:test'
import { qaReadCounters } from '../scripts/doki_qa.mjs'

test('QA counters isolate loopback reads and retain no raw diagnostics', () => {
  const { counts, record } = qaReadCounters('http://127.0.0.1:35178')
  record('/api/game/slots?key=private', 'GET', 'failed')
  record('/api/game/slots', 'GET', 'failed')
  record('/api/game/pack?pack=private', 'GET', 'ok')
  record('https://external.invalid/api/game/slots', 'POST', 'start')
  record('/api/creator/packs/summary', 'GET', 'failed')
  record('/api/other?query=private', 'GET', 'ok')
  assert.deepEqual(counts, { slots_failed: 2, slots_ok: 0, pack_ok: 1, pack_failed: 0,
    writes: 0, summary_ok: 0, summary_failed: 1 })
  record('/api/game/save', 'POST', 'start')
  assert.equal(counts.writes, 1)
})
