import type { ViewerStatus } from './api'

const bridgeMode = 'agent_bridge_read_only'
const active = new Set<string>(['starting', 'waiting_for_join', 'observing'])
const standaloneStates = new Set<string>(['starting', 'observing', 'finished', 'paused', 'unavailable'])
const labels = {
  starting: '准备读取',
  waiting_for_join: '等待代理加入',
  observing: '正在观察',
  finishing: '正在确认观察结束',
  finished: '观察已完成',
  paused: '观察已暂停',
  stopped: '观察已停止',
  unavailable: '观察不可用',
} as const

type ObserverState = keyof typeof labels
type OptionalStatus = Pick<ViewerStatus, 'mock_observer' | 'mock_observer_mode' | 'agent_rpc_enabled' | 'safety'>
export type ObservationView = {
  mode: 'bridge' | 'standalone' | 'unknown'
  state: ObserverState | null
  label: string
  canInvite: boolean
  pauseAction: 'pause_observation' | 'disable_preview' | null
}

/** Interpret only known, own JSON fields; an older status without either field stays unchanged. */
export function dashboardObservation(status: OptionalStatus): ObservationView | null {
  const hasState = Object.hasOwn(status, 'mock_observer')
  const hasMode = Object.hasOwn(status, 'mock_observer_mode')
  if (!hasState && !hasMode) return null
  const state = hasState && typeof status.mock_observer === 'string'
    && Object.hasOwn(labels, status.mock_observer) ? status.mock_observer as ObserverState : null
  const mode = !hasMode ? 'standalone' : status.mock_observer_mode === bridgeMode ? 'bridge' : 'unknown'
  if (state === null || mode === 'unknown' || (mode === 'standalone' && !standaloneStates.has(state))) {
    return { mode: 'unknown', state: null, label: '观察状态不明', canInvite: false, pauseAction: null }
  }
  const available = status.safety.paused === false
  const inProgress = active.has(state)
  const canStop = inProgress || (mode === 'bridge' && state === 'finishing')
  return {
    mode,
    state,
    label: labels[state],
    canInvite: mode === 'bridge' && available && status.agent_rpc_enabled === true
      && (inProgress || state === 'finished'),
    pauseAction: !available ? null : canStop ? 'pause_observation'
      : mode === 'bridge' && state === 'finished' ? 'disable_preview' : null,
  }
}
