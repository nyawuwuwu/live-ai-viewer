import assert from 'node:assert/strict'
import test from 'node:test'
import { hasLocalMockRoom, OFFICIAL_READ_ONLY_COMMAND } from '../src/consoleRoomSource.ts'

const base = { platform: 'mock', room_id: 'synthetic-room', room: { platform: 'mock', room_id: 'synthetic-room' } }

test('local scope stays local for ordinary, observing, read-only Agent and finished snapshots', () => {
  const room = { ...base.room, is_live: true, recent: [{ kind: 'chat_message', text: 'fixture only' }] }
  assert.equal(hasLocalMockRoom(base), true)
  for (const phase of ['waiting_for_join', 'observing', 'finishing', 'finished']) {
    assert.equal(hasLocalMockRoom({ ...base, room, mock_observer: phase, mock_observer_mode: 'agent_bridge_read_only',
      binding: { bound: true, joined: true }, authorized: true, socket_authenticated_at_end: true }), true)
  }
})

test('unrecognized source or mixed room scopes cannot appear in local mock history', () => {
  for (const value of [null, {}, { room: base.room }, { ...base, platform: 'bilibili' },
    { ...base, room: { ...base.room, platform: 'bilibili' } }, { ...base, room: { ...base.room, room_id: 'wrong' } },
    { ...base, room: { room_id: base.room_id } }, { ...base, room: Object.create(base.room) },
    Object.create(base), { ...base, room_id: '', room: { ...base.room, room_id: '' } }]) {
    assert.equal(hasLocalMockRoom(value), false)
  }
})

test('the static help command uses the existing explicit read-only CLI with a placeholder only', () => {
  assert.equal(OFFICIAL_READ_ONLY_COMMAND,
    'live-ai-viewer run --room-id YOUR_AUTHORIZED_ROOM_ID --confirm-authorized')
})
