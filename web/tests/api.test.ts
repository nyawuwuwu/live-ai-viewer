import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ApiError, OperatorApi, apiErrorMessage } from '../src/api.ts'

const token = 'syntheticoperator1234567890abcdef'
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), {
  status,
  headers: { 'Content-Type': 'application/json' },
})

test('operator bearer travels only in a same-origin uncached request header', async () => {
  const requests: [unknown, RequestInit | undefined][] = []
  const transport: typeof fetch = async (path, options) => {
    requests.push([path, options])
    return json({ okay: true })
  }
  const api = new OperatorApi(token, transport)
  assert.deepEqual(await api.get('/v1/status'), { okay: true })
  assert.deepEqual(await api.post('/v1/watch/mcp-sync'), { okay: true })
  assert.deepEqual(await api.post('/v1/watch/start', { source: 'page', room: '42' }), { okay: true })
  assert.deepEqual(await api.delete('/v1/watch/personas/p-1234567890ab'), { okay: true })

  for (const [path, request] of requests) {
    assert.equal(typeof path, 'string')
    assert.ok(!String(path).includes(token))
    assert.equal(request?.credentials, 'omit')
    assert.equal(request?.mode, 'same-origin')
    assert.equal(request?.redirect, 'error')
    assert.equal(request?.cache, 'no-store')
    assert.equal(request?.referrerPolicy, 'no-referrer')
    assert.equal(new Headers(request?.headers).get('Authorization'), `Bearer ${token}`)
    assert.ok(!String(request?.body).includes(token))
  }
  assert.equal(requests[1]?.[1]?.body, undefined)
  assert.equal(requests[2]?.[1]?.body, '{"source":"page","room":"42"}')
  assert.equal(JSON.stringify(api), '{}')

  api.close()
  await assert.rejects(api.get('/v1/status'), { code: 'request_cancelled' })
  assert.equal(requests.length, 4)
})

test('slow model probes and CLI discovery have time to return server errors', async (t) => {
  const delays: number[] = []
  const original = globalThis.setTimeout
  t.mock.method(globalThis, 'setTimeout', (cb: () => void, ms: number) => {
    delays.push(ms)
    return original(cb, ms)
  })
  const api = new OperatorApi(token, async () => json({ ok: true }))
  await api.post('/v1/watch/llm/test')
  await api.post('/v1/watch/media/test')
  await api.get('/v1/watch/cli-models')
  for (const source of ['api', 'codex', 'agy']) await api.post(`/v1/watch/model-catalog/${source}`)
  await api.get('/v1/watch/state')
  api.close()
  assert.deepEqual(delays, [55_000, 25_000, 12_000, 12_000, 12_000, 12_000, 7000])
})

test('operator client refuses outgoing, ambiguous, or watch-agent paths before fetch', async () => {
  const api = new OperatorApi(token, async () => { assert.fail('unsafe route was contacted') })
  for (const path of [
    'https://example.test/v1/status', '//example.test/v1/status', '/v1/../v1/status',
    '/v1/status?token=anything', '/v1/status#fragment', '/v1/%73tatus',
    '/v1/watch-agent/call', '/ui/',
  ]) {
    await assert.rejects(api.get(path), { code: 'invalid_route' })
  }
  assert.throws(() => new OperatorApi('bad\nAuthorization: header'), ApiError)
})

test('closing the page client aborts the outstanding request without a credential leak', async () => {
  let signal: AbortSignal | undefined
  const api = new OperatorApi(token, (_path, opts) => new Promise<Response>((_resolve, reject) => {
    signal = opts?.signal ?? undefined
    signal?.addEventListener('abort', () => reject(new Error(`upstream ${token}`)), { once: true })
  }))
  const call = api.get('/v1/status')
  assert.ok(signal && !signal.aborted)
  api.close()
  await assert.rejects(call, error => {
    assert.ok(error instanceof ApiError && error.code === 'request_cancelled')
    assert.ok(!String(error).includes(token))
    return true
  })
})

test('structured failures are actionable without exposing raw response details', async () => {
  const api = new OperatorApi(token, async () => json({ error: 'state_conflict', more: token }, 409))
  await assert.rejects(api.get('/v1/status'), error => {
    assert.ok(error instanceof ApiError && error.status === 409 && error.code === 'state_conflict')
    assert.equal(apiErrorMessage(error), '当前状态已变化，请刷新后重试。')
    assert.ok(!JSON.stringify(error).includes(token))
    return true
  })
  const oversized = new OperatorApi(token, async () => new Response('{}', {
    headers: { 'Content-Type': 'application/json', 'Content-Length': '3000001' },
  }))
  await assert.rejects(oversized.get('/v1/status'), { code: 'invalid_response' })
})

test('401 or 403 revokes session authority once and cancels listeners cleanly', async () => {
  let notifications = 0
  const api = new OperatorApi(token, async () => json({ error: 'unauthorized' }, 401))
  api.onAuthorityLost(() => { notifications += 1 })
  await assert.rejects(api.get('/v1/status'), { code: 'authority_lost' })
  assert.equal(notifications, 1)
  await assert.rejects(api.get('/v1/status'), { code: 'request_cancelled' })
  assert.equal(notifications, 1)
})
