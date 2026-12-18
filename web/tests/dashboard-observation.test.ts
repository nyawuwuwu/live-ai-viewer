import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { ViewerStatus } from '../src/api.ts'
import { dashboardObservation } from '../src/dashboardObservation.ts'

type ObservationStatus = Parameters<typeof dashboardObservation>[0]
const safety: ViewerStatus['safety'] = {
  execution_mode: 'proposal_only', paused: false, platform_writes_enabled: false,
}
const legacy: ObservationStatus = { agent_rpc_enabled: true, safety }
const bridge = (state: unknown, overrides: Partial<ObservationStatus> = {}): ObservationStatus => ({
  ...legacy, mock_observer_mode: 'agent_bridge_read_only', mock_observer: state, ...overrides,
})

test('a normal legacy status is not an observer, including inherited fields', () => {
  assert.equal(dashboardObservation(legacy), null)
  assert.equal(dashboardObservation({ ...legacy, agent_rpc_enabled: false }), null)
  assert.equal(dashboardObservation(Object.assign(Object.create({
    mock_observer: 'finished', mock_observer_mode: 'agent_bridge_read_only',
  }), legacy)), null)
})

test('only an enabled bridge can issue invitations during observation or for a finished preview', () => {
  for (const state of ['starting', 'waiting_for_join', 'observing']) {
    assert.equal(dashboardObservation(bridge(state))?.pauseAction, 'pause_observation')
    assert.equal(dashboardObservation(bridge(state))?.canInvite, true)
  }
  assert.deepEqual(dashboardObservation(bridge('finished')), {
    mode: 'bridge', state: 'finished', label: '观察已完成', canInvite: true, pauseAction: 'disable_preview',
  })
  for (const enabled of [false, undefined]) {
    assert.equal(dashboardObservation(bridge('finished', { agent_rpc_enabled: enabled }))?.canInvite, false)
  }
})

test('a finishing bridge permits pause but no invite until closure is verified', () => {
  assert.deepEqual(dashboardObservation(bridge('finishing')), {
    mode: 'bridge', state: 'finishing', label: '正在确认观察结束',
    canInvite: false, pauseAction: 'pause_observation',
  })
  assert.equal(dashboardObservation(bridge('finishing', { safety: { ...safety, paused: true } }))?.pauseAction, null)
  assert.equal(dashboardObservation(bridge('finished'))?.canInvite, true)
})

test('terminal states and paused safety never reopen a bridge or resume a fixture', () => {
  for (const state of ['stopped', 'paused', 'unavailable']) {
    const view = dashboardObservation(bridge(state))
    assert.equal(view?.canInvite, false)
    assert.equal(view?.pauseAction, null)
  }
  for (const state of ['observing', 'finished']) {
    const view = dashboardObservation(bridge(state, { safety: { ...safety, paused: true } }))
    assert.equal(view?.canInvite, false)
    assert.equal(view?.pauseAction, null)
  }
})

test('the older standalone observer can stop but never accepts an invite or resumes', () => {
  const make = (mock_observer: string) => dashboardObservation({ ...legacy, mock_observer })
  assert.equal(make('observing')?.mode, 'standalone')
  assert.equal(make('observing')?.pauseAction, 'pause_observation')
  assert.equal(make('finished')?.canInvite, false)
  assert.equal(make('finished')?.pauseAction, null)
  assert.equal(make('paused')?.pauseAction, null)
})

test('bridge-only phases without an explicit mode cannot appear as standalone', () => {
  for (const state of ['waiting_for_join', 'finishing', 'stopped']) {
    const unknown = dashboardObservation({ ...legacy, mock_observer: state })
    assert.deepEqual(unknown, { mode: 'unknown', state: null, label: '观察状态不明', canInvite: false, pauseAction: null })
    assert.equal(dashboardObservation(bridge(state))?.state, state)
  }
})

test('unknown optional JSON values fail closed and are never interpolated into labels', () => {
  for (const untrusted of [
    { mock_observer: 'finished', mock_observer_mode: null },
    { mock_observer: 'finished', mock_observer_mode: 'future-feature' },
    { mock_observer_mode: 'agent_bridge_read_only' },
    { mock_observer: null }, { mock_observer: undefined },
    { mock_observer: 'toString' }, { mock_observer: '__proto__' },
    { mock_observer: ' Observing ' }, { mock_observer: ['observing'] }, { mock_observer: 1 },
  ]) {
    assert.deepEqual(dashboardObservation({ ...legacy, ...untrusted }), {
      mode: 'unknown', state: null, label: '观察状态不明', canInvite: false, pauseAction: null,
    })
  }
})
