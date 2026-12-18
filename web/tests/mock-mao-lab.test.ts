import assert from 'node:assert/strict'
import test from 'node:test'

import { decodeMockMaoLabState, isMockMaoLabLogin, mockMaoConfirmation, stageMockMaoQuote } from '../src/mockMaoLab.ts'
import { formatMockMao } from '../src/mockMoneyWireV2.ts'

const basis = { currency: 'CNY', amount_unit: 'CNY_MAO' }
const version = 'mock-demo-cny-mao-v2'
const a = { ...basis, execution_id: 'a_fixture', status: 'UNKNOWN_TIMEOUT', virtual_reserved_mao: '8' }
const b = { ...basis, execution_id: 'b_fixture', status: 'CONFIRMED', virtual_reserved_mao: '2' }
const state = {
  ...basis, contract_version: version, simulated: true, phase: 'unarmed', cap_mao: '10',
  reserved_total_mao: '8', a_receipt: a, quote: null, receipt: null, cap_check: null,
}
const quote = {
  ...basis, quote_revision: 'quote_opaque', gift_id: 'paper-two', quantity: '1', virtual_amount_mao: '2',
}
const denial = { status: 'BLOCKED', reason: 'mock_daily_gift_limit', amount_mao: '1', before_mao: '10', after_mao: '10' }
const quoted = { ...state, phase: 'quoted', quote }
const confirmed = { ...state, phase: 'confirmed', receipt: b, reserved_total_mao: '10' }

test('only a positive exact server marker opts into the dedicated Lab UI', () => {
  assert.equal(isMockMaoLabLogin({ mock_mao_lab: true }), true)
  assert.equal(isMockMaoLabLogin({ room: {}, binding: {}, platform: 'mock' }), false)
  assert.equal(isMockMaoLabLogin({ mock_observer: { mode: 'agent_bridge' } }), false)
  assert.equal(isMockMaoLabLogin({ mock_execution_demo: true }), false)
  assert.equal(isMockMaoLabLogin(Object.create({ mock_mao_lab: true })), false)
  for (const value of [{ mock_mao_lab: false }, { mock_mao_lab: 1 }, { mock_mao_lab: true, owner: true }]) {
    assert.throws(() => isMockMaoLabLogin(value))
  }
})

test('unarmed snapshot displays seeded A as 8 within 10, never fills missing evidence', () => {
  const parsed = decodeMockMaoLabState(state)
  assert.equal(parsed.total, 8n)
  assert.equal(parsed.cap, 10n)
  assert.equal(parsed.aReceipt.status, 'UNKNOWN_TIMEOUT')
  assert.equal(formatMockMao(parsed.aReceipt.virtual_reserved_mao), '8 模拟毛（不扣款）')
  assert.equal(parsed.receipt, null)
  assert.equal(parsed.capCheck, null)
  for (const value of [
    { ...state, a_receipt: null }, { ...state, a_receipt: { ...a, virtual_reserved_mao: undefined } },
    { ...state, a_receipt: { ...a, virtual_reserved_mao: 8 } },
    { ...state, a_receipt: { ...a, virtual_reserved_mao: '0' } },
    { ...state, a_receipt: { ...a, status: 'CONFIRMED' } },
    { ...state, simulated: false }, { ...state, reserved_total_mao: '08' },
    { ...state, amount_unit: 'CNY_CENT' }, { ...state, cap_mao: '010' }, { ...state, token: 'omitted' },
  ]) assert.throws(() => decodeMockMaoLabState(value))
})

test('B requires the fixed, bounded quote and a fresh review before sending only exact fields', () => {
  const snapshot = decodeMockMaoLabState(quoted)
  assert.equal(snapshot.quote?.virtual_amount_mao, 2n)
  assert.equal(stageMockMaoQuote(snapshot, 30, 29), null)
  assert.equal(stageMockMaoQuote(snapshot, 30, 18030), null)
  assert.equal(stageMockMaoQuote(decodeMockMaoLabState(state), 30, 30), null)
  const ticket = stageMockMaoQuote(snapshot, 30, 107)
  assert.ok(ticket)
  assert.deepEqual(mockMaoConfirmation(ticket, 18029), { contract_version: version, quote_revision: 'quote_opaque' })
  assert.equal(mockMaoConfirmation(ticket, 18030), null)
  for (const value of [
    { ...quoted, phase: 'armed' },
    { ...quoted, quote: { ...quote, quantity: '02' } },
    { ...quoted, quote: { ...quote, virtual_amount_mao: '3' } },
    { ...quoted, quote: { ...quote, virtual_amount_mao: 2 } },
    { ...quoted, quote: { ...quote, account: 'fixture' } },
  ]) assert.throws(() => decodeMockMaoLabState(value))
})

test('C denial requires a confirmed B and exact unchanged shared arithmetic', () => {
  const c = { ...confirmed, phase: 'cap_denied', cap_check: denial }
  assert.equal(decodeMockMaoLabState(confirmed).capCheck, null)
  assert.deepEqual(decodeMockMaoLabState(c).capCheck, { amount: 1n, before: 10n, after: 10n })
  for (const value of [
    { ...state, cap_check: denial }, { ...c, cap_check: { ...denial, after_mao: '11' } },
    { ...c, receipt: { ...b, execution_id: a.execution_id } }, { ...c, reserved_total_mao: '8' },
    { ...c, receipt: { ...b, status: 'PENDING' } }, { ...c, quote },
    { ...c, cap_check: { ...denial, status: 'CONFIRMED' } },
  ]) assert.throws(() => decodeMockMaoLabState(value))
})

test('B pending or unknown still occupies 2; an explicit failed row is the only zero B', () => {
  for (const [phase, status] of [['pending', 'PENDING'], ['unknown', 'UNKNOWN_TIMEOUT']]) {
    const input = { ...confirmed, phase, receipt: { ...b, status } }
    assert.equal(decodeMockMaoLabState(input).total, 10n)
    assert.throws(() => decodeMockMaoLabState({ ...input, receipt: { ...input.receipt, virtual_reserved_mao: '0' } }))
  }
  const failed = { ...state, phase: 'failed', receipt: { ...b, status: 'FAILED', virtual_reserved_mao: '0' } }
  assert.equal(decodeMockMaoLabState(failed).receipt?.virtual_reserved_mao, 0n)
  assert.equal(decodeMockMaoLabState(failed).total, 8n)
})
