import assert from 'node:assert/strict'
import test from 'node:test'
import { confirmedInteractionRequest, currentInteractionDraft, toggleInteractionDraft,
  type DraftContext, type DraftWatch } from '../src/interactionDraft.ts'

const now = 1000
const outputs = {chat: false, gift: false, once: 10, daily: 20, used: 2, day: '2026-12-19', revision: 3}
const opening: DraftWatch = {
  id: 'run-42', room: '42', source: 'page', status: 'room_unverified', exact_room: false,
  delivery_room_epoch: 7, logged_in: true, allowed: false, can_write: false,
  runner: {phase: 'idle'}, outputs,
}
const idle = {...opening, id: '', source: '', room: '', status: 'idle', delivery_room_epoch: 0}
const viewing = {...opening, status: 'playing', exact_room: true, delivery_room_epoch: 8}
const live = {...viewing, allowed: true, can_write: true,
  owner_message: {run: 'owned-agent-1', available: true}, runner: {phase: 'running'}}
const context = (watch: DraftWatch, overrides?: Partial<DraftContext>): DraftContext =>
  ({room: '42', watch, startedId: '', starting: false, blocked: false, ...overrides})

test('idle draft binds only to this UI’s start ACK; preview never activates it', () => {
  let draft = toggleInteractionDraft(null, context(idle), 'chat', now)
  draft = toggleInteractionDraft(draft, context(idle), 'gift', now)
  assert.deepEqual(draft && [draft.chat, draft.gift, draft.id], [true, true, ''])
  assert.equal(currentInteractionDraft(draft, context(opening), now), null)
  const mismatched = context(opening, {startedId: 'another-watch', starting: true})
  assert.equal(currentInteractionDraft(draft, mismatched, now)?.id, '')
  assert.equal(confirmedInteractionRequest(draft, mismatched, now), null)
  draft = currentInteractionDraft(draft, context(opening, {startedId: opening.id, starting: true}), now)
  assert.equal(draft?.id, opening.id)
  draft = currentInteractionDraft(draft, context(viewing), now)
  assert.ok(draft)
  assert.equal(confirmedInteractionRequest(draft, context(viewing), now), null)
  assert.equal(confirmedInteractionRequest(draft, context({...viewing, allowed: true, can_write: true}), now), null)
  assert.deepEqual(confirmedInteractionRequest(draft, context(live), now), {
    id: 'run-42', revision: 3, chat: true, gift: true,
    confirmation: {room: '42', run: 'owned-agent-1', room_epoch: 8,
      budget: {once: 10, daily: 20, used: 2, day: '2026-12-19'}},
  })
})

test('pending selection is allowed during room confirmation but never in share mode', () => {
  const waiting = context(opening, {starting: true})
  assert.ok(toggleInteractionDraft(null, waiting, 'gift', now)?.gift)
  const shared = context({...opening, source: 'share'})
  assert.equal(toggleInteractionDraft(null, shared, 'gift', now), null)
  const invalidRoom = context(idle, {room: ''})
  assert.equal(toggleInteractionDraft(null, invalidRoom, 'chat', now), null)
})

test('draft invalidates after stopping, source/room/run/login/risk changes or expiry', () => {
  const draft = toggleInteractionDraft(null, context(live), 'gift', now)
  assert.ok(draft)
  for (const changed of [
    context(idle),
    context({...live, id: 'other-watch'}),
    context({...live, room: '43'}, {room: '43'}),
    context({...live, source: 'share'}),
    context({...live, exact_room: false, delivery_room_epoch: 9}),
    context({...live, delivery_room_epoch: 10}),
    context({...live, logged_in: false}),
    context({...live, status: 'offline'}),
    context({...live, owner_message: {run: 'replacement-agent', available: true}}),
    context({...live, owner_message: {run: '', available: false}}),
    context({...live, outputs: {...outputs, revision: 4}}),
    context({...live, outputs: {...outputs, used: 3}}),
    context(live, {blocked: true}),
  ]) assert.equal(currentInteractionDraft(draft, changed, now), null)
  assert.equal(currentInteractionDraft(draft, context(live), draft.expiresAt), null)
})

test('gift cannot activate out of budget or with previous UNKNOWN', () => {
  for (const bad of [
    {...outputs, once: 0}, {...outputs, used: 20}, {...outputs, budget_unavailable: true},
    {...outputs, gift_history: [{delivery: 'unknown'}]},
  ]) {
    const ctx = context({...live, outputs: bad})
    const draft = toggleInteractionDraft(null, ctx, 'gift', now)
    assert.equal(confirmedInteractionRequest(draft, ctx, now), null)
  }
  const chat = toggleInteractionDraft(null, context(live), 'chat', now)
  assert.deepEqual(confirmedInteractionRequest(chat, context(live), now)?.confirmation.budget, null)
  assert.equal(toggleInteractionDraft(chat, context(live), 'chat', now), null)
})
