import assert from 'node:assert/strict'
import test from 'node:test'
import { WATCH_ACCOUNT_CHANGED_HINT, watchAccountChangedHint } from '../src/watchShared.ts'

const lost = {source: 'page', room_rejection_reason: 'account_changed', status: 'room_unverified', logged_in: false}

test('recovered read-only playback retains restart guidance instead of the guest login hint', () => {
  const recovered = {...lost, status: 'playing', exact_room: true, ready: true, can_write: false}
  assert.equal(watchAccountChangedHint(lost), WATCH_ACCOUNT_CHANGED_HINT)
  assert.equal(watchAccountChangedHint(recovered), WATCH_ACCOUNT_CHANGED_HINT)
  assert.equal(watchAccountChangedHint({...recovered, logged_in: true}), WATCH_ACCOUNT_CHANGED_HINT)
  assert.match(WATCH_ACCOUNT_CHANGED_HINT, /停止这次观看，再重新开始/)
})

test('only an exact fixed reader reason for background watching produces the account warning', () => {
  assert.equal(watchAccountChangedHint({...lost, source: 'share'}), '')
  assert.equal(watchAccountChangedHint({...lost, room_rejection_reason: ''}), '')
  assert.equal(watchAccountChangedHint({...lost, room_rejection_reason: 'account_changed: private fixture'}), '')
})
