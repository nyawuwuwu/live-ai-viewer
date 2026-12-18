import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  integrationCopyPending, startIntegrationCopy, subscribeIntegrationCopy,
} from '../src/integrationClipboard.ts'

test('template writes are claimed synchronously and stay single-flight across subscribers', async () => {
  let settle!: (copied: boolean) => void
  const firstObserved: boolean[] = []
  const leave = subscribeIntegrationCopy(() => firstObserved.push(integrationCopyPending()))
  const first = startIntegrationCopy(() => {
    assert.equal(integrationCopyPending(), true)
    assert.equal(startIntegrationCopy(async () => assert.fail('reentrant clipboard write')), undefined)
    return new Promise<boolean>(resolve => { settle = resolve })
  })
  assert.ok(first)
  assert.deepEqual(firstObserved, [true])
  leave()
  const nextObserved: boolean[] = [integrationCopyPending()]
  const unsubscribe = subscribeIntegrationCopy(() => nextObserved.push(integrationCopyPending()))
  try {
    assert.equal(startIntegrationCopy(async () => assert.fail('concurrent clipboard write')), undefined)
    settle(true)
    assert.equal(await first, true)
    assert.deepEqual(firstObserved, [true])
    assert.deepEqual(nextObserved, [true, false])
    const next = startIntegrationCopy(async () => true)
    assert.ok(next)
    assert.equal(await next, true)
    assert.deepEqual(nextObserved, [true, false, true, false])
  } finally {
    unsubscribe()
  }
})

test('no automatic retry; false or a rejected clipboard promise releases the slot', async () => {
  let writes = 0
  assert.equal(await startIntegrationCopy(async () => { writes++; return false }), false)
  assert.equal(integrationCopyPending(), false)
  const rejected = startIntegrationCopy(async () => { writes++; throw new Error('denied') })
  assert.ok(rejected)
  await assert.rejects(rejected, { message: 'denied' })
  assert.equal(integrationCopyPending(), false)
  assert.equal(writes, 2)
})
