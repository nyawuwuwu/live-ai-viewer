import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError } from '../src/api.ts'
import { beginQuickWatch, watchRoomNumber, type CompanionMode } from '../src/watchQuickStart.ts'

const room = '42'
const id = 'watch-one'
const ready = {id, room, source: 'page', status: 'playing', ready: true, exact_room: true}
const opening = {...ready, status: 'opening', ready: false, exact_room: false}

function fixture(states: unknown[] = [ready], overrides: Record<string, () => unknown> = {}) {
  const posts: [string, unknown][] = []
  let polls = 0
  const api = {
    get<T>(_path: string): Promise<T> {
      return Promise.resolve(states[Math.min(polls++, states.length - 1)] as T)
    },
    async post<T>(path: string, body: unknown): Promise<T> {
      posts.push([path, body])
      if (overrides[path]) return await overrides[path]() as T
      return (path === '/v1/watch/start' ? {id} : {}) as T
    },
  }
  return {api, posts, polls: () => polls}
}

test('normalizes supported room identifiers without accepting another origin', () => {
  for (const raw of ['42', ' live.bilibili.com/42 ', 'https://live.bilibili.com/42/?from=test']) {
    assert.equal(watchRoomNumber(raw), room)
  }
  for (const raw of ['42/extra', 'https://live.bilibili.com@other.test/42', '022', '9223372036854775808']) {
    assert.equal(watchRoomNumber(raw), '')
  }
})

for (const kind of ['codex', 'agy', 'api'] as const) {
  test('waits for the same room then launches only ' + kind + ' without enabling permissions', async () => {
    const f = fixture([opening, ready])
    const stages: string[] = []
    const task = beginQuickWatch(f.api, {room, kind}, stage => stages.push(stage), {pollMs: 0})
    await task.done
    assert.deepEqual(stages, ['waiting', 'launching'])
    assert.equal(f.polls(), 2)
    assert.deepEqual(f.posts, [
      ['/v1/watch/start', {source: 'page', room}],
      ['/v1/watch/client', {id, room, kind}],
    ])
  })
}

const request = {room, kind: 'api' as CompanionMode}
for (const altered of [{room: '43'}, {id: 'other'}, {exact_room: false}, {source: 'share'}, {status: 'verify'}]) {
  test('does not launch after wrong session/room or verification: ' + JSON.stringify(altered), async () => {
    const f = fixture([{...ready, ...altered}])
    await assert.rejects(beginQuickWatch(f.api, request, () => {}).done)
    assert.deepEqual(f.posts.map(([path]) => path), ['/v1/watch/start'])
  })
}

test('wait timeout has no client launch or writer permission side effect', async () => {
  const f = fixture([opening])
  await assert.rejects(beginQuickWatch(f.api, request, () => {}, {deadlineMs: 25, pollMs: 3}).done, /超时/)
  assert.deepEqual(f.posts.map(([path]) => path), ['/v1/watch/start'])
})


test('logout hold aborts the ready read, never launches, and retains an explicit stop', async () => {
  const f = fixture()
  let readEntered!: (signal: AbortSignal) => void
  let release!: (state: typeof ready) => void
  const reading = new Promise<AbortSignal>(resolve => {readEntered = resolve})
  const lateResponse = new Promise<typeof ready>(resolve => {release = resolve})
  const api = {...f.api, get: <T>(_path: string, signal?: AbortSignal) => {
    readEntered(signal!)
    return lateResponse as Promise<T> // Deliberately ignores transport cancellation
  }}
  const stages: string[] = []
  const job = beginQuickWatch(api, request, stage => stages.push(stage))
  const signal = await reading
  job.holdForLogout()
  assert.equal(signal.aborted, true)
  release(ready)
  let finished = false
  void job.done.then(() => {finished = true})
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(finished, false)
  assert.deepEqual(stages, ['waiting', 'held'])
  assert.deepEqual(f.posts, [['/v1/watch/start', {source:'page', room}]])
  job.holdForLogout()
  job.cancel()
  await job.done
  assert.deepEqual(f.posts.slice(1), [['/v1/watch/stop', {id}]])
  assert.deepEqual(stages, ['waiting', 'held', 'cancelling'])
})

test('logout before the start acknowledgement never polls or launches, but can stop the exact late watch', async () => {
  let started!: (value: {id:string}) => void
  const result = new Promise<{id:string}>(resolve => {started = resolve})
  const f = fixture([ready], {'/v1/watch/start': () => result})
  const job = beginQuickWatch(f.api, request, () => {})
  job.holdForLogout()
  started({id})
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(f.polls(), 0)
  assert.deepEqual(f.posts.map(([path]) => path), ['/v1/watch/start'])
  job.cancel()
  await job.done
  assert.deepEqual(f.posts.slice(1), [['/v1/watch/stop', {id}]])
})

test('stop before the start acknowledgement cleans up only that late session', async () => {
  let complete!: (id: {id: string}) => void
  const deferred = new Promise<{id: string}>(resolve => { complete = resolve })
  const f = fixture([ready], {'/v1/watch/start': () => deferred})
  const job = beginQuickWatch(f.api, request, () => {})
  job.cancel()
  complete({id})
  await job.done
  assert.deepEqual(f.posts, [
    ['/v1/watch/start', {source: 'page', room}],
    ['/v1/watch/stop', {id}],
  ])
})

test('stop during a client launch is immediate and does not stop a replacement session', async () => {
  let launched!: () => void
  let complete!: () => void
  const pending = new Promise<void>(resolve => { complete = resolve })
  const f = fixture([ready], {
    '/v1/watch/client': () => { launched(); return pending },
    '/v1/watch/stop': () => { throw new ApiError(409, 'stale') },
  })
  const start = new Promise<void>(resolve => { launched = resolve })
  const job = beginQuickWatch(f.api, request, () => {})
  await start
  job.cancel()
  assert.deepEqual(f.posts.at(-1), ['/v1/watch/stop', {id}])
  complete()
  await job.done
  assert.equal(f.posts.filter(([route]) => route === '/v1/watch/stop').length, 1)
})

test('a lost client response clears its owned session instead of claiming success', async () => {
  const f = fixture([ready], {'/v1/watch/client': () => { throw new ApiError(0, 'request_timeout') }})
  await assert.rejects(beginQuickWatch(f.api, request, () => {}).done, /已停止本次观看/)
  assert.deepEqual(f.posts.at(-1), ['/v1/watch/stop', {id}])
})

test('unconfirmed shutdown blocks quick start and advises checking the old viewer', async () => {
  const fail = () => { throw new ApiError(503, 'stop_unconfirmed') }
  const f = fixture([ready], {'/v1/watch/start': fail})
  await assert.rejects(beginQuickWatch(f.api, request, () => {}).done, /请先确认窗口已关闭/)
  assert.deepEqual(f.posts, [['/v1/watch/start', {source:'page', room}]])
  assert.equal(f.polls(), 0)
})

test('unconfirmed cleanup after a lost client launch cannot report a stopped result', async () => {
  const f = fixture([ready], {
    '/v1/watch/client': () => { throw new ApiError(0, 'request_timeout') },
    '/v1/watch/stop': () => { throw new ApiError(503, 'stop_unconfirmed') },
  })
  await assert.rejects(beginQuickWatch(f.api, request, () => {}).done, /尚未确认旧的后台观看窗口已关闭/)
  assert.deepEqual(f.posts.map(([route]) => route), ['/v1/watch/start', '/v1/watch/client', '/v1/watch/stop'])
})

test('timeout reports specific last diagnostic state and login stops immediately', async () => {
  const unverified = fixture([{...opening, status: 'room_unverified', room_rejection_reason: 'metadata_missing'}])
  await assert.rejects(
    beginQuickWatch(unverified.api, request, () => {}, {deadlineMs: 25, pollMs: 3}).done,
    /超时（未能核实当前房间信息）/,
  )
  const loginNeeded = fixture([{...opening, status: 'login'}])
  await assert.rejects(
    beginQuickWatch(loginNeeded.api, request, () => {}, {deadlineMs: 200, pollMs: 3}).done,
    /后台需要登录/,
  )
})
