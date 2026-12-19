import { useLayoutEffect, useRef, useState } from 'react';
import type { OperatorApi } from './api';
import {
  catalogStorageKey,
  loadCachedCatalog,
  readModelCatalog,
  saveCachedCatalog,
  type CatalogApiInput,
  type CatalogModel,
  type CatalogResult,
  type CatalogSource,
} from './watchModelCatalog';

const NAMES = { api: 'API', codex: 'Codex', agy: '反重力' };
type CatalogView =
  | (CatalogResult & { cached?: boolean })
  | { status: 'idle' | 'loading'; models: CatalogModel[]; truncated: false; cached?: boolean };
const IDLE: CatalogView = { status: 'idle', models: [], truncated: false };

function initialView(source: CatalogSource, input?: CatalogApiInput): CatalogView {
  const cached = loadCachedCatalog(source, input);
  return cached ? { ...cached, cached: true } : IDLE;
}

// Each source has its own request. A transport may still resolve *after* abort.
export function useModelCatalog(api: OperatorApi, source: CatalogSource, input?: CatalogApiInput) {
  const current = useRef<AbortController | null>(null);
  const scopeKey = catalogStorageKey(source, input);
  const [view, setView] = useState<CatalogView>(() => initialView(source, input));

  useLayoutEffect(() => {
    setView(initialView(source, input));
    return () => {
      current.current?.abort();
      current.current = null;
    };
    // Re-sync cached list only when API client, source, or target endpoint scope changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, scopeKey]);

  async function refresh() {
    current.current?.abort();
    const request = new AbortController();
    current.current = request;
    setView(prev => ({ status: 'loading', models: prev.models, truncated: false, cached: prev.cached }));
    const result = await readModelCatalog(api, source, input, request.signal);
    if (current.current === request && !request.signal.aborted) {
      current.current = null;
      if (result.status === 'ok' || result.status === 'empty') {
        saveCachedCatalog(source, input, result);
        setView({ ...result, cached: false });
      } else {
        const cached = loadCachedCatalog(source, input);
        setView({
          ...result,
          models: cached?.models ?? [],
          truncated: cached?.truncated ?? false,
          cached: Boolean(cached),
        });
      }
    }
  }
  return { view, refresh };
}

function statusText(view: CatalogView, source: CatalogSource) {
  switch (view.status) {
    case 'idle': return '尚未获取，点击按钮获取并保存列表，或下方手填 ID。';
    case 'loading': return '正在获取…';
    case 'ok':
      return view.cached
        ? `已加载上次保存的 ${view.models.length} 个模型${view.truncated ? '（仅显示部分结果）' : ''}。`
        : `本次获取并保存 ${view.models.length} 个模型${view.truncated ? '（仅显示部分结果）' : ''}。`;
    case 'empty': return '本次没有返回模型，已清空旧缓存，可手填 ID。';
    case 'unsupported': return '当前服务或 CLI 版本不支持读取列表，可手填 ID。';
    case 'auth_error': return source === 'api' ? '鉴权失败，请检查当前服务的密钥。' : '鉴权失败，请检查该 CLI 在当前系统账户下的登录状态。';
    case 'rate_limit': return '服务限流，请稍后重试。';
    case 'timeout': return '获取超时，可重试或手填 ID。';
    case 'config_incomplete': return source === 'api' ? '请检查服务协议、地址和密钥；本机回环地址可不填密钥。' : 'CLI 配置不完整，可手填 ID。';
    case 'invalid_response': return '模型列表格式不正确，可手填 ID。';
    case 'busy': return '已有请求正在处理，请稍后重试。';
    case 'unavailable': return source === 'api' ? '暂时无法读取，请检查地址及连接，或手填 ID。' : '暂时读不到该 CLI 的模型列表，可手填 ID。';
  }
}

export function CatalogPicker({
  id, source, catalog, modelId, onChoose, disabled,
}: {
  id: string;
  source: CatalogSource;
  catalog: ReturnType<typeof useModelCatalog>;
  modelId: string;
  onChoose: (model: string) => void;
  disabled: boolean;
}) {
  const { view, refresh } = catalog;
  const name = NAMES[source];
  const fromCli = source !== 'api';
  const known = new Set(view.models.map(model => model.id));
  const listed = known.has(modelId);
  // Prefix model IDs so even an upstream ID literally named "manual" is a normal option.
  const value = listed ? 'id:' + modelId : modelId ? 'manual' : 'default';
  return (
    <div className="field">
      <label htmlFor={id}>{name} 模型列表</label>
      <select
        id={id}
        value={value}
        aria-describedby={id + '-status'}
        disabled={disabled}
        onChange={(e) => {
          if (e.target.value === 'default' && fromCli) onChoose('');
          if (e.target.value.startsWith('id:')) onChoose(e.target.value.slice(3));
        }}
      >
        <option value="default" disabled={!fromCli}>
          {fromCli ? `跟随 ${name} 默认配置` : '请选择获取到的模型'}
        </option>
        {!listed && modelId !== '' && <option value="manual" disabled>当前已填：{modelId}</option>}
        {view.models.length > 0 && (
          <optgroup label={view.cached ? '已保存的模型列表' : '本次获取的模型'}>
            {view.models.map(model => <option key={model.id} value={'id:' + model.id}>
              {model.id}
            </option>)}
          </optgroup>
        )}
      </select>
      <div className="actions">
        <button type="button" className="button compact secondary" disabled={disabled || view.status === 'loading'}
          onClick={() => void refresh()}>获取{name === '反重力' ? '反重力' : ' ' + name + ' '}模型列表</button>
        <small id={id + '-status'} className="muted" role="status">{statusText(view, source)}</small>
      </div>
    </div>
  );
}
