import { useState, useEffect, useRef } from 'react';
import { confirmedInteractionRequest, type DraftContext, type InteractionChannel,
  type InteractionDraft } from './interactionDraft';
import type { OperatorApi } from './api';

export type Outputs = {
  chat: boolean;
  gift: boolean;
  once: number;
  daily: number;
  used: number;
  revision: number;
  budget_unavailable?: boolean;
  scanned: boolean;
  menu: { name: string; unit: number; single_only?: boolean }[];
  all_menu?: { name: string; unit: number; single_only?: boolean }[];
  whitelist?: string[];
  gift_history?: { time: string; name: string; unit: number; quantity: number; total: number; delivery: string }[];
  notice: string;
  day: string;
};

type WatchInfo = {
  id: string;
  source: string;
  status: string;
  exact_room: boolean;
  allowed: boolean;
  can_write: boolean;
  outputs: Outputs;
  runner?: { phase: string };
  external?: boolean;
  agent_age?: number | null;
};

type DeliveryControlsProps = {
  api: OperatorApi;
  info?: WatchInfo;
  refresh: () => Promise<void>;
  reason: string;
  budgetOnly: boolean;
  goToSource: () => void;
  draft: InteractionDraft | null;
  draftContext: DraftContext;
  onPrepare: (channel: InteractionChannel) => void;
  onClearDraft: () => void;
};

function batteriesToYuanInput(batteries: number): string {
  const safe = Number.isFinite(batteries) && batteries > 0 ? Math.trunc(batteries) : 0;
  return (safe / 10).toFixed(1);
}

function formatYuan(batteries: number): string {
  const safe = Number.isFinite(batteries) ? Math.trunc(batteries) : 0;
  return `${(safe / 10).toFixed(1)}元`;
}

function parseYuanToBatteries(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+(?:\.\d+)?$/.test(trimmed)) {
    return null;
  }
  const value = Number(trimmed);
  if (!Number.isFinite(value) || value < 0) {
    return null;
  }
  const scaled = value * 10;
  const rounded = Math.round(scaled);
  if (Math.abs(scaled - rounded) > 1e-6 || !Number.isSafeInteger(rounded)) {
    return null;
  }
  return rounded;
}

function toErrorMessage(err: unknown): string {
  if (err instanceof Error && err.message.trim().length > 0) {
    return '未保存，请核对直播状态和额度后重试。';
  }
  if (typeof err === 'string' && err.trim().length > 0) {
    return err;
  }
  return '操作失败，请稍后重试';
}

export default function DeliveryControls({ api, info, refresh, reason, budgetOnly, goToSource,
  draft, draftContext, onPrepare, onClearDraft }: DeliveryControlsProps) {
  const o = info?.outputs;
  const serverOnce = o?.once;
  const serverDaily = o?.daily;

  const [chatBusy, setChatBusy] = useState(false);
  const [chatError, setChatError] = useState('');

  const [giftBusy, setGiftBusy] = useState(false);
  const [giftError, setGiftError] = useState('');
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [confirmError, setConfirmError] = useState('');
  const confirming = useRef(false);

  const [limitsBusy, setLimitsBusy] = useState(false);
  const [limitsError, setLimitsError] = useState('');

  const [rescanBusy, setRescanBusy] = useState(false);
  const [wlBusy, setWlBusy] = useState(false);

  const [onceInput, setOnceInput] = useState<string>(() =>
    serverOnce === undefined ? '0.0' : batteriesToYuanInput(serverOnce),
  );
  const [dailyInput, setDailyInput] = useState<string>(() =>
    serverDaily === undefined ? '0.0' : batteriesToYuanInput(serverDaily),
  );
  const [limitsDirty, setLimitsDirty] = useState(false);
  const [lastServerLimits, setLastServerLimits] = useState<{
    once: number | undefined;
    daily: number | undefined;
  }>({ once: serverOnce, daily: serverDaily });

  useEffect(() => {
    if (serverOnce === lastServerLimits.once && serverDaily === lastServerLimits.daily) {
      return;
    }
    setLastServerLimits({ once: serverOnce, daily: serverDaily });
    if (!limitsDirty) {
      if (serverOnce !== undefined) {
        setOnceInput(batteriesToYuanInput(serverOnce));
      }
      if (serverDaily !== undefined) {
        setDailyInput(batteriesToYuanInput(serverDaily));
      }
    }
  }, [serverOnce, serverDaily, lastServerLimits.once, lastServerLimits.daily, limitsDirty]);

  const chatOn = o?.chat ?? false;
  const giftOn = o?.gift ?? false;
  const whitelistCount = o?.whitelist?.length ?? 0;

  const activeAgent = info?.runner?.phase === 'running' ||
    (info?.external && info.agent_age != null && info.agent_age < 90);
  const pageReady = Boolean(info?.can_write && activeAgent && !reason);
  const budgetReason = o?.budget_unavailable ? '电池账本暂时无法读取，已停用送礼。恢复后需要手动开启。'
    : limitsDirty ? '请先保存修改后的送礼上限。'
    : !o ? '' : !o.once || !o.daily ? '送礼需先填写并保存两项大于 0 元的上限。'
    : o.used >= o.daily ? '今日送礼额度已用完。' : '';

  const hasGiftBudget = o !== undefined && o.once > 0 && o.daily > o.used;
  const canToggleChat = info !== undefined && (chatOn || pageReady);
  const canToggleGift = info !== undefined && (giftOn || (pageReady && hasGiftBudget));
  const prepareChat = !chatOn && (!pageReady || Boolean(draft));
  const prepareGift = !giftOn && (!pageReady || Boolean(draft));
  const canPrepare = Boolean(draftContext.room && draftContext.watch && !draftContext.blocked &&
    !['offline', 'verify', 'login', 'stopping'].includes(info?.status ?? ''));
  const hasConfirm = Boolean(confirmedInteractionRequest(draft, draftContext, Date.now()));

  function prepare(channel: InteractionChannel) {
    setConfirmError('');
    onPrepare(channel);
  }

  async function confirmInteraction() {
    if (confirming.current || chatBusy || giftBusy || limitsBusy || (draft?.gift && limitsDirty)) return;
    const request = confirmedInteractionRequest(draft, draftContext, Date.now());
    if (!request) return;
    confirming.current = true;
    setConfirmBusy(true);
    setConfirmError('');
    onClearDraft(); // One explicit commitment; do not replay even when the response is lost.
    try {
      await api.post('/v1/watch/permissions', request);
    } catch {
      setConfirmError('未能确认启用，请查看当前开关状态。');
    } finally {
      await refresh();
      confirming.current = false;
      setConfirmBusy(false);
    }
  }

  async function toggleChat(): Promise<void> {
    if (chatBusy || confirming.current || !info || !canToggleChat) {
      return;
    }
    const current = info.outputs;
    onClearDraft();
    setChatBusy(true);
    setChatError('');
    try {
      await api.post('/v1/watch/permissions', {
        id: info.id,
        revision: current.revision,
        chat: !current.chat,
        gift: current.gift,
      });
    } catch (err) {
      setChatError(toErrorMessage(err));
    }
    try {
      await refresh();
    } catch (err) {
      setChatError((prev) => prev || toErrorMessage(err));
    } finally {
      setChatBusy(false);
    }
  }

  async function toggleGift(): Promise<void> {
    if (giftBusy || confirming.current || !info || !canToggleGift) {
      return;
    }
    const current = info.outputs;
    onClearDraft();
    setGiftBusy(true);
    setGiftError('');
    try {
      await api.post('/v1/watch/permissions', {
        id: info.id,
        revision: current.revision,
        chat: current.chat,
        gift: !current.gift,
      });
    } catch (err) {
      setGiftError(toErrorMessage(err));
    }
    try {
      await refresh();
    } catch (err) {
      setGiftError((prev) => prev || toErrorMessage(err));
    } finally {
      setGiftBusy(false);
    }
  }

  async function rescanGifts(): Promise<void> {
    if (rescanBusy || giftBusy || !info || !o?.gift) {
      return;
    }
    setRescanBusy(true);
    setGiftError('');
    try {
      await api.post('/v1/watch/rescan', { id: info.id });
    } catch (err) {
      setGiftError(toErrorMessage(err));
    }
    try {
      await refresh();
    } catch (err) {
      setGiftError((prev) => prev || toErrorMessage(err));
    } finally {
      setRescanBusy(false);
    }
  }

  async function updateWhitelist(names: string[]): Promise<void> {
    if (wlBusy || !info) {
      return;
    }
    setWlBusy(true);
    setGiftError('');
    try {
      await api.post('/v1/watch/gift-whitelist', { id: info.id, revision: info.outputs.revision, names });
    } catch (err) {
      setGiftError(toErrorMessage(err));
    }
    try {
      await refresh();
    } catch (err) {
      setGiftError((prev) => prev || toErrorMessage(err));
    } finally {
      setWlBusy(false);
    }
  }

  function toggleWhitelistItem(name: string): void {
    const current = o?.whitelist ?? [];
    if (current.length === 1 && current[0] === name) {
      setGiftError('取消最后一种礼物会解除限制。要允许全部，请点「全部允许」。要禁止送礼，请关闭送礼开关。');
      return;
    }
    const next = current.includes(name)
      ? current.filter((item) => item !== name)
      : [...current, name];
    void updateWhitelist(next);
  }

  async function saveLimits(): Promise<void> {
    if (limitsBusy || confirming.current) {
      return;
    }
    const once = parseYuanToBatteries(onceInput);
    if (once === null) {
      setLimitsError('单次上限须为非负数，步长 0.1 元（1 电池）');
      return;
    }
    const daily = parseYuanToBatteries(dailyInput);
    if (daily === null) {
      setLimitsError('每日上限须为非负数，步长 0.1 元（1 电池）');
      return;
    }
    if (once > daily) { setLimitsError('单次上限不能高于每日上限。'); return; }
    onClearDraft();
    setLimitsBusy(true);
    setLimitsError('');
    try {
      await api.post('/v1/watch/limits', { once, daily });
      setOnceInput(batteriesToYuanInput(once));
      setDailyInput(batteriesToYuanInput(daily));
      setLimitsDirty(false);
    } catch (err) {
      setLimitsError(toErrorMessage(err));
    }
    try {
      await refresh();
    } catch (err) {
      setLimitsError((prev) => prev || toErrorMessage(err));
    } finally {
      setLimitsBusy(false);
    }
  }

  return (
    <section className="card" aria-label="互动设置">
      <div className="section-header">
        <h2>互动设置</h2>
        <span className="tag">{chatOn || giftOn ? '互动已开' : draft ? '待启用' : pageReady ? '可开启' : info?.id ? '仅本地' : '未观看'}</span>
      </div>

      <p className="muted">
        送礼开启后会自动扣电池，不逐笔确认。
      </p>

      {reason && <p className="notice" id="watch-delivery-reason">{reason}</p>}
      {budgetOnly && <div className="actions"><button className="button secondary compact" type="button" onClick={goToSource}>返回直播陪看</button></div>}
      <div className="field">
        <div className="section-header">
          <span>发弹幕</span>
          {prepareChat ? <button type="button" className="button secondary compact"
            aria-label="预设发弹幕" aria-pressed={draft?.chat ?? false} disabled={!canPrepare || confirmBusy}
            onClick={() => prepare('chat')}>{draft?.chat ? '待启用' : '预设'}</button> : <button
            type="button"
            role="switch"
            aria-checked={chatOn}
            aria-label="发弹幕"
            aria-describedby={reason ? 'watch-delivery-reason' : undefined}
            className={chatOn ? 'button compact' : 'button secondary compact'}
            disabled={chatBusy || giftBusy || confirmBusy || !canToggleChat}
            onClick={() => {
              void toggleChat();
            }}
          >
            {chatBusy ? '处理中…' : chatOn ? '已开启' : '已关闭'}
          </button>}
        </div>
        {chatError ? (
          <div className="notice error" role="alert">
            {chatError}
          </div>
        ) : null}
      </div>

      <div className="field">
        <div className="section-header">
          <span>送礼物</span>
          {prepareGift ? <button type="button" className="button secondary compact"
            aria-label="预设送礼物" aria-pressed={draft?.gift ?? false} disabled={!canPrepare || confirmBusy}
            aria-describedby="watch-gift-scope" onClick={() => prepare('gift')}>{draft?.gift ? '待启用' : '预设'}</button> : <button
            type="button"
            role="switch"
            aria-checked={giftOn}
            aria-label="送礼物"
            aria-describedby={['watch-gift-scope', reason && 'watch-delivery-reason', budgetReason && 'watch-gift-reason'].filter(Boolean).join(' ')}
            className={giftOn ? 'button compact' : 'button secondary compact'}
            disabled={giftBusy || chatBusy || confirmBusy || !canToggleGift || (!giftOn && (limitsDirty || limitsBusy))}
            onClick={() => {
              void toggleGift();
            }}
          >
            {giftBusy ? '处理中…' : giftOn ? '已开启' : '已关闭'}
          </button>}
        </div>
        <p className="muted" id="watch-gift-scope">
          {whitelistCount > 0
            ? "仅选白名单内已核价礼物。"
            : "白名单为空表示不限制礼物种类，只选已核价礼物。"}
        </p>
        {giftError ? (
          <div className="notice error" role="alert">
            {giftError}
          </div>
        ) : null}
      </div>

      {budgetReason && <p className="muted" id="watch-gift-reason">{budgetReason}</p>}
      {draft && <div className="field">
        <p className="muted">房间 {draft.room} · {draft.chat && draft.gift ? '弹幕和送礼' : draft.chat ? '弹幕' : '送礼'}待启用
          {draft.gift && o && hasGiftBudget ? ' · 单次 ' + formatYuan(o.once) + '，今日剩余 ' + formatYuan(o.daily - o.used) : ''}</p>
        {!hasConfirm && <small>{draft.gift && o?.gift_history?.at(-1)?.delivery === 'unknown'
          ? '上一笔送礼结果待核对。' : draft.gift && !hasGiftBudget ? '请先保存送礼上限。' : '房间确认、已登录且观众启动后可启用。'}</small>}
        <div className="actions">
          <button className="button compact" type="button" disabled={!hasConfirm || confirmBusy || chatBusy || giftBusy ||
            limitsBusy || Boolean(draft.gift && limitsDirty)} onClick={() => void confirmInteraction()}>启用本场选择</button>
          <button className="button secondary compact" type="button" onClick={onClearDraft}>取消预设</button>
        </div>
      </div>}
      {confirmBusy && <p role="status">正在启用…</p>}
      {confirmError && <p className="notice error" role="alert">{confirmError}</p>}

      {o?.gift ? (
        <div className="field">
          <div className="section-header">
            <span className="muted">
              {!o.scanned
                ? '正在扫描网页礼物…'
                : (o.all_menu?.length ?? o.menu.length) === 0
                  ? '未扫到可送礼物'
                  : `白名单：${o.whitelist?.length ? `仅允许已选 ${o.whitelist.length} 种` : '未限定（允许全部已核价礼物）'}`}
            </span>
            <div className="actions">
              {(o.whitelist?.length ?? 0) > 0 && (
                <button
                  type="button"
                  className="button secondary compact"
                  disabled={wlBusy || giftBusy}
                  onClick={() => void updateWhitelist([])}
                >
                  全部允许
                </button>
              )}
              <button
                type="button"
                className="button secondary compact"
                disabled={rescanBusy || giftBusy || !info?.can_write}
                onClick={() => void rescanGifts()}
              >
                {rescanBusy ? '重扫中…' : '重扫礼物'}
              </button>
            </div>
          </div>
          {!o.scanned ? (
            <div className="notice" role="status">
              正在读取礼物
            </div>
          ) : (o.all_menu?.length ?? o.menu.length) === 0 ? (
            <div className="notice error" role="status">
              未能核实网页价格，暂不送礼。可点击右上「重扫礼物」重试。
            </div>
          ) : (
            <>
              <div className="muted">首次点击只允许该礼物。之后可增减白名单，点「全部允许」才会解除限制。</div>
              <div className="actions">
                {(o.all_menu ?? o.menu).map((item, idx) => {
                  const wl = o.whitelist ?? [];
                  const selected = wl.includes(item.name);
                  return (
                    <button
                      type="button"
                      key={`${item.name}-${idx}`}
                      aria-pressed={selected}
                      disabled={wlBusy || giftBusy}
                      className={selected ? 'button compact' : 'button secondary compact'}
                      onClick={() => toggleWhitelistItem(item.name)}
                    >
                      {item.name} {formatYuan(item.unit)}
                      {item.single_only ? ' · 单个' : ''}
                    </button>
                  );
                })}
              </div>
              {o.whitelist && o.whitelist.length > 0 && o.menu.length === 0 && (
                <div className="notice error" role="status">
                  当前白名单礼物未在房间面板中找到，AI 本轮不会送礼。
                </div>
              )}
            </>
          )}
        </div>
      ) : null}

      {o && o.notice.trim().length > 0 ? (
        <div className="notice" role="status">
          {o.notice}
        </div>
      ) : null}

      {o?.gift_history && o.gift_history.length > 0 ? (
        <details>
          <summary>本场送礼记录（{o.gift_history.length} 笔）</summary>
          <div className="watch-chat">
            {o.gift_history
              .slice()
              .reverse()
              .map((row, idx) => (
                <div key={`${row.time}-${idx}`}>
                  <small>{row.time}</small> {row.name} × {row.quantity}（{row.total} 电池）· {row.delivery}
                </div>
              ))}
          </div>
        </details>
      ) : null}

      {!o?.budget_unavailable && <>
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          void saveLimits();
        }}
      >
        <div className="field">
          <label htmlFor="delivery-limit-once">单次上限（元）</label>
          <input
            id="delivery-limit-once"
            type="number"
            inputMode="decimal"
            min="0"
            step="0.1"
            value={onceInput}
            disabled={limitsBusy}
            onChange={(e) => {
              setOnceInput(e.target.value);
              setLimitsDirty(true);
              if (limitsError) {
                setLimitsError('');
              }
            }}
          />
        </div>

        <div className="field">
          <label htmlFor="delivery-limit-daily">每日上限（元）</label>
          <input
            id="delivery-limit-daily"
            type="number"
            inputMode="decimal"
            min="0"
            step="0.1"
            value={dailyInput}
            disabled={limitsBusy}
            onChange={(e) => {
              setDailyInput(e.target.value);
              setLimitsDirty(true);
              if (limitsError) {
                setLimitsError('');
              }
            }}
          />
        </div>

        <div className="actions">
          <button
            type="submit"
            className="button secondary compact"
            disabled={limitsBusy}
          >
            {limitsBusy ? '保存中…' : '保存上限'}
          </button>
          <span className="muted">保存后会关闭送礼</span>
        </div>

        {limitsError ? (
          <div className="notice error" role="alert">
            {limitsError}
          </div>
        ) : null}
      </form>

      <p className="muted">
        {o
          ? `今日已用（含待核对） ${formatYuan(o.used)} / ${formatYuan(o.daily)}（${o.day ? `${o.day}，` : ''}按北京时间重置）`
          : '今日已用（含待核对） 开始观看后显示（按北京时间重置）'}
      </p>
      </>}
    </section>
  );
}
