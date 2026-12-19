import assert from 'node:assert/strict';
import { test } from 'node:test';
import { OperatorApi } from '../src/api.ts';
import { catalogApiInput, nextCodexEffort, readModelCatalog, type CatalogResult } from '../src/watchModelCatalog.ts';

const token = 'syntheticoperator1234567890abcdef';
const json = (value: unknown) => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } });
const one = { status: 'ok', models: [{ id: 'catalog-only' }], truncated: false };

test('catalog uses only a local authenticated POST; CLI requests never contain the API draft key', async () => {
  const requests: { path: string; init?: RequestInit }[] = [];
  const api = new OperatorApi(token, async (path, init) => {
    requests.push({ path: String(path), init });
    return json(one);
  });
  const input = catalogApiInput('openai_chat', ' http://127.0.0.1:8181/v1 ', ' synthetic-new-key ', false);
  for (const source of ['api', 'codex', 'agy'] as const) {
    assert.deepEqual(await readModelCatalog(api, source, input), one);
  }
  assert.deepEqual(requests.map(r => r.path), ['/v1/watch/model-catalog/api', '/v1/watch/model-catalog/codex', '/v1/watch/model-catalog/agy']);
  assert.deepEqual(JSON.parse(requests[0]!.init!.body as string), {
    provider: 'openai_chat', base_url: 'http://127.0.0.1:8181/v1', api_key: 'synthetic-new-key',
  });
  for (const { init } of requests) {
    assert.equal(init?.method, 'POST');
    assert.equal(init?.mode, 'same-origin');
    assert.equal(init?.redirect, 'error');
    assert.equal(new Headers(init?.headers).get('Authorization'), 'Bearer ' + token);
  }
  for (const { init } of requests.slice(1)) {
    assert.equal(init?.body, undefined);
    assert.equal(new Headers(init?.headers).has('content-type'), false);
  }
});

test('blank and intentionally unused saved credentials never send a hint or empty API key', () => {
  const expected = { provider: 'anthropic_messages', base_url: '' };
  assert.deepEqual(catalogApiInput('anthropic_messages', '', '  ', false), expected);
  assert.deepEqual(catalogApiInput('anthropic_messages', '', '  ', true), { ...expected, clear_key: true });
  assert.deepEqual(catalogApiInput('anthropic_messages', '', 'test-key', true), { ...expected, api_key: 'test-key' });
});

test('metadata stays attached to the returned model ID; no presets turn into discovered values', async () => {
  const result = await readModelCatalog(new OperatorApi(token, async () => json({
    status: 'ok', truncated: true,
    models: [
      { id: 'manual', label: 'token=sk-fixture-should-not-display', efforts: ['low', 'deep', 'deep'], default_effort: 'deep' },
      { id: 'manual', label: 'Duplicate', efforts: ['old'] },
      { id: 'next', efforts: [] },
    ],
  })), 'codex');
  assert.deepEqual(result, {
    status: 'ok', truncated: true,
    models: [{ id: 'manual', efforts: ['low', 'deep'], default_effort: 'deep' }, { id: 'next', efforts: [] }],
  });
  for (const status of ['unavailable', 'unsupported', 'auth_error', 'rate_limit', 'timeout', 'invalid_response', 'config_incomplete', 'busy', 'empty']) {
    const notice = await readModelCatalog(new OperatorApi(token, async () => json({ ...one, status })), 'agy');
    assert.deepEqual(notice, { status, models: [], truncated: false });
  }
});

test('bad shapes, broken upstreams and echoed test keys do not enter chooser labels or errors', async () => {
  const inputs = [
    null, { ...one, status: 'future' }, { ...one, truncated: 1 },
    { ...one, models: [{ id: 'with whitespace' }] }, { ...one, models: [{ id: 'bad\u202e' }] },
    { ...one, models: [{ id: 'abc', efforts: 'xhigh' }] },
    { ...one, models: [{ id: 'echo-synthetic-typed-key' }] },
  ];
  const typed = catalogApiInput('openai_chat', '', 'synthetic-typed-key', false);
  for (const data of inputs) {
    assert.deepEqual(await readModelCatalog(new OperatorApi(token, async () => json(data)), 'api', typed),
      { status: 'invalid_response', models: [], truncated: false });
  }
  const droppedLabel = await readModelCatalog(new OperatorApi(token, async () => json({ ...one, models: [
    { id: 'safe', label: 'synthetic-typed-key' },
  ] })), 'api', typed);
  assert.deepEqual(droppedLabel.models, [{ id: 'safe' }]);
  const failure = await readModelCatalog(new OperatorApi(token, async () => { throw Error('synthetic-typed-key'); }), 'api', typed);
  assert.deepEqual(failure, { status: 'unavailable', models: [], truncated: false });
});

test('switching Codex never carries a stale effort to a model that did not report it', () => {
  const rows: CatalogResult['models'] = [
    { id: 'A', efforts: ['low', 'deep'] }, { id: 'B', efforts: ['low'] }, { id: 'C', efforts: [] }, { id: 'D' },
  ];
  assert.equal(nextCodexEffort('A', 'A', 'previous', rows), 'previous');
  assert.equal(nextCodexEffort('A', 'B', 'low', rows), 'low');
  for (const id of ['B', 'C', 'D', 'new-offline-id', '']) {
    assert.equal(nextCodexEffort('A', id, 'deep', rows), '');
  }
});
