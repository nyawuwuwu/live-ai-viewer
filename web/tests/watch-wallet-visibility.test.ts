import assert from 'node:assert/strict'
import test from 'node:test'
import { createWalletVisibility } from '../src/watchWalletVisibility.ts'

test('wallet is initially concealed until the owner panel is visible', () => {
  const view = createWalletVisibility()
  assert.equal(view.begin(), undefined)
  assert.equal(view.accepts(undefined), false)
  view.show()
  assert.equal(view.accepts(view.begin()), true)
})

test('wallet fetch begun while visible cannot republish after hiding and reopening', () => {
  const view = createWalletVisibility()
  view.show()
  const oldVisibleRequest = view.begin()
  view.hide()
  assert.equal(view.accepts(oldVisibleRequest), false)
  view.show()
  assert.equal(view.accepts(oldVisibleRequest), false)
  assert.equal(view.accepts(view.begin()), true)
})

test('silent poll and retries begun while hidden cannot leak after returning', () => {
  const view = createWalletVisibility()
  view.show()
  view.hide()
  const backgroundRequest = view.begin()
  const retriedInBackground = view.begin()
  view.show()
  assert.equal(view.accepts(backgroundRequest), false)
  assert.equal(view.accepts(retriedInBackground), false)
  const reopened = view.begin()
  assert.equal(view.accepts(reopened), true)
  view.hide()
  view.show()
  assert.equal(view.accepts(reopened), false)
})
