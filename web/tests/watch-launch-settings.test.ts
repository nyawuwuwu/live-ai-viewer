import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError, OperatorApi } from '../src/api.ts'
import { beginQuickWatch } from '../src/watchQuickStart.ts'
import { AGY_PATH_HINT, watchAgyPathHint, watchApiReady, watchLaunchErrorHint } from '../src/watchShared.ts'

test('current media readiness comes only from the backend and outranks earlier preflight', () => {
  const oldProbe = {llm_api_ready: true}
  const notReady = {llm_api_ready: false, llm_api_model: 'synthetic', llm_api_base_url: 'http://localhost:18144'}
  const ready = {llm_api_ready: true, llm_api_model: 'synthetic', llm_api_base_url: 'http://127.1.0.2:18144'}
  assert.equal(watchApiReady(notReady, oldProbe), false)
  assert.equal(watchApiReady(ready, {llm_api_ready: false}), true)
  assert.equal(watchApiReady({}, oldProbe), false)
  assert.equal(watchApiReady(undefined, oldProbe), true)
  assert.equal(watchApiReady(undefined, {llm_api_ready: false}), false)
  assert.equal(watchApiReady(undefined, null), false)
})

test('only the exact preflight issue or known 409 code yields the fixed path guidance', () => {
  assert.equal(watchAgyPathHint('unsupported_agy_path'), AGY_PATH_HINT)
  assert.equal(watchLaunchErrorHint(new ApiError(409, 'unsupported_agy_path')), AGY_PATH_HINT)
  assert.equal(watchAgyPathHint('unsupported_agy_path: synthetic-private-path'), '')
  assert.equal(watchLaunchErrorHint(new ApiError(503, 'unsupported_agy_path')), '')
  assert.equal(watchLaunchErrorHint(new Error('synthetic-private-path')), '')
})

test('one-click start preserves a specific path error after a stale OK preflight', async () => {
  const posts: string[] = []
  const api = new OperatorApi('synthetic-operator-for-offline-tests', async (path, options) => {
    const route = String(path)
    if (options?.method === 'POST') posts.push(route)
    if (route === '/v1/watch/start') return Response.json({id: 'synthetic-watch'})
    if (route === '/v1/watch/state') {
      return Response.json({id: 'synthetic-watch', source:'page', room: '42', status:'playing', ready:true, exact_room:true})
    }
    if (route === '/v1/watch/client') {
      return Response.json({error: 'unsupported_agy_path', detail: 'synthetic-private-path'}, {status: 409})
    }
    assert.fail('unexpected route: ' + route)
  })
  const launch = beginQuickWatch(api, {room: '42', kind: 'agy'}, () => {}, {pollMs: 0})
  await assert.rejects(launch.done, (error: unknown) => {
    assert.equal(watchLaunchErrorHint(error), AGY_PATH_HINT)
    assert.equal((error as Error).message, 'unsupported_agy_path')
    return true
  })
  assert.deepEqual(posts, ['/v1/watch/start', '/v1/watch/client'])
})
