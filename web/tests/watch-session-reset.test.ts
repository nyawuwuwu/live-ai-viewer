import assert from 'node:assert/strict'
import test from 'node:test'
import { sessionResetOption } from '../src/watchShared.ts'

const room = {source: 'page', exact_room: true, resolved_room: '4201'}

test('allows a neutral CLI room reset even when no reusable v2 record is exposed', () => {
  assert.equal(sessionResetOption('codex', room), 'room')
  assert.equal(sessionResetOption('agy', {...room, sessions: {agy: false, codex: true}}), 'room')
  assert.equal(sessionResetOption('api', room), '')
})

test('keeps the saved-session label only for actual reusable history of the selected kind', () => {
  for (const kind of ['codex', 'agy', 'api'] as const) {
    assert.equal(sessionResetOption(kind, {...room, sessions: {[kind]: true}}), 'saved')
  }
})

test('does not show a reset action outside a canonically verified background room', () => {
  for (const invalid of [
    {...room, source: 'share', room: '42'},
    {...room, source: 'login'},
    {...room, exact_room: false},
    {...room, resolved_room: ''},
    {...room, resolved_room: '042'},
    {...room, resolved_room: 'https://live.bilibili.com/42'},
    {...room, resolved_room: '9223372036854775808'},
  ]) {
    assert.equal(sessionResetOption('codex', {...invalid, sessions: {codex: true}}), '')
  }
  assert.equal(sessionResetOption('codex'), '')
})
