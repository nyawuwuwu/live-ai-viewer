export type Mode = 'text_only' | 'asr_plus_vision' | 'omni_direct'
export type DraftProvider = 'fake' | 'openai_compat' | 'gemini_native'
type Persistence = 'private_local_draft' | 'process_only'

export type Perception = {
  mode: Mode
  vision_enabled: boolean
  frame_interval_sec: number
  frame_diff_threshold: number
  vad_min_clip_sec: number
  vad_max_clip_sec: number
  vad_silence_ms: number
  fallback_to_asr: boolean
}

export type ModelDraftSnapshot = {
  provider: 'fake'
  model: 'fake'
  draft_provider: DraftProvider
  perception: Perception
  revision: number
  effective_mode: 'text_only'
  external_connection_enabled: false
  persistence: Persistence
  applied: false
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function inRange(value: unknown, min: number, max: number): value is number {
  return typeof value === 'number' && value >= min && value <= max
}

/** Validate the server's JSON before displaying it as the canonical draft. */
export function modelDraftSnapshot(value: unknown): ModelDraftSnapshot {
  if (!record(value)) throw new Error('Invalid model draft snapshot')
  const { draft_provider, perception, revision, persistence } = value
  if (
    value.provider !== 'fake' || value.model !== 'fake' || value.effective_mode !== 'text_only'
    || value.external_connection_enabled !== false || value.applied !== false
    || (draft_provider !== 'fake' && draft_provider !== 'openai_compat' && draft_provider !== 'gemini_native')
    || (persistence !== 'private_local_draft' && persistence !== 'process_only')
    || !inRange(revision, 0, Number.MAX_SAFE_INTEGER) || !Number.isSafeInteger(revision)
    || !record(perception)
  ) throw new Error('Invalid model draft snapshot')
  const { mode, vision_enabled, fallback_to_asr, frame_interval_sec, frame_diff_threshold,
    vad_min_clip_sec, vad_max_clip_sec, vad_silence_ms } = perception
  if (
    (mode !== 'text_only' && mode !== 'asr_plus_vision' && mode !== 'omni_direct')
    || typeof vision_enabled !== 'boolean' || typeof fallback_to_asr !== 'boolean'
    || !inRange(frame_interval_sec, 0.1, 3600) || !inRange(frame_diff_threshold, 0, 1)
    || !inRange(vad_min_clip_sec, 0.001, 60) || !inRange(vad_max_clip_sec, vad_min_clip_sec, 60)
    || !inRange(vad_silence_ms, 1, 60_000) || !Number.isSafeInteger(vad_silence_ms)
  ) throw new Error('Invalid model draft snapshot')
  return {
    draft_provider, revision, persistence, provider: 'fake', model: 'fake',
    effective_mode: 'text_only', external_connection_enabled: false, applied: false,
    perception: { mode, vision_enabled, fallback_to_asr, frame_interval_sec, frame_diff_threshold,
      vad_min_clip_sec, vad_max_clip_sec, vad_silence_ms },
  }
}

/** A PUT must acknowledge the next revision, not echo the request or an older read. */
export function modelDraftAcknowledgement(value: unknown, prior: number): ModelDraftSnapshot {
  const result = modelDraftSnapshot(value)
  if (result.revision !== prior + 1) throw new Error('Unconfirmed model draft revision')
  return result
}

type AgentConnectionFacts = {
  rpc: 'enabled' | 'disabled' | 'unavailable'
  lease: 'bound' | 'unbound' | 'unavailable'
  room: 'joined' | 'not_joined' | 'unavailable'
}

/** Describe server-side permission only, never the client process or a platform login. */
export function agentConnectionFacts(status: unknown, healthy: boolean): AgentConnectionFacts {
  const unavailable = { rpc: 'unavailable', lease: 'unavailable', room: 'unavailable' } as const
  if (healthy !== true || !record(status) || status.platform !== 'mock'
    || !record(status.room) || status.room.platform !== 'mock'
    || typeof status.room_id !== 'string' || !status.room_id.trim() || status.room.room_id !== status.room_id
    || typeof status.agent_rpc_enabled !== 'boolean' || !record(status.binding)) return unavailable
  const { bound, joined, lease_remaining_sec } = status.binding
  if (typeof bound !== 'boolean' || typeof joined !== 'boolean'
    || !inRange(lease_remaining_sec, 0, 600)
    || bound !== (lease_remaining_sec > 0)
    || (!bound && joined) || (!status.agent_rpc_enabled && bound)) return unavailable
  return {
    rpc: status.agent_rpc_enabled ? 'enabled' : 'disabled',
    lease: bound ? 'bound' : 'unbound',
    room: joined ? 'joined' : 'not_joined',
  }
}
