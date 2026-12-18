export const AUTO_CHAT_PATH = '/v1/mock-mao-lab/auto-chat'
const VERSION = 'mock-demo-auto-chat-v1'
const REVISION = /^[0-9a-f]{48}$/
const PHASES = ['ready', 'running', 'completed', 'stopped', 'unknown', 'failed'] as const
const COUNTS = ['ordinary_events', 'ordinary_model_calls', 'model_calls', 'idle_mentions',
  'silences', 'confirmed', 'rate_limited'] as const

export type AutoChatPhase = typeof PHASES[number]
export type AutoChatCount = typeof COUNTS[number]
export type AutoChatState = Readonly<{
  phase: AutoChatPhase
  revision: string | null
  counts: Readonly<Record<AutoChatCount, number>>
}>

function invalid(): never {
  throw new Error('invalid_auto_mock_chat_state')
}

function record(raw: unknown, keys: readonly string[]): Record<string, unknown> {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)
      || Object.keys(raw).length !== keys.length || !keys.every(key => Object.hasOwn(raw, key))) invalid()
  return raw as Record<string, unknown>
}

export function decodeAutoChatState(raw: unknown): AutoChatState {
  const state = record(raw, ['contract_version', 'simulated', 'phase', 'run_revision', 'counts',
    'decision_cooldown_sec', 'priority_ttl_sec', 'min_message_interval_sec'])
  if (state.contract_version !== VERSION || state.simulated !== true || state.decision_cooldown_sec !== 15
      || state.priority_ttl_sec !== 30 || state.min_message_interval_sec !== 60
      || !PHASES.includes(state.phase as AutoChatPhase)) invalid()
  const phase = state.phase as AutoChatPhase
  const revision = state.run_revision
  if (phase === 'ready'
    ? typeof revision !== 'string' || !REVISION.test(revision)
    : revision !== null) invalid()
  const countData = record(state.counts, COUNTS)
  for (const key of COUNTS) {
    const count = countData[key]
    if (typeof count !== 'number' || !Number.isSafeInteger(count) || count < 0 || count > 1000 || Object.is(count, -0)
        || (phase === 'ready' && count !== 0)) invalid()
  }
  const counts = countData as Record<AutoChatCount, number>
  if (counts.ordinary_model_calls > counts.model_calls || counts.silences > counts.model_calls
      || counts.confirmed + counts.rate_limited > counts.model_calls
      || counts.confirmed > 1 || counts.model_calls > 3) invalid()
  return { phase, revision: revision as string | null, counts: { ...counts } }
}

export function autoChatStartBody(state: AutoChatState | null, alreadyAttempted: boolean) {
  if (alreadyAttempted || state?.phase !== 'ready' || state.revision === null) return null
  return { contract_version: VERSION, run_revision: state.revision, simulated: true } as const
}

export function autoChatTerminal(phase: AutoChatPhase): boolean {
  return phase !== 'ready' && phase !== 'running'
}
