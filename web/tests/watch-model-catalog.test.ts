import assert from 'node:assert/strict';
import { test } from 'node:test';
import { OperatorApi } from '../src/api.ts';
import {
  CatalogSession,
  type CatalogView,
  OFFLINE_MODELS,
  catalogApiInput,
  catalogStorageKey,
  loadCachedCatalog,
  nextCodexEffort,
  readModelCatalog,
  saveCachedCatalog,
  type CatalogResult,
  type StorageLike,
} from '../src/watchModelCatalog.ts';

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


test('tenant path case and the non-default port survive; raw endpoints and credentials never enter storage keys', () => {
  const key = (url: string) => catalogStorageKey('api', catalogApiInput('openai_chat', url, 'synthetic-key', false));
  const one = key(' HTTPS://CATALOG.INVALID:443/PrivateTenant/%2F ');
  assert.equal(one, key('https://catalog.invalid/PrivateTenant/%2F'));
  assert.notEqual(one, key('https://catalog.invalid/privatetenant/%2F'));
  assert.notEqual(one, key('https://catalog.invalid/PrivateTenant/%2f'));
  assert.notEqual(one, key('https://catalog.invalid:8443/PrivateTenant/%2F'));
  assert.equal(key('http://CATALOG.INVALID:80/Path'), key('http://catalog.invalid/Path'));
  assert.notEqual(key('not-yet-a-URL/Path'), key('not-yet-a-URL/path'));
  assert.match(one, /^live-viewer-model-catalog:v2:api:openai_chat:[a-f0-9]{16}$/);
  assert.doesNotMatch(one, /PrivateTenant|catalog\.invalid|synthetic-key/);
});

test('changing typed, cleared, or saved credentials aborts, drops previous lists and ignores late callbacks', async () => {
  const base = 'https://catalog.invalid/PrivateTenant';
  const input = (key = '', clear = false) => catalogApiInput('openai_chat', base, key, clear);
  const legacy = 'live-viewer-model-catalog:api:openai_chat:' + base.toLowerCase();
  const items = new Map<string, string>([[legacy, 'legacy-not-reused'], ['other-app', 'keep']]);
  const storage: StorageLike = {
    get length() { return items.size; }, key: i => [...items.keys()][i] ?? null,
    getItem: k => items.get(k) ?? null, setItem: (k, v) => { items.set(k, v); },
    removeItem: k => { items.delete(k); },
  };
  const seed = (id: string) => ({ status: 'ok' as const, models: [{id}], truncated: false });
  saveCachedCatalog('api', input(), seed('previous-saved-model'), storage);
  const calls: { signal?: AbortSignal; finish: (value: unknown) => void }[] = [];
  // This synthetic transport deliberately ignores abort to exercise the completion fence.
  const api = { post: <T>(_path: string, _body?: unknown, signal?: AbortSignal) =>
    new Promise<T>(resolve => { calls.push({signal, finish: v => resolve(v as T)}); }) };
  const session = new CatalogSession(storage);
  const views: CatalogView[] = [];
  const last = () => views.at(-1)!;
  const bind = (key = '', clear = false, revision = 0) =>
    session.bind(api, 'api', input(key, clear), revision, v => { views.push(v); });
  bind();
  assert.equal(items.has(legacy), false);
  assert.equal(items.get('other-app'), 'keep');
  assert.equal(last().models[0]?.id, 'previous-saved-model');
  const a = session.refresh();
  bind('synthetic-A');
  assert.equal(calls[0]!.signal!.aborted, true);
  assert.deepEqual(last().models, []);
  const b = session.refresh();
  bind('synthetic-B');
  assert.equal(calls[1]!.signal!.aborted, true);
  bind('synthetic-A'); // same draft as an old request, but not the same request
  const c = session.refresh();
  calls[2]!.finish(seed('current-draft-model')); await c;
  calls[0]!.finish(seed('stale-saved')); calls[1]!.finish(seed('stale-A')); await Promise.all([a, b]);
  assert.equal(last().models[0]?.id, 'current-draft-model');
  assert.deepEqual([...items], [['other-app', 'keep']], 'draft credential and its models stay in memory only');
  const prev = session.refresh();
  bind('', true);
  assert.equal(calls[3]!.signal!.aborted, true);
  assert.deepEqual(last().models, []);
  calls[3]!.finish(seed('late')); await prev;
  const failed = session.refresh();
  calls[4]!.finish({status:'auth_error', models:[], truncated:false}); await failed;
  assert.deepEqual(last().models, [], 'an auth error must not resurrect a different account');
  const cleared = session.refresh();
  bind(); // clear_key -> saved credential
  assert.equal(calls[5]!.signal!.aborted, true);
  calls[5]!.finish(seed('anonymous-late')); await cleared;
  const saved = session.refresh();
  calls[6]!.finish(seed('new-saved-model')); await saved;
  assert.equal(loadCachedCatalog('api', input(), storage)?.models[0]?.id, 'new-saved-model');
  const old = session.refresh();
  bind('', false, 1); // owner cleared a saved key while no draft was typed
  assert.equal(calls[7]!.signal!.aborted, true);
  calls[7]!.finish(seed('revoked-model')); await old;
  assert.deepEqual(last().models, []);
  assert.deepEqual([...items], [['other-app', 'keep']]);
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

test('offline model presets default to empty and fetched catalogs persist per scope', () => {
  assert.deepEqual(OFFLINE_MODELS, { codex: [], agy: [] });
  const backing = new Map<string, string>();
  const storage: StorageLike = {
    getItem: key => backing.get(key) ?? null,
    setItem: (key, value) => { backing.set(key, value); },
    removeItem: key => { backing.delete(key); },
  };
  assert.equal(loadCachedCatalog('agy', undefined, storage), null);
  const agyResult: CatalogResult = {
    status: 'ok',
    models: [{ id: 'gemini-helium-low' }, { id: 'gemini-4-neon-high' }],
    truncated: false,
  };
  saveCachedCatalog('agy', undefined, agyResult, storage);
  assert.deepEqual(loadCachedCatalog('agy', undefined, storage), agyResult);
  // Transient errors must not wipe the previously saved list.
  saveCachedCatalog('agy', undefined, { status: 'unavailable', models: [], truncated: false }, storage);
  assert.deepEqual(loadCachedCatalog('agy', undefined, storage), agyResult);
  // Explicit empty response clears stale saved entries.
  saveCachedCatalog('agy', undefined, { status: 'empty', models: [], truncated: false }, storage);
  assert.equal(loadCachedCatalog('agy', undefined, storage), null);

  // API caches are scoped by provider + normalized base_url and never persist API keys.
  const apiInput = catalogApiInput('openai_chat', 'https://api.example.com/v1', 'secret-key-xyz', false);
  const apiResult: CatalogResult = { status: 'ok', models: [{ id: 'my-model' }], truncated: false };
  saveCachedCatalog('api', apiInput, apiResult, storage);
  const key = catalogStorageKey('api', apiInput);
  assert.ok(!key.includes('secret-key-xyz'));
  assert.ok(!(backing.get(key) ?? '').includes('secret-key-xyz'));
  assert.deepEqual(loadCachedCatalog('api', { provider: 'openai_chat', base_url: 'https://api.example.com/v1' }, storage), apiResult);
  assert.equal(loadCachedCatalog('api', { provider: 'gemini_native', base_url: 'https://api.example.com/v1' }, storage), null);

  // Corrupted or invalid cached payloads fail closed.
  backing.set(catalogStorageKey('codex'), '{"status":"ok","models":[{"id":"bad space"}],"truncated":false}');
  assert.equal(loadCachedCatalog('codex', undefined, storage), null);
});
