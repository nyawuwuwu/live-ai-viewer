import { ApiError, type OperatorApi } from './api.ts';

export type CatalogSource = 'api' | 'codex' | 'agy';
export interface CatalogApiInput {
  provider: 'openai_chat' | 'gemini_native' | 'anthropic_messages';
  base_url: string;
  api_key?: string;
  clear_key?: true;
}
export interface CatalogModel {
  id: string;
  efforts?: string[];
  default_effort?: string;
}
const STATUSES = [
  'ok', 'empty', 'unavailable', 'unsupported', 'auth_error', 'rate_limit',
  'timeout', 'invalid_response', 'config_incomplete', 'busy',
] as const;
type CatalogStatus = (typeof STATUSES)[number];
export interface CatalogResult {
  status: CatalogStatus;
  models: CatalogModel[];
  truncated: boolean;
}

export const OFFLINE_MODELS: Record<'codex' | 'agy', string[]> = {
  codex: [],
  agy: [],
};
export const OFFLINE_CODEX_EFFORTS = ['low', 'medium', 'high', 'xhigh'];
const EFFORT = /^[a-z][a-z0-9_-]{0,31}$/;
const safeEffort = (value: unknown): value is string => typeof value === 'string' && EFFORT.test(value)
  && !/\s/.test(value);

export interface StorageLike {
  readonly length?: number;
  key?(index: number): string | null;
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export function catalogStorageKey(
  source: CatalogSource,
  input?: Pick<CatalogApiInput, 'provider' | 'base_url'>,
): string {
  if (source !== 'api') return `live-viewer-model-catalog:${source}`;
  const provider = input?.provider ?? 'openai_chat';
  const raw = (input?.base_url ?? '').trim();
  let endpoint = raw;
  // Normalize the authority, never the tenant route (even escaped bytes are case-sensitive).
  const parts = /^([a-z][a-z\d+.-]*:\/\/[^/?#]*)([\s\S]*)$/i.exec(raw);
  if (parts) {
    try {
      const authority = new URL(parts[1]!);
      if (['http:', 'https:'].includes(authority.protocol) && !authority.username && !authority.password) {
        endpoint = authority.origin + parts[2];
      }
    } catch { /* Keep malformed drafts distinct without putting them in storage. */ }
  }
  // FNV-1a is an opaque namespace, not encryption or a credential identifier.
  let hash = 0xcbf29ce484222325n;
  for (const byte of new TextEncoder().encode(endpoint)) {
    hash = BigInt.asUintN(64, (hash ^ BigInt(byte)) * 0x100000001b3n);
  }
  return `live-viewer-model-catalog:v2:api:${provider}:${hash.toString(16).padStart(16, '0')}`;
}

function defaultStorage(): StorageLike | null {
  try {
    return typeof globalThis.localStorage !== 'undefined' ? globalThis.localStorage : null;
  } catch {
    return null;
  }
}

export function catalogApiInput(provider: CatalogApiInput['provider'], base: string, typedKey: string, skipSaved: boolean): CatalogApiInput {
  const apiKey = typedKey.trim();
  return {
    provider, base_url: base.trim(),
    ...(apiKey ? { api_key: apiKey } : skipSaved ? { clear_key: true } : {}),
  };
}

const empty = (status: CatalogStatus): CatalogResult => ({ status, models: [], truncated: false });

function parseCatalog(value: unknown, apiKey?: string): CatalogResult {
  if (!value || typeof value !== 'object') return empty('invalid_response');
  const data = value as Record<string, unknown>;
  if (!STATUSES.includes(data.status as CatalogStatus) || !Array.isArray(data.models)
      || typeof data.truncated !== 'boolean') return empty('invalid_response');
  if (data.status !== 'ok') return empty(data.status as CatalogStatus);
  const models: CatalogModel[] = [];
  const ids = new Set<string>();
  for (const row of data.models) {
    if (!row || typeof row !== 'object' || typeof row.id !== 'string' || !row.id
        || Array.from(row.id).length > 128 || /[\s\p{C}]/u.test(row.id)
        || (apiKey && row.id.includes(apiKey))) return empty('invalid_response');
    if (ids.has(row.id)) continue;
    ids.add(row.id);
    const model: CatalogModel = { id: row.id };
    if (row.efforts !== undefined) {
      if (!Array.isArray(row.efforts) || !row.efforts.every(safeEffort)) return empty('invalid_response');
      model.efforts = [...new Set<string>(row.efforts)];
    }
    if (safeEffort(row.default_effort)) model.default_effort = row.default_effort;
    models.push(model);
  }
  return { status: models.length ? 'ok' : 'empty', models, truncated: data.truncated };
}

// Only the local operator API receives credentials. CLI catalogues have no request body.
export async function readModelCatalog(api: Pick<OperatorApi, 'post'>, source: CatalogSource,
  input?: CatalogApiInput, signal?: AbortSignal): Promise<CatalogResult> {
  if (source === 'api' && !input) return empty('config_incomplete');
  const body = source === 'api' ? input : undefined;
  try {
    const raw = await api.post<unknown>(`/v1/watch/model-catalog/${source}`, body, signal);
    return parseCatalog(raw, body?.api_key);
  } catch (issue) {
    if (issue instanceof ApiError && issue.code === 'request_timeout') return empty('timeout');
    if (issue instanceof ApiError && issue.code === 'invalid_response') return empty('invalid_response');
    return empty('unavailable');
  }
}

export function loadCachedCatalog(
  source: CatalogSource,
  input?: Pick<CatalogApiInput, 'provider' | 'base_url'>,
  storage: StorageLike | null = defaultStorage(),
): CatalogResult | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(catalogStorageKey(source, input));
    if (!raw) return null;
    const parsed = parseCatalog(JSON.parse(raw));
    return parsed.status === 'ok' && parsed.models.length > 0 ? parsed : null;
  } catch {
    return null;
  }
}

export function forgetCachedCatalog(
  source: CatalogSource, input?: Pick<CatalogApiInput, 'provider' | 'base_url'>,
  storage: StorageLike | null = defaultStorage(),
): void {
  try { storage?.removeItem(catalogStorageKey(source, input)); } catch { /* Storage is optional. */ }
}

export function saveCachedCatalog(
  source: CatalogSource,
  input: Pick<CatalogApiInput, 'provider' | 'base_url'> | undefined,
  result: CatalogResult,
  storage: StorageLike | null = defaultStorage(),
): void {
  if (!storage) return;
  const key = catalogStorageKey(source, input);
  try {
    if (result.status === 'ok' && result.models.length > 0) {
      storage.setItem(key, JSON.stringify({
        status: 'ok',
        models: result.models,
        truncated: result.truncated,
      }));
    } else if (result.status === 'empty') {
      storage.removeItem(key);
    }
  } catch {
    // Ignore storage quota or private browsing errors.
  }
}

export type CatalogView =
  | (CatalogResult & { cached?: boolean; sessionOnly?: boolean })
  | { status: 'idle' | 'loading'; models: CatalogModel[]; truncated: false; cached?: boolean };
export const IDLE_CATALOG: CatalogView = { status: 'idle', models: [], truncated: false };

type CatalogAccess = Pick<OperatorApi, 'post'>;
type CatalogBinding = {
  api: CatalogAccess; source: CatalogSource; input?: CatalogApiInput; revision: number;
  draftCredential: boolean; last: CatalogResult | null; show: (view: CatalogView) => void;
};

// The key and its revision exist only in this picker. Never persist a credential fingerprint.
export class CatalogSession {
  private binding?: CatalogBinding;
  private current?: AbortController;
  private storage: StorageLike | null;
  private retiredLegacyKeys = false;

  constructor(storage = defaultStorage()) { this.storage = storage; }

  cancel(): void {
    this.current?.abort();
    this.current = undefined;
  }

  bind(api: CatalogAccess, source: CatalogSource, input: CatalogApiInput | undefined, revision: number,
    show: (view: CatalogView) => void): void {
    this.cancel();
    const prev = this.binding;
    const changed = source === 'api' && prev?.source === 'api' && (prev.input?.api_key !== input?.api_key
      || prev.input?.clear_key !== input?.clear_key || prev.revision !== revision || prev.api !== api);
    const draftCredential = source === 'api' && Boolean(input?.api_key || input?.clear_key);

    if (source === 'api' && !this.retiredLegacyKeys) {
      // Old versions embedded the raw URL in the key. Discard only our old namespace,
      // never inspect its values or copy them into a case-sensitive tenant cache.
      const storage = this.storage;
      try {
        for (let i = (storage?.length ?? 0) - 1; i >= 0; i--) {
          const key = storage?.key?.(i);
          if (key?.startsWith('live-viewer-model-catalog:api:')) storage?.removeItem(key);
        }
      } catch { /* Storage is optional. */ }
      this.retiredLegacyKeys = true;
    }
    if (changed) forgetCachedCatalog(source, input, this.storage);
    const last = changed || draftCredential ? null : loadCachedCatalog(source, input, this.storage);
    this.binding = { api, source, input, revision, draftCredential, last, show };
    show(last ? { ...last, cached: true } : IDLE_CATALOG);
  }

  async refresh(): Promise<void> {
    const scope = this.binding;
    if (!scope) return;
    this.cancel();
    const request = new AbortController();
    this.current = request;
    const { api, source, input, show } = scope;
    show({ status: 'loading', models: scope.last?.models ?? [], truncated: false });
    const result = await readModelCatalog(api, source, input, request.signal);
    // Transports and already queued callbacks can settle after abort (even A -> B -> A).
    if (request.signal.aborted || this.current !== request || this.binding !== scope) return;
    this.current = undefined;
    if (result.status === 'ok' || result.status === 'empty') {
      scope.last = result.status === 'ok' ? result : null;
      if (!scope.draftCredential) saveCachedCatalog(source, input, result, this.storage);
      show({ ...result, cached: false, sessionOnly: scope.draftCredential });
    } else {
      // Only this credential's last result may be shown; never reload an old account on error.
      show({ ...result, models: scope.last?.models ?? [], truncated: scope.last?.truncated ?? false,
        cached: Boolean(scope.last) });
    }
  }
}

// Do not carry an old effort to a different model unless its own catalogue explicitly supports it.
export function nextCodexEffort(oldId: string, newId: string, effort: string, models: CatalogModel[]): string {
  if (oldId.trim() === newId.trim()) return effort;
  return models.find(m => m.id === newId.trim())?.efforts?.includes(effort) ? effort : '';
}
