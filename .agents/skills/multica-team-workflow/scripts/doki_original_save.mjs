import { createHash } from 'node:crypto'

const title = '退票單上的妹妹'
const before = '核對退票單指名者身分'
const after = '問清鼠仙討債的依據與代價'
const hash = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
const contains = (value, text) => JSON.stringify(value ?? null).includes(text)

export function originalSaveProbe(api, check, slot) {
  if (slot !== 2) throw Error('Original save requires QA slot 2')
  return async () => {
    await check()
    const options = {headers: {'X-Doki-Content-Language': 'zh-TW'}}
    const readSlots = () => api('/api/game/slots?allWorlds=true&includeOtherLanguageSaves=true&includeQuestHint=true', options)
    const list = await readSlots()
    const rows = Array.isArray(list) ? list : list.slots
    if (!Array.isArray(rows)) throw Error('Unknown save list format')
    const matches = rows.filter(row => row.slot === 2 && row.packTitle === title)
    if (matches.length !== 1 || !/^[a-zA-Z0-9_-]{1,100}$/.test(matches[0].packId ?? '')) {
      throw Error('Expected unique original world and save slot')
    }
    const row = matches[0]
    const backup = await api('/api/game/backup?saveSlot=2&packId=' + encodeURIComponent(row.packId), options)
    await check()
    const again = await readSlots()
    const current = (Array.isArray(again) ? again : again.slots)?.filter(r => r.slot === 2 && r.packId === row.packId)
    if (current?.length !== 1 || hash(current[0]) !== hash(row)) throw Error('Original save changed during read')
    return {
      slot: 2, saveSlot: 2, title, packHash: hash(row.packId), revision: row.revision,
      summaryHash: hash(row), backupHash: hash(backup), hasBackup: row.hasBackup === true,
      currentBefore: contains([row.currentObjective, row.currentObjectiveDetail], before),
      currentAfter: contains([row.currentObjective, row.currentObjectiveDetail], after),
      backupContainsBeforeText: contains(backup?.recovery, before),
      backupContainsAfterText: contains(backup?.recovery, after),
      // Historical text may remain in a journal. Text presence is not proof of a starting state.
      backupStartVerified: false,
      backupRevision: Number.isInteger(backup?.recovery?.state?.revision) ? backup.recovery.state.revision : null,
      readOnly: true,
    }
  }
}
