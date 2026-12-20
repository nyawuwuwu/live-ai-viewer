import assert from 'node:assert/strict'
import test from 'node:test'
import { OperatorApi } from '../src/api.ts'
import { acknowledgeDeliveryReceipt, changeDeliveryPermission, giftReviewGate } from '../src/watchDeliveryPermissions.ts'

function fixture() {
  const posts: unknown[] = []
  const api = new OperatorApi('synthetic-operator-for-offline-tests', async (path, opts) => {
    assert.equal(opts?.method, 'POST')
    posts.push([path, JSON.parse(String(opts?.body))])
    return Response.json({})
  })
  return {api, posts}
}

for (const channel of ['chat', 'gift'] as const) {
  test('revoking ' + channel + ' sends only id and false, ignoring the stale revision and other channel', async () => {
    const {api, posts} = fixture()
    await changeDeliveryPermission(api, 'watch-one', {revision: 2, chat: true, gift: true}, channel)
    assert.deepEqual(posts, [['/v1/watch/permissions/revoke', {id: 'watch-one', [channel]: false}]])
  })

  test('enabling ' + channel + ' uses only the currently displayed revision and both snapshot flags', async () => {
    const {api, posts} = fixture()
    const current = {revision: 8, gift: false, chat: false}
    const other = channel === 'gift' ? 'chat' : 'gift'
    for (const value of [true, false]) {
      current[other] = value
      await changeDeliveryPermission(api, 'watch-one', current, channel)
      assert.deepEqual(posts.at(-1), ['/v1/watch/permissions', {
        id: 'watch-one', revision: 8, [channel]: true, [other]: value,
      }])
    }
  })
}

const receipt = {token: 'synthetic-opaque-review-token', reference:'123456789ABC', day: '2026-12-19', name: '合成礼物',
  unit: 2, quantity: 3, total: 6, delivery: 'unknown' as const}

test('locks while a receipt is in flight, while a receipt needs review, or when its details are unavailable', () => {
  const base = {gift_review_required: true, review_receipt: receipt}
  assert.deepEqual(giftReviewGate(base), {kind: 'receipt', receipt})
  const orphan = {...receipt, delivery: 'pending' as const}
  assert.deepEqual(giftReviewGate({...base, review_receipt: orphan}), {kind: 'receipt', receipt: orphan})
  assert.deepEqual(giftReviewGate({...base, receipt_in_flight: true}), {kind: 'pending'})
  assert.deepEqual(giftReviewGate({gift_review_required: true}), {kind: 'unavailable'})
  for (const damage of [{token: ''}, {total: 7}, {day: ''}, {reference: undefined}, {reference: 'not-an-order'}]) {
    assert.deepEqual(giftReviewGate({...base, review_receipt: {...receipt, ...damage}}), {kind: 'unavailable'})
  }
  assert.deepEqual(giftReviewGate({gift_review_required: false, review_receipt: null}), {kind: 'ready'})
})

test('acknowledgement submits only the shown receipt token and its watch revision, not a grant or refund', async () => {
  const {api, posts} = fixture()
  await acknowledgeDeliveryReceipt(api, 'watch-one', 10, receipt)
  assert.deepEqual(posts, [['/v1/watch/gift-review/ack', {id: 'watch-one', revision: 10, review_token: receipt.token}]])
})
