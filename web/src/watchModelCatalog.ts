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

export const OFFLINE_MODELS = {
  codex: ['gpt-5.4', 'gpt-5.4-mini', 'gpt-5.3-codex', 'gpt-5.2-codex', 'gpt-5-codex', 'o4-mini'],
  agy: [
    'gemini-4-hydrogen-high', 'gemini-3.1-pro-high', 'gemini-3.1-pro-low', 'gemini-3-flash',
    'claude-sonnet-4-6', 'claude-opus-4-6-thinking', 'gpt-oss-120b-medium',
  ],
};
export const OFFLINE_CODEX_EFFORTS = ['low', 'medium', 'high', 'xhigh'];
const EFFORT = /^[a-z][a-z0-9_-]{0,31}$/;
const safeEffort = (value: unknown): value is string => typeof value === 'string' && EFFORT.test(value)
  && !/\s/.test(value);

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

// Do not carry an old effort to a different model unless its own catalogue explicitly supports it.
export function nextCodexEffort(oldId: string, newId: string, effort: string, models: CatalogModel[]): string {
  if (oldId.trim() === newId.trim()) return effort;
  return models.find(m => m.id === newId.trim())?.efforts?.includes(effort) ? effort : '';
}
