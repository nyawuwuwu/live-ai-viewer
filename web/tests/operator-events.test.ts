import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ApiError, OperatorApi } from '../src/api.ts'
import type { OperatorNotice } from '../src/api.ts'

const token = 'syntheticoperator1234567890abcdef'
const enc = new TextEncoder()
const event = (name: string, body: unknown) => `event: ${name}\ndata: ${JSON.stringify(body)}\n\n`
const snapshot = () => ({
  status: {
    platform: 'mock',
    binding: { bound: true, joined: true, invite_pending: false },
    safety: { paused: false, execution_mode: 'proposal_only', platform_writes_enabled: false },
    room: { is_live: null, frame_available: true, audio_available: false },
    agent_rpc_enabled: true,
  },
})
const wire = (chunks: string[]) => new Response(new ReadableStream({
  start(reader) {
    for (const c of chunks) reader.enqueue(enc.encode(c))
    reader.close()
  },
}), { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } })

test('auth stream emits validated invalidations across arbitrary byte boundaries', async () => {
  const spec = event('snapshot', snapshot()) + ': keepalive\n\n'
    + event('change', { kinds: ['room_changed', 'safety_changed'] })
  const request: unknown[] = []
  const api = new OperatorApi(token, async (route, init) => {
    request.push(route, init)
    return wire([...spec])
  })
  const seen: OperatorNotice[] = []
  await api.watchEvents(notice => seen.push(notice))
  assert.deepEqual(seen, [
    { kind: 'snapshot' }, { kind: 'heartbeat' }, { kind: 'change', kinds: ['room_changed', 'safety_changed'] },
  ])
  assert.equal(request[0], '/v1/events')
  const init = request[1] as RequestInit
  const headers = new Headers(init.headers)
  assert.equal(headers.get('authorization'), `Bearer ${token}`)
  assert.equal(headers.get('x-live-ai-viewer-stream'), 'true')
  assert.equal(headers.get('accept'), 'text/event-stream')
  assert.equal(init.credentials, 'omit')
  assert.equal(init.mode, 'same-origin')
  assert.equal(init.redirect, 'error')
  assert.equal(init.cache, 'no-store')
  assert.equal(init.referrerPolicy, 'no-referrer')
  assert.equal(init.body, undefined)
  assert.ok(!JSON.stringify(seen).includes(token))
})

test('legacy bodies, widened authority, foreign fields, bad event names and limits fail closed', async () => {
  for (const bad of [
    event('snapshot', { ...snapshot(), room: { recent: [token] } }),
    event('snapshot', { status: { ...snapshot().status, platform: 'bilibili' } }),
    event('snapshot', { status: { ...snapshot().status, safety: { paused: false, execution_mode: 'live', platform_writes_enabled: true } } }),
    event('snapshot', { status: { ...snapshot().status, room: { is_live: 1, frame_available: true, audio_available: false } } }),
    event('change', { kinds: ['room_changed'] }),
    event('snapshot', snapshot()) + event('secret', { credential: token }),
    event('snapshot', snapshot()) + event('change', { kinds: ['room_changed', 'room_changed'] }),
    event('snapshot', snapshot()) + event('change', { kinds: ['steer_ready'], text: token }),
    event('snapshot', snapshot()) + event('change', { kinds: ['invalid_kind'] }),
    event('snapshot', snapshot()) + event('snapshot', snapshot()),
    event('snapshot', snapshot()) + 'event: cut',
    'a'.repeat(4100),
    'a'.repeat(66_000),
    event('snapshot', snapshot()) + ': keepalive\n\n'.repeat(97),
  ]) {
    const api = new OperatorApi(token, async () => wire([bad]))
    await assert.rejects(api.watchEvents(n => { assert.ok(!JSON.stringify(n).includes(token)) }), e => {
      assert.ok(e instanceof ApiError && e.code === 'stream_unsupported')
      assert.ok(!String(e).includes(token))
      return true
    })
  }
})

test('status rejection, dropped transport, and unsupported media never reflect private details', async () => {
  for (const code of [401, 403, 408, 429, 503]) {
    const api = new OperatorApi(token, async () => new Response(token, { status: code }))
    await assert.rejects(api.watchEvents(() => assert.fail('received data from error page')),
      error => error instanceof ApiError && error.status === code && !String(error).includes(token))
  }
  const wrong = new OperatorApi(token, async () => new Response(token))
  await assert.rejects(wrong.watchEvents(() => assert.fail('bad type')), { code: 'stream_unsupported' })
  const offline = new OperatorApi(token, async () => { throw new Error(token) })
  await assert.rejects(offline.watchEvents(() => assert.fail('network failed')),
    error => error instanceof ApiError && error.code === 'network_unavailable' && !String(error).includes(token))
})

test('closing the API interrupts an established blocked reader, cancelling it once', async () => {
  let wireCancels = 0
  let streamSignal: AbortSignal | undefined
  const opened = Promise.withResolvers<void>()
  const api = new OperatorApi(token, async (_, init) => {
    streamSignal = init?.signal ?? undefined
    return new Response(new ReadableStream({
      start(writer) { writer.enqueue(enc.encode(event('snapshot', snapshot()))) },
      cancel() { wireCancels++ },
    }), { headers: { 'Content-Type': 'text/event-stream' } })
  })
  const call = api.watchEvents(notice => {
    assert.deepEqual(notice, { kind: 'snapshot' })
    opened.resolve()
  })
  await opened.promise
  assert.ok(streamSignal && !streamSignal.aborted)
  api.close()
  await assert.rejects(call, { code: 'request_cancelled' })
  assert.ok(streamSignal?.aborted)
  assert.equal(wireCancels, 1)
})

test('finished buffered JSON cannot return after the owner closes the lifetime', async () => {
  const blocked = Promise.withResolvers<{ value: Uint8Array, done: false }>()
  const started = Promise.withResolvers<void>()
  let cancelled = 0
  const response = new Response('{}', { headers: { 'Content-Type': 'application/json' } })
  // Test double for a buffered body that returns later even though asked to cancel.
  Object.defineProperty(response, 'body', { value: { getReader: () => ({
    read() { started.resolve(); return blocked.promise },
    async cancel() { cancelled++ },
    releaseLock() {},
  }) } })
  const api = new OperatorApi(token, async () => response)
  const protectedStatus = api.get('/v1/status')
  await started.promise
  api.close()
  blocked.resolve({ value: enc.encode(JSON.stringify({ supposedlyPrivate: token })), done: false })
  await assert.rejects(protectedStatus, error => {
    assert.ok(error instanceof ApiError && error.code === 'request_cancelled')
    assert.ok(!String(error).includes(token))
    return true
  })
  assert.equal(cancelled, 1)
})

test('a protected persona 401 revokes the shared session once and cancels streaming and other calls', async () => {
  const seen: string[] = []
  const pendingWrite = Promise.withResolvers<Response>()
  const streamOpened = Promise.withResolvers<void>()
  let notices = 0
  let cancelled = 0
  const api = new OperatorApi(token, async path => {
    seen.push(String(path))
    if (path === '/v1/events') return new Response(new ReadableStream({
      start(writer) { writer.enqueue(enc.encode(event('snapshot', snapshot()))) },
      cancel() { cancelled++ },
    }), { headers: { 'Content-Type': 'text/event-stream' } })
    if (path === '/v1/persona') return new Response(`private denied detail ${token}`, { status: 401 })
    if (path === '/v1/settings') return await pendingWrite.promise
    assert.fail('the revoked session must not reach a later route')
  })
  api.onAuthorityLost(() => { notices++ })
  const unsubscribe = api.onAuthorityLost(() => assert.fail('unsubscribed observer was notified'))
  unsubscribe()
  const stream = api.watchEvents(() => streamOpened.resolve())
  const streamCancelled = assert.rejects(stream, { code: 'request_cancelled' })
  await streamOpened.promise
  const write = api.patch('/v1/settings', { max_daily_messages: 1 })
  const writeCancelled = assert.rejects(write, { code: 'request_cancelled' })
  await assert.rejects(api.get('/v1/persona'), error =>
    error instanceof ApiError && error.status === 401 && error.code === 'authority_lost'
      && !String(error).includes(token))
  // A simultaneous failure after revocation cannot notify twice.
  pendingWrite.resolve(new Response(token, { status: 403 }))
  await writeCancelled
  await streamCancelled
  await assert.rejects(api.get('/v1/status'), { code: 'request_cancelled' })
  await assert.rejects(api.watchEvents(() => assert.fail('revoked watch opened')), { code: 'request_cancelled' })
  api.close()
  assert.equal(notices, 1)
  assert.equal(cancelled, 1)
  assert.deepEqual(seen, ['/v1/events', '/v1/settings', '/v1/persona'])
})

test('operator 403 on a protected write is terminal, conflicts/timeout/logout are not denials', async () => {
  const cases = [
    { status: 409, code: 'state_conflict', expected: 0 },
    { status: 408, code: 'request_timed_out', expected: 0 },
    { status: 400, code: 'invalid_request', expected: 0 },
    { status: 403, code: 'authority_denied', expected: 1 },
  ]
  for (const { status, code, expected } of cases) {
    let notified = 0
    const api = new OperatorApi(token, async () => new Response(JSON.stringify({ error: code }), {
      status, headers: { 'Content-Type': 'application/json' },
    }))
    api.onAuthorityLost(() => { notified++ })
    await assert.rejects(api.put('/v1/persona', {}), { status, code: expected ? 'authority_lost' : code })
    assert.equal(notified, expected)
    api.close()
    assert.equal(notified, expected)
  }
})
