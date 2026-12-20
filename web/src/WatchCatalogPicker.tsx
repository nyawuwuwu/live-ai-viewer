import { useLayoutEffect, useState } from 'react';
import type { OperatorApi } from './api';
import {
  catalogStorageKey,
  CatalogSession,
  IDLE_CATALOG,
  type CatalogView,
  type CatalogApiInput,
  type CatalogSource,
} from './watchModelCatalog';

const NAMES = { api: 'API', codex: 'Codex', agy: '反重力' };
export function useModelCatalog(api: OperatorApi, source: CatalogSource, input?: CatalogApiInput, credentialRevision = 0) {
  const [session] = useState(() => new CatalogSession());
  const scopeKey = catalogStorageKey(source, input);
  const [view, setView] = useState<CatalogView>(IDLE_CATALOG);
  useLayoutEffect(() => {
    session.bind(api, source, input, credentialRevision, setView);
    return () => session.cancel();
    // Only actual credential changes matter, not a new draft object of the same value.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, api, source, scopeKey, input?.api_key, input?.clear_key, credentialRevision]);
  return { view, refresh: () => session.refresh() };
}

function statusText(view: CatalogView, source: CatalogSource) {
  switch (view.status) {
    case 'idle': return '尚未获取，点击按钮获取列表，或下方手填 ID。';
    case 'loading': return '正在获取…';
    case 'ok':
      if (view.sessionOnly) return `本次获取 ${view.models.length} 个模型${view.truncated ? '（仅显示部分结果）' : ''}。草稿密钥对应的列表仅在当前页面保留。`;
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
          <optgroup label={view.cached ? '上次获取的模型列表' : '本次获取的模型'}>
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
