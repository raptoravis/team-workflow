// A unique probe lease is not an Issue Run and never creates an acceptance receipt.
import { randomUUID } from 'node:crypto'
import { openQA } from './doki_qa.mjs'

const [repo, sha, kind] = process.argv.slice(2)
try {
  if (process.argv.length !== 5 || !/^[a-f0-9]{40}$/.test(sha) ||
      !['save_read', 'story_load', 'home_discovery'].includes(kind)) throw Error('Invalid arguments')
  const result = await openQA(repo, randomUUID(), sha, {
    readProbe: kind, locale: kind === 'story_load' ? 'zh-TW' : 'en',
  })
  process.stdout.write(JSON.stringify(result))
  if (!result.ok) process.exitCode = 1
} catch (error) {
  // Do not report arguments, user IDs, exception text, paths or responses.
  const message = String(error?.message ?? '')
  const step = ['/api/game/slots', '/api/game/playtest-content', '/api/game/playtest-entry',
    '/api/game/owner-playtest', '/api/studio/projects', '/api/deploy-info', '/api/world/public-dice',
    '/api/home/recommendations'].findIndex(v => message.includes(v))
  const category = step >= 0 ? 'request' : /lock|busy|slot/i.test(message) ? 'busy' :
    /server|lease|SHA|version/i.test(message) ? 'version_or_service' : 'setup'
  process.stdout.write(JSON.stringify({ ok: false, category, step }))
  process.exitCode = 1
}
