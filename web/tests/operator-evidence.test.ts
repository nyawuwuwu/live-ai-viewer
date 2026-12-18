import assert from 'node:assert/strict'
import { test } from 'node:test'
import { agentConnectionFacts, modelDraftAcknowledgement, modelDraftSnapshot } from '../src/operatorEvidence.ts'

const initial = {
  provider: 'fake', model: 'fake', effective_mode: 'text_only',
  draft_provider: 'fake', external_connection_enabled: false, applied: false,
  revision: 0, persistence: 'private_local_draft',
  perception: {
    mode: 'text_only', vision_enabled: false, fallback_to_asr: false,
    frame_interval_sec: 4, frame_diff_threshold: 0.06, vad_min_clip_sec: 2,
    vad_max_clip_sec: 12, vad_silence_ms: 700,
  },
}

test('canonical model snapshot keeps editable and actual values separate without deriving a write at revision zero', () => {
  assert.deepEqual(modelDraftSnapshot(initial), initial)
  const choice = { ...initial, revision: 8, persistence: 'process_only',
    draft_provider: 'openai_compat', perception: { ...initial.perception, mode: 'omni_direct' } }
  const observed = modelDraftAcknowledgement(choice, 7)
  assert.deepEqual(observed, choice)
  assert.equal(observed.provider, 'fake')
  assert.equal(observed.effective_mode, 'text_only')
  assert.equal(observed.applied, false)
})

test('model reports with missing or contradictory facts are not canonical acknowledgements', () => {
  const cases = [
    null, [], {}, { ...initial, revision: '1' }, { ...initial, revision: 2 ** 53 }, { ...initial, revision: -1 },
    { ...initial, draft_provider: 'anthropic_messages' }, { ...initial, draft_provider: 'constructor' },
    { ...initial, persistence: null }, { ...initial, model: 'proxy' }, { ...initial, provider: 'openai_compat' },
    { ...initial, effective_mode: 'omni_direct' }, { ...initial, external_connection_enabled: true },
    { ...initial, applied: true }, { ...initial, perception: null },
    { ...initial, perception: { ...initial.perception, mode: null } },
    { ...initial, perception: { ...initial.perception, vision_enabled: 'false' } },
    { ...initial, perception: { ...initial.perception, frame_interval_sec: Infinity } },
    { ...initial, perception: { ...initial.perception, frame_diff_threshold: NaN } },
    { ...initial, perception: { ...initial.perception, vad_min_clip_sec: 15 } },
    { ...initial, perception: { ...initial.perception, vad_silence_ms: 13.5 } },
  ]
  for (const value of cases) assert.throws(() => modelDraftSnapshot(value))
  assert.throws(() => modelDraftAcknowledgement(initial, 0))
  assert.throws(() => modelDraftAcknowledgement({ ...initial, revision: 3 }, 1))
})

const status = {
  platform: 'mock', room_id: 'synthetic', room: { platform: 'mock', room_id: 'synthetic' },
  agent_rpc_enabled: true,
  binding: { bound: false, joined: false, invite_pending: true, lease_remaining_sec: 0 },
}
const bound = { bound: true, joined: false, lease_remaining_sec: 160 }
const joined = { ...bound, joined: true }
const unavailable = { rpc: 'unavailable', lease: 'unavailable', room: 'unavailable' }

test('an invitation, a lease and room membership mean different things', () => {
  assert.deepEqual(agentConnectionFacts({ ...status, agent_rpc_enabled: false }, true),
    { rpc: 'disabled', lease: 'unbound', room: 'not_joined' })
  assert.deepEqual(agentConnectionFacts(status, true), { rpc: 'enabled', lease: 'unbound', room: 'not_joined' })
  assert.deepEqual(agentConnectionFacts({ ...status, binding: bound }, true),
    { rpc: 'enabled', lease: 'bound', room: 'not_joined' })
  assert.deepEqual(agentConnectionFacts({ ...status, binding: joined }, true),
    { rpc: 'enabled', lease: 'bound', room: 'joined' })
  assert.deepEqual(agentConnectionFacts(status, true), { rpc: 'enabled', lease: 'unbound', room: 'not_joined' })
})

test('offline, missing, mis-scoped, malformed, stale or inconsistent facts never show a positive state', () => {
  assert.deepEqual(agentConnectionFacts({ ...status, binding: joined }, false), unavailable)
  assert.deepEqual(agentConnectionFacts({ ...status, binding: { ...joined, lease_remaining_sec: 600 } }, true),
    { rpc: 'enabled', lease: 'bound', room: 'joined' })
  const cases = [
    null, {}, { ...status, agent_rpc_enabled: undefined }, { ...status, agent_rpc_enabled: 'true', binding: joined },
    { ...status, agent_rpc_enabled: false, binding: joined },
    { ...status, binding: null }, { ...status, binding: { ...bound, joined: 0 } },
    { ...status, binding: { ...status.binding, joined: true } },
    { ...status, binding: { ...joined, lease_remaining_sec: 0 } },
    { ...status, binding: { ...joined, lease_remaining_sec: Infinity } },
    { ...status, binding: { ...joined, lease_remaining_sec: 600.001 } },
    { ...status, room_id: ' ', room: { ...status.room, room_id: ' ' }, binding: joined },
    { ...status, platform: 'bilibili', binding: joined },
    { ...status, room: { ...status.room, platform: 'bilibili' }, binding: joined },
    { ...status, room: { ...status.room, room_id: 'other' }, binding: joined },
  ]
  for (const candidate of cases) assert.deepEqual(agentConnectionFacts(candidate, true), unavailable)
})
