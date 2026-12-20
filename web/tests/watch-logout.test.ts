import assert from 'node:assert/strict'
import { test } from 'node:test'
import { OperatorApi } from '../src/api.ts'
import { releaseWatchHandles, stopForLogout } from '../src/watchLogout.ts'

const token = 'syntheticoperator1234567890abcdef'
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { 'Content-Type': 'application/json' },
})

for (const [name, failure] of Object.entries({
  network: () => { throw new TypeError('offline') },
  denied: () => json({ error: 'unauthorized' }, 401),
  forbidden: () => json({ error: 'origin_not_allowed' }, 403),
  server: () => json({ error: 'operation_failed' }, 503),
  malformed: () => new Response('not a receipt'),
  noContent: () => new Response(null, { status: 204 }),
  empty: () => json({}),
  notStopped: () => json({ stopped: false }),
  wrongType: () => json({ stopped: 'true' }),
})) {
  test('logout keeps controls and stored session on ' + name + ', then accepts a confirmed retry', async () => {
    const session = new Map([['live-viewer-desktop', token]])
    const requests: string[] = []
    let ready = false
    const api = new OperatorApi(token, async (path, options) => {
      requests.push(String(path))
      assert.equal(new Headers(options?.headers).get('Authorization'), 'Bearer ' + token)
      if (path === '/v1/status') return json({ error: 'unauthorized' }, 401)
      assert.equal(path, '/v1/watch/emergency-stop')
      assert.equal(options?.method, 'POST')
      assert.equal(options?.body, undefined)
      return ready ? json({ stopped: true }) : failure()
    })
    let mounted = true
    const close = () => { mounted = false; session.delete('live-viewer-desktop'); api.close() }
    api.onAuthorityLost(close)
    assert.equal(await stopForLogout(api, close), false)
    // The next health poll must not erase the evidence or disable a retry.
    await assert.rejects(api.get('/v1/status'), { code: 'stop_unconfirmed' })
    assert.equal(mounted, true)
    assert.equal(session.get('live-viewer-desktop'), token)
    ready = true
    assert.equal(await stopForLogout(api, close), true)
    assert.equal(mounted, false)
    assert.equal(session.has('live-viewer-desktop'), false)
    assert.deepEqual(requests, ['/v1/watch/emergency-stop', '/v1/status', '/v1/watch/emergency-stop'])
  })
}

test('pending logout survives concurrent denial and timeout without unmount', async t => {
  const timer = globalThis.setTimeout
  t.mock.method(globalThis, 'setTimeout', (fn: () => void, ms: number) => timer(fn, ms === 25_000 ? 10 : ms))
  const api = new OperatorApi(token, (path, options) => {
    if (path === '/v1/status') return Promise.resolve(json({ error: 'unauthorized' }, 401))
    return new Promise((_resolve, reject) => options?.signal?.addEventListener('abort', () => reject(new Error('timeout'))))
  })
  let unmounted = false
  const close = () => { unmounted = true }
  api.onAuthorityLost(close)
  const pending = stopForLogout(api, close)
  await assert.rejects(api.get('/v1/status'), { code: 'stop_unconfirmed' })
  assert.equal(await pending, false)
  assert.equal(unmounted, false)
  api.close()
})

test('confirmed unmount clears quick and capture references before releasing them, once', () => {
  const calls: string[] = []
  const quick = { current: { cancel() {
    assert.equal(quick.current, null)
    assert.equal(capture.current, null)
    calls.push('cancel')
  } } }
  const capture = { current: { tab: { stop() { calls.push('stop') } } } }
  releaseWatchHandles(quick, capture)
  releaseWatchHandles(quick, capture)
  assert.deepEqual(calls, ['cancel', 'stop'])
})
