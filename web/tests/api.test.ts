import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ApiError, OperatorApi, apiErrorMessage } from '../src/api.ts'
import { AGENT_PLACEHOLDER, integrationConfig } from '../src/integrationConfig.ts'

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
  assert.deepEqual(await api.post('/v1/agent/invite'), { okay: true })
  assert.deepEqual(await api.post('/v1/agent/steer', { text: '请等待' }), { okay: true })
  assert.deepEqual(await api.delete('/v1/agent/binding'), { okay: true })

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
  assert.equal(requests[2]?.[1]?.body, '{"text":"请等待"}')
  assert.equal(JSON.stringify(api), '{}')

  api.close()
  await assert.rejects(api.get('/v1/status'), { code: 'request_cancelled' })
  assert.equal(requests.length, 4)
})

test('operator client refuses outgoing, ambiguous, or agent-RPC paths before fetch', async () => {
  const api = new OperatorApi(token, async () => { assert.fail('unsafe route was contacted') })
  for (const path of [
    'https://example.test/v1/status', '//example.test/v1/status', '/v1/../v1/status',
    '/v1/status?token=anything', '/v1/status#fragment', '/v1/%73tatus',
    '/v1/agent-rpc', '/v1/agent-rpc/bind-agent-session', '/ui/',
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

test('MCP snippet contains only an agent placeholder and an explicit literal loopback port', () => {
  for (const [input, expected] of [
    ['http://127.0.0.1:9123', 'http://127.0.0.1:9123'],
    ['http://127.0.0.1:80', 'http://127.0.0.1:80'],
    ['http://[::1]', 'http://[::1]:80'],
    ['http://[::1]:8766', 'http://[::1]:8766'],
    ['https://remote.invalid:4321', 'http://127.0.0.1:8765'],
    ['http://127.0.0.1:8787?secret=unknown', 'http://127.0.0.1:8765'],
  ]) {
    const text = integrationConfig(input!)
    const component = JSON.parse(text).mcpServers['live-ai-viewer']
    assert.equal(component.command, 'live-ai-viewer')
    assert.deepEqual(component.args, ['serve-mcp', '--api-origin', expected])
    assert.deepEqual(component.env, { LIVE_AI_VIEWER_AGENT_TOKEN: AGENT_PLACEHOLDER })
    assert.ok(!/INVITE|API_TOKEN|unknown|remote\.invalid/.test(text))
  }
})

test('director instructions containing the current operator token never reach fetch', async () => {
  const api = new OperatorApi(token, async () => { assert.fail('the director text contained the operator token') })
  await assert.rejects(api.post('/v1/agent/steer', { text: `mistaken paste: ${token}` }), error => {
    assert.ok(error instanceof ApiError && error.code === 'sensitive_steer_text')
    assert.ok(!String(error).includes(token))
    return true
  })
})
