import assert from 'node:assert/strict'
import test from 'node:test'
import { decodeMockMaoChatState, MOCK_CHAT_ROUTE, mockMaoChatAttempt, mockMaoChatBody } from '../src/mockMaoChat.ts'

const first = 'a'.repeat(48)
const second = 'b'.repeat(48)
const third = 'c'.repeat(48)
const id1 = '1'.repeat(32)
const id2 = '2'.repeat(32)
const receipt = { simulation_id: id1, author: '小橘', text: '这是一条模拟弹幕。', status: 'CONFIRMED', simulated: true }
const ready = { contract_version: 'mock-demo-chat-v1', simulated: true, phase: 'ready', run_revision: first,
  min_message_interval_sec: 60, retry_after_sec: 0, receipt: null }
const cooldown = { ...ready, phase: 'cooldown', run_revision: null, retry_after_sec: 60, receipt }

test('only renders a fixed anonymous local sample and keeps wire ids out of projected text', () => {
  assert.equal(MOCK_CHAT_ROUTE, '/v1/mock-mao-lab/chat-receipt')
  assert.deepEqual(decodeMockMaoChatState(ready), { phase: 'ready', revision: first, waitSec: 0, receipt: null })
  assert.deepEqual(decodeMockMaoChatState(cooldown), { phase: 'cooldown', revision: null, waitSec: 60,
    receipt: { simulationId: id1, author: '小橘', text: '这是一条模拟弹幕。' } })
  const attempt = mockMaoChatAttempt(decodeMockMaoChatState(ready), null)
  assert.ok(attempt)
  assert.deepEqual(mockMaoChatBody(attempt), { contract_version: 'mock-demo-chat-v1', run_revision: first, simulated: true })
})

test('rejects malformed or stale-shaped statuses and arbitrary text, not replacing them with success', () => {
  for (const value of [
    { ...ready, phase: 'confirmed' }, { ...ready, extra: 1 }, { ...ready, simulated: 1 },
    { ...ready, run_revision: null }, { ...ready, run_revision: 'a'.repeat(47) },
    { ...ready, run_revision: 'a'.repeat(49) }, { ...ready, run_revision: 'A'.repeat(48) },
    { ...ready, run_revision: first + '\n' }, { ...ready, min_message_interval_sec: 15 },
    { ...ready, retry_after_sec: -0 }, { ...ready, retry_after_sec: 1 },
    { ...cooldown, retry_after_sec: 0 }, { ...cooldown, retry_after_sec: 61 },
    { ...cooldown, retry_after_sec: 59.5 }, { ...cooldown, retry_after_sec: '60' },
    { ...cooldown, run_revision: first }, { ...cooldown, receipt: null },
    { ...cooldown, receipt: { ...receipt, author: '某个真实帐号' } },
    { ...cooldown, receipt: { ...receipt, text: '<img/>' } },
    { ...cooldown, receipt: { ...receipt, simulated: false } },
    { ...cooldown, receipt: { ...receipt, simulation_id: '1'.repeat(31) } },
    { ...cooldown, receipt: { ...receipt, simulation_id: id1 + '\n' } },
    { ...cooldown, receipt: { ...receipt, status: 'UNKNOWN_TIMEOUT' } },
    { ...cooldown, receipt: { ...receipt, account: 'synthetic' } },
    { ...cooldown, receipt: { ...receipt, amount_mao: '0' } },
  ]) assert.throws(() => decodeMockMaoChatState(value), /invalid_mock_chat_state/)
})

test('pending, unknown and failure never carry a confirmed receipt or participate in retries', () => {
  for (const phase of ['pending', 'unknown', 'failed']) {
    const state = { ...ready, phase, run_revision: null }
    assert.deepEqual(decodeMockMaoChatState(state), { phase, revision: null, waitSec: 0, receipt: null })
    assert.equal(mockMaoChatAttempt(decodeMockMaoChatState(state), null), null)
    for (const impossible of [{ ...state, receipt }, { ...state, run_revision: first }, { ...state, retry_after_sec: 1 }]) {
      assert.throws(() => decodeMockMaoChatState(impossible), /invalid_mock_chat_state/)
    }
  }
})

test('an uncertain write cannot be repeated: only a new revision with separate confirmed run can unlock', () => {
  const initial = decodeMockMaoChatState(ready)
  const attempted = mockMaoChatAttempt(initial, null)
  assert.ok(attempted)
  assert.equal(mockMaoChatAttempt(null, attempted), null)
  assert.equal(mockMaoChatAttempt(initial, attempted), null)
  assert.equal(mockMaoChatAttempt(decodeMockMaoChatState(cooldown), attempted), null)
  assert.equal(mockMaoChatAttempt(decodeMockMaoChatState({ ...ready, run_revision: second }), attempted), null)
  const later = mockMaoChatAttempt(decodeMockMaoChatState({ ...ready, run_revision: second, receipt }), attempted)
  assert.deepEqual(later, { revision: second, previousReceiptId: id1 })
  assert.equal(mockMaoChatAttempt(decodeMockMaoChatState({ ...ready, run_revision: third, receipt }), later), null)
  assert.deepEqual(mockMaoChatAttempt(decodeMockMaoChatState({ ...ready, run_revision: third,
    receipt: { ...receipt, simulation_id: id2 } }), later), { revision: third, previousReceiptId: id2 })
})
