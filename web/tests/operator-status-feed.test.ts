import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ApiError } from '../src/api.ts'
import type { OperatorApi, OperatorNotice, ViewerStatus } from '../src/api.ts'
import { startOperatorStatusFeed } from '../src/operatorStatusFeed.ts'
import type { OperatorHealth } from '../src/operatorStatusFeed.ts'

class Clock {
  #now = 0
  #id = 0
  pending = new Map<number, { operation: () => void, time: number }>()
  now = () => this.#now
  schedule = (operation: () => void, delay: number) => {
    const id = ++this.#id
    this.pending.set(id, { operation, time: this.#now + delay })
    return id
  }
  cancel = (id: number) => { this.pending.delete(id) }
  async to(ts: number) {
    for (let guard = 0; ; guard++) {
      assert.ok(guard < 100, 'timer did not make progress')
      const due = [...this.pending].sort((a, b) => a[1].time - b[1].time)[0]
      if (!due || due[1].time > ts) break
      this.#now = due[1].time
      this.pending.delete(due[0])
      due[1].operation()
      await settled()
    }
    this.#now = ts
    await settled()
  }
}

async function settled() {
  for (let n = 0; n < 8; n++) await Promise.resolve()
}

function setup() {
  const clock = new Clock()
  const reads: number[] = []
  const health: OperatorHealth[] = []
  const streams: ReturnType<typeof opening>[] = []
  const statuses: ViewerStatus[] = []
  let maxActive = 0
  let active = 0
  let blockedRead: ReturnType<typeof Promise.withResolvers<ViewerStatus>> | undefined
  let failure: ApiError | undefined
  const api: Pick<OperatorApi, 'get' | 'watchEvents'> = {
    async get<T>(path: string, signal?: AbortSignal) {
      assert.equal(path, '/v1/status')
      assert.ok(!signal?.aborted)
      reads.push(clock.now())
      if (failure) throw failure
      if (blockedRead) return await blockedRead.promise as T
      return { room_id: 'fake_room' } as T
    },
    async watchEvents(notice, signal) {
      const stream = opening(notice, signal)
      streams.push(stream)
      maxActive = Math.max(maxActive, ++active)
      try { await stream.done.promise } finally { active -= 1 }
    },
  }
  const feed = startOperatorStatusFeed(api, {
    status: value => statuses.push(value), health: h => health.push(h),
  }, clock)
  return {
    feed, clock, reads, health, statuses, streams, concurrent: () => maxActive,
    setFailure(error: ApiError) { failure = error },
    block() { blockedRead = Promise.withResolvers<ViewerStatus>(); return blockedRead },
    clearBlock() { blockedRead = undefined },
  }
}

function opening(notice: (n: OperatorNotice) => void, signal?: AbortSignal) {
  const done = Promise.withResolvers<void>()
  signal?.addEventListener('abort', done.resolve, { once: true })
  return { done, emit: notice, signal }
}

test('active stream does not legacy-poll; notices and manual actions coalesce into serialized reads', async () => {
  const h = setup()
  await h.clock.to(0)
  const first = h.streams[0]!
  const pending = h.block()
  first.emit({ kind: 'snapshot' })
  first.emit({ kind: 'change', kinds: ['room_changed'] })
  first.emit({ kind: 'change', kinds: ['safety_changed', 'binding_changed'] })
  h.feed.refresh()
  await h.clock.to(4500)
  assert.deepEqual(h.reads, [0])
  h.clearBlock()
  pending.resolve({} as ViewerStatus)
  await settled()
  assert.deepEqual(h.reads, [0, 4500])
  first.emit({ kind: 'change', kinds: ['proposal_recorded', 'steer_ready'] })
  await h.clock.to(9000)
  assert.deepEqual(h.reads, [0, 4500])
  first.emit({ kind: 'heartbeat' })
  await h.clock.to(10_000)
  assert.deepEqual(h.reads, [0, 4500, 9000])
  first.done.resolve()
  await settled()
  await h.clock.to(10_999)
  assert.equal(h.streams.length, 1)
  await h.clock.to(11_000)
  assert.equal(h.streams.length, 2)
  assert.equal(h.concurrent(), 1)
  h.feed.close()
  await h.clock.to(30_000)
  assert.equal(h.clock.pending.size, 0)
  assert.ok(h.streams[1]?.signal?.aborted)
})

test('old server uses the original 4 second polling fallback only for one login', async () => {
  const h = setup()
  await h.clock.to(0)
  h.streams[0]!.done.reject(new ApiError(200, 'stream_unsupported'))
  await settled()
  await h.clock.to(12_000)
  assert.deepEqual(h.reads, [4000, 8000, 12_000])
  assert.equal(h.streams.length, 1)
  assert.deepEqual(h.health, ['ready', 'ready', 'ready'])
  h.feed.close()
})

test('transient 408/network and repeated early EOF retry with bounded backoff', async () => {
  const h = setup()
  await h.clock.to(0)
  h.streams[0]!.done.reject(new ApiError(408, 'stream_request_failed'))
  await settled()
  await h.clock.to(7999)
  assert.deepEqual(h.reads, [4000])
  await h.clock.to(8000)
  h.streams[1]!.done.reject(new ApiError(0, 'network_unavailable'))
  await settled()
  await h.clock.to(24_000)
  const third = h.streams[2]!
  third.emit({ kind: 'snapshot' })
  third.done.resolve()
  await settled()
  await h.clock.to(55_999)
  assert.equal(h.streams.length, 3)
  await h.clock.to(56_000)
  assert.equal(h.streams.length, 4)
  assert.equal(h.concurrent(), 1)
  h.feed.close()
})

test('authorization rejection is terminal in either channel and cancels the other', async () => {
  for (const deniedFrom of ['stream', 'read']) {
    const h = setup()
    await h.clock.to(0)
    if (deniedFrom === 'stream') {
      h.streams[0]!.done.reject(new ApiError(401, 'stream_request_failed'))
    } else {
      h.setFailure(new ApiError(403, 'authority_denied'))
      h.streams[0]!.emit({ kind: 'snapshot' })
    }
    await settled()
    assert.deepEqual(h.health, ['denied'])
    const reads = [...h.reads]
    h.feed.refresh()
    await h.clock.to(120_000)
    assert.equal(h.streams.length, 1)
    assert.ok(h.streams[0]?.signal?.aborted)
    assert.deepEqual(reads, h.reads)
    assert.equal(h.clock.pending.size, 0)
  }
})

test('close before initial tick opens no stream; close during a read suppresses stale state', async () => {
  const h = setup()
  h.feed.close()
  await h.clock.to(10_000)
  assert.equal(h.streams.length, 0)
  const next = setup()
  await next.clock.to(0)
  const pending = next.block()
  next.streams[0]!.emit({ kind: 'snapshot' })
  next.feed.close()
  pending.resolve({} as ViewerStatus)
  await next.clock.to(10_000)
  assert.deepEqual(next.health, [])
  assert.deepEqual(next.statuses, [])
  assert.ok(next.streams[0]?.signal?.aborted)
})
