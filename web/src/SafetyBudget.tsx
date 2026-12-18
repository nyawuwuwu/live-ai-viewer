import { useCallback, useState, type FormEvent } from 'react';
import type { OperatorApi } from './api';
import OperatorManualBatteryNote, { type OperatorNoteHealth } from './OperatorManualBatteryNote';
import {
  Field, friendlyError, LoadingOrError, SaveStatus, usePanelData,
} from './operatorForms';
import { decimalValue, exactUnits, integerValue, utf8Length } from './operatorFormValues';
import { decodeReviewSnapshot, validSeenTime, type Unknown } from './operatorUnknownReview';

type ExecutionMode = 'proposal_only' | 'dry_run';
type Rules = {
  execution_mode: ExecutionMode;
  enable_message: boolean;
  enable_gift: boolean;
  min_message_interval_sec: number;
  max_daily_messages: number;
  dedup_window_size: number;
  dedup_similarity_threshold: number;
  blocked_patterns: string[];
  allowed_gift_ids: Partial<Record<'mock', string[]>>;
  max_single_gift_amount_cents: number;
  max_daily_gift_amount_cents: number;
  min_gift_interval_sec: number;
  circuit_breaker_sec: number;
};
type Gift = {
  gift_id: string;
  gift_name: string;
  unit_price_cents: number;
  currency: string;
  allowlisted: boolean;
};
type Catalog = { platform: 'mock'; persistence: 'process_only'; gifts: Gift[] };
const amountFields = [
  ['max_single_gift_amount_cents', '单笔礼物上限（分）', true, 0],
  ['max_daily_gift_amount_cents', '每日礼物额度（分）', true, 0],
  ['min_gift_interval_sec', '礼物间隔（秒）', false, 0],
] as const;
const messageFields = [
  ['min_message_interval_sec', '消息间隔（秒）', false, 0],
  ['max_daily_messages', '每日消息上限（条）', true, 0],
  ['dedup_window_size', '去重窗口（条）', true, 1],
  ['dedup_similarity_threshold', '去重相似度阈值（0–1）', false, 0],
  ['circuit_breaker_sec', '熔断时间（秒）', false, 0],
] as const;
const fields = [...amountFields, ...messageFields] as const;
type NumericField = (typeof fields)[number][0];
type Draft = {
  execution_mode: ExecutionMode;
  enable_message: boolean;
  enable_gift: boolean;
  values: Record<NumericField, string>;
};

function makeDraft(rules: Rules): Draft {
  const values = Object.fromEntries(fields.map(([key, , integer]) => [
    key, integer && !Number.isSafeInteger(rules[key]) ? '' : String(rules[key]),
  ])) as Draft['values'];
  return {
    execution_mode: rules.execution_mode,
    enable_message: rules.enable_message,
    enable_gift: rules.enable_gift,
    values,
  };
}

function buildPatch(draft: Draft, saved: Draft): Partial<Rules> {
  const patch: Partial<Rules> = {};
  if (draft.execution_mode !== saved.execution_mode) patch.execution_mode = draft.execution_mode;
  if (draft.enable_message !== saved.enable_message) patch.enable_message = draft.enable_message;
  if (draft.enable_gift !== saved.enable_gift) patch.enable_gift = draft.enable_gift;
  for (const [key, label, integer, min] of fields) {
    const value = draft.values[key];
    if (value !== saved.values[key]) {
      const parsed = integer
        ? integerValue(value, label, min, key === 'dedup_window_size' ? 1000 : Number.MAX_SAFE_INTEGER)
        : decimalValue(value, label, min, key === 'dedup_similarity_threshold' ? 1 : Infinity);
      patch[key] = parsed;
    }
  }
  if (utf8Length(JSON.stringify(patch)) > 8192) throw new Error('本次规则更新超过 8 KiB。');
  return patch;
}

function RecordTime({ timestamp }: { timestamp: number }) {
  const date = new Date(timestamp * 1000);
  if (!Number.isFinite(date.getTime())) return <span>时间不可用</span>;
  return <time dateTime={date.toISOString()}>{date.toLocaleString('zh-CN')}</time>;
}

function UnknownRecords({ api }: { api: OperatorApi }) {
  const load = useCallback(
    async (signal: AbortSignal) => decodeReviewSnapshot(await api.get<unknown>('/v1/safety/review', signal)),
    [api],
  );
  const { state, reload } = usePanelData(load);

  const [toast, setToast] = useState('');
  const [error, setError] = useState('');
  const [busyId, setBusyId] = useState<string | null>(null);
  async function markSeen(executionId: string) {
    if (busyId !== null || state.kind !== 'ready') return;
    const persistence = state.value.persistence;
    setBusyId(executionId);
    setToast('');
    setError('');
    try {
      const result = await api.post<Pick<Unknown, 'execution_id' | 'seen_locally_at'
        | 'manual_review_required' | 'retry_allowed'> & { persistence: typeof persistence }>(
        '/v1/safety/unknown/acknowledge', { execution_id: executionId },
      );
      const timestamp = result.seen_locally_at;
      if (!validSeenTime(timestamp) || result.execution_id !== executionId || result.persistence !== persistence
        || result.manual_review_required !== true || result.retry_allowed !== false)
        throw new Error('Unconfirmed review acknowledgement');
      reload(); // The shown marker comes from current scoped audit data, not an optimistic overlay.
      setToast('已收到查看回执。以当前列表显示为准。');
    } catch (issue) {
      setError(friendlyError(issue, true));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <section className="card" aria-labelledby="unknown-heading">
      <div className="section-header">
        <h2 id="unknown-heading">结果未知 · 人工核对</h2>
        {state.kind === 'ready' && (
          <button type="button" className="button secondary" disabled={busyId !== null} onClick={() => { setToast(''); setError(''); reload(); }}>刷新记录</button>
        )}
      </div>
      <p className="muted">
        列表优先显示未查看记录，最多 20 条。请凭执行编号对照你自己的记录。已查看只记录查看时间，不会确认结果、释放额度或重试。
        {state.kind === 'ready' && (state.value.persistence === 'private_local_audit'
          ? ' 继续使用同一原审计文件与本机数据目录重启后，仍可看到原记录的查看标记。'
          : ' 当前服务不提供持久查看标记。')}
      </p>
      {state.kind === 'ready' && state.value.has_more_unreviewed === true && (
        <p className="notice" role="status">还有未查看的记录，标为已查看后可见下一条。</p>
      )}
      {toast && <p role="status" className="notice">{toast}</p>}
      {error && <p role="alert" className="notice error">{error}</p>}
      <LoadingOrError state={state} reload={reload} />
      {state.kind === 'ready' && (
        state.value.records.length === 0
          ? <p className="notice">当前 Mock 房间没有待核对记录。</p>
          : <ul className="grid gap-3">
              {state.value.records.map((row) => {
                const viewed = row.seen_locally_at;
                return <li key={row.execution_id} className="border border-current/15 rounded-md p-3">
                  <span className="tag">结果未知</span>{' '}
                  <strong>{row.proposal_type === 'send_gift' ? '礼物建议' : row.proposal_type === 'send_message' ? '消息建议' : '静默建议'}</strong>
                  <dl>
                    <dt>执行编号</dt><dd className="break-all"><code>{row.execution_id}</code></dd>
                    <dt>记录时间（本地）</dt><dd><RecordTime timestamp={row.created_at} /></dd>
                    <dt>仍占用额度</dt>
                    <dd>{exactUnits(row.reserved_amount_cents)} {row.currency === 'CNY' ? '分' : row.currency ? `${row.currency} 最小单位` : '（无币种记录）'}</dd>
                  </dl>
                  {viewed == null ? (
                    <button type="button" className="button secondary" disabled={busyId !== null}
                      onClick={() => markSeen(row.execution_id)}>
                      {busyId === row.execution_id ? '记录中…' : '标为已查看（仅本地）'}
                    </button>
                  ) : <p className="muted">本地已查看：<RecordTime timestamp={viewed} />；仍待人工核对。</p>}
                </li>;
              })}
            </ul>
      )}
    </section>
  );
}

function BudgetEditor({ api, initial, reload }: {
  api: OperatorApi; initial: Rules; reload: () => void;
}) {
  const [effective, setEffective] = useState(initial);
  const [draft, setDraft] = useState(() => makeDraft(initial));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const saved = makeDraft(effective);
  const dirty = JSON.stringify(draft) !== JSON.stringify(saved);

  function change(next: Draft) {
    setDraft(next);
    setError('');
    setMessage('');
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!dirty || saving) return;
    setError('');
    setMessage('');
    let patch: Partial<Rules>;
    try {
      patch = buildPatch(draft, saved);
    } catch (issue) {
      setError(issue instanceof Error ? issue.message : '请检查预算规则。');
      return;
    }
    setSaving(true);
    try {
      const canonical = await api.patch<Rules>('/v1/settings', patch);
      setEffective(canonical);
      setDraft(makeDraft(canonical));
      setMessage('已应用到当前本地 Mock 会话。未发送任何消息或礼物。');
    } catch (issue) {
      setError(friendlyError(issue, true));
    } finally {
      setSaving(false);
    }
  }

  function numericField([key, title, integer]: (typeof fields)[number]) {
    const oversized = integer && !Number.isSafeInteger(effective[key]);
    return (
      <Field key={key} label={title} help={
        oversized ? '原值超出浏览器可精确显示范围。留空保留原值；填写可显式替换。'
          : key === 'dedup_window_size' ? '1–1,000 条' : undefined
      }>
        <input
          type="text"
          inputMode={integer ? 'numeric' : 'decimal'}
          value={draft.values[key]}
          autoComplete="off"
          onChange={(event) => change({ ...draft, values: { ...draft.values, [key]: event.target.value } })}
        />
      </Field>
    );
  }

  return (
    <form onSubmit={submit} noValidate>
      <fieldset className="grid gap-4" disabled={saving}>
        <section className="card" aria-labelledby="rules-heading">
          <div className="section-header">
            <h2 id="rules-heading">运行护栏</h2>
            <span className="tag">当前：{effective.execution_mode === 'dry_run' ? '模拟执行' : '仅记录建议'}</span>
          </div>
          <p className="muted">这个控制台只运行 Mock。即使打开下方的模拟许可，也不会对真实平台写入。</p>
          <Field label="运行模式" help="仅建议会记录提案；模拟执行会继续检查风控，但不会发出。">
            <select value={draft.execution_mode} onChange={(event) =>
              change({ ...draft, execution_mode: event.target.value === 'dry_run' ? 'dry_run' : 'proposal_only' })
            }>
              <option value="proposal_only">仅记录建议</option>
              <option value="dry_run">模拟执行与风控检查</option>
            </select>
          </Field>
          <div className="form-grid">
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={draft.enable_message}
                onChange={(event) => change({ ...draft, enable_message: event.target.checked })} />
              模拟许可：消息
            </label>
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={draft.enable_gift}
                onChange={(event) => change({ ...draft, enable_gift: event.target.checked })} />
              模拟许可：礼物
            </label>
          </div>
        </section>
        <section className="card" aria-labelledby="gifts-heading">
          <h2 id="gifts-heading">礼物额度</h2>
          <p className="muted">金额只填整数分，1 元 = 100 分；0 表示不分配付费额度。这里没有真实扣款。</p>
          <div className="form-grid">{amountFields.map(numericField)}</div>
        </section>
        <section className="card" aria-labelledby="message-rules-heading">
          <h2 id="message-rules-heading">消息、去重与熔断</h2>
          <div className="form-grid">{messageFields.map(numericField)}</div>
          <Field label="屏蔽规则（只读）" help="网页不接受正则变更；如确需维护，请在可信的本地规则文件中修改并重新启动服务。">
            <textarea readOnly rows={4} spellCheck={false} placeholder="未配置屏蔽规则"
              value={effective.blocked_patterns.join('\n')} />
          </Field>
        </section>
        <section className="card">
          <SaveStatus message={message} error={error} dirty={dirty} />
          <div className="actions">
            <button type="submit" className="button" disabled={!dirty || saving}>{saving ? '正在保存…' : '保存本地规则'}</button>
            <button type="button" className="button secondary" onClick={reload}>
              {dirty ? '放弃草稿并重新读取' : '重新读取'}
            </button>
          </div>
        </section>
      </fieldset>
    </form>
  );
}

function GiftEditor({ api, initial, reload }: { api: OperatorApi; initial: Catalog; reload: () => void }) {
  const giftIds = (value: Catalog) => value.gifts.filter((gift) => gift.allowlisted).map((gift) => gift.gift_id).sort();
  const [catalog, setCatalog] = useState(initial);
  const [selected, setSelected] = useState(() => giftIds(initial));
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const dirty = JSON.stringify(selected) !== JSON.stringify(giftIds(catalog));

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!dirty || saving) return;
    setSaving(true);
    setMessage('');
    setError('');
    try {
      const canonical = await api.put<Catalog>('/v1/gifts', { allowed_gift_ids: selected });
      setCatalog(canonical);
      setSelected(giftIds(canonical));
      setMessage('当前 Mock 白名单已更新，不会发送礼物。');
    } catch (issue) {
      setError(friendlyError(issue, true));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={submit}>
      <fieldset disabled={saving} className="grid gap-3">
        <legend>可模拟使用的礼物</legend>
        {catalog.gifts.length === 0 ? (
          <p className="notice">本地服务没有提供礼物目录。</p>
        ) : catalog.gifts.map((gift) => (
          <label key={gift.gift_id} className="flex items-center gap-2 break-words">
            <input type="checkbox" checked={selected.includes(gift.gift_id)}
              onChange={(event) => {
                setSelected(event.target.checked ? [...selected, gift.gift_id].sort() : selected.filter((id) => id !== gift.gift_id));
                setError('');
                setMessage('');
              }} />
            <span>{gift.gift_name}</span>
            <small className="muted break-words">（{exactUnits(gift.unit_price_cents)} 分/个）</small>
          </label>
        ))}
        <SaveStatus message={message} error={error} dirty={dirty} />
        <div className="actions">
          <button type="submit" className="button" disabled={!dirty || saving}>{saving ? '正在保存…' : '保存礼物白名单'}</button>
          <button type="button" className="button secondary" onClick={reload}>{dirty ? '放弃白名单草稿' : '刷新礼物目录'}</button>
        </div>
      </fieldset>
    </form>
  );
}

function GiftAllowlist({ api }: { api: OperatorApi }) {
  const load = useCallback((signal: AbortSignal) => api.get<Catalog>('/v1/gifts', signal), [api]);
  const { state, reload } = usePanelData(load);
  return (
    <section className="card" aria-labelledby="gift-list-heading">
      <h2 id="gift-list-heading">礼物白名单</h2>
      <p className="muted">只使用服务端 Mock 平台的目录。这里修改的是当前进程内的模拟名单。</p>
      <LoadingOrError state={state} reload={reload} />
      {state.kind === 'ready' && <GiftEditor api={api} initial={state.value} reload={reload} />}
    </section>
  );
}

export default function SafetyBudget({ api, ...noteHealth }: { api: OperatorApi } & OperatorNoteHealth) {
  const load = useCallback((signal: AbortSignal) => api.get<Rules>('/v1/settings', signal), [api]);
  const { state, reload } = usePanelData(load);
  return (
    <section aria-labelledby="safety-heading" className="grid gap-4">
      <header className="page-heading">
        <p className="eyebrow">本地权限与审计</p>
        <h1 id="safety-heading">安全与预算</h1>
        <p className="muted">由操作者更新规则，Agent 不能放宽权限。</p>
      </header>
      <LoadingOrError state={state} reload={reload} />
      {state.kind === 'ready' && <BudgetEditor api={api} initial={state.value} reload={reload} />}
      <GiftAllowlist api={api} />
      <OperatorManualBatteryNote api={api} {...noteHealth} />
      <UnknownRecords api={api} />
    </section>
  );
}
