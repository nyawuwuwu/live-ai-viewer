import assert from 'node:assert/strict'
import test from 'node:test'
import { autoChatStartBody, autoChatTerminal, decodeAutoChatState } from '../src/mockMaoAutoChat.ts'

const ready = {
  contract_version: 'mock-demo-auto-chat-v1', simulated: true, phase: 'ready', run_revision: 'f'.repeat(48),
  decision_cooldown_sec: 15, priority_ttl_sec: 30, min_message_interval_sec: 60,
  counts: { ordinary_events: 0, ordinary_model_calls: 0, model_calls: 0, idle_mentions: 0,
    silences: 0, confirmed: 0, rate_limited: 0 },
}
const completed = { ...ready, phase: 'completed', run_revision: null,
  counts: { ordinary_events: 2, ordinary_model_calls: 1, model_calls: 3, idle_mentions: 2,
    silences: 1, confirmed: 1, rate_limited: 1 } }

test('accepts only the isolated fixed virtual clock contract and a strict one-time start request', () => {
  const state = decodeAutoChatState(ready)
  assert.deepEqual(autoChatStartBody(state, false), {
    contract_version: 'mock-demo-auto-chat-v1', run_revision: 'f'.repeat(48), simulated: true,
  })
  assert.equal(autoChatStartBody(state, true), null)
  assert.equal(autoChatStartBody(null, false), null)
  assert.equal(autoChatStartBody(decodeAutoChatState(completed), false), null)
  assert.deepEqual(decodeAutoChatState(completed).counts, completed.counts)
})

test('running is not complete; stopped, failed and unknown may expose only separately validated partial counts', () => {
  for (const phase of ['running', 'stopped', 'failed', 'unknown'] as const) {
    const observed = decodeAutoChatState({ ...ready, phase, run_revision: null })
    assert.equal(observed.phase, phase)
    assert.equal(autoChatTerminal(observed.phase), phase !== 'running')
    assert.equal(autoChatStartBody(observed, false), null)
  }
  assert.equal(autoChatTerminal('ready'), false)
})

test('fails closed on a foreign response, identity, text, count, expiry, or forged phase', () => {
  for (const input of [
    null, [], { ...ready, simulated: false }, { ...ready, run_revision: 'a'.repeat(48) + '\n' },
    { ...ready, run_revision: null }, { ...ready, phase: 'live' }, { ...completed, run_revision: ready.run_revision },
    { ...ready, decision_cooldown_sec: 60 }, { ...ready, priority_ttl_sec: 15 },
    { ...ready, min_message_interval_sec: 15 }, { ...ready, socket: 'localhost' },
    { ...completed, counts: { ...completed.counts, confirmed: -1 } },
    { ...completed, counts: { ...completed.counts, confirmed: 2 } },
    { ...completed, counts: { ...completed.counts, ordinary_model_calls: 4 } },
    { ...completed, counts: { ...completed.counts, model_calls: 1 } },
    { ...completed, counts: { ...completed.counts, model_calls: 4 } },
    { ...completed, counts: { ...completed.counts, idle_mentions: 1.2 } },
    { ...ready, counts: { ...ready.counts, confirmed: 1 } },
    { ...completed, counts: { ...completed.counts, receipt: 'discard' } },
    { ...completed, text: 'discard' }, { ...completed, provider: 'anything' },
  ]) assert.throws(() => decodeAutoChatState(input), /invalid_auto_mock_chat_state/)
})
