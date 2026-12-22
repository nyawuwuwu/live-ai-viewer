import { useState, useEffect } from 'react';
import { ApiError, type OperatorApi } from './api';
import { acknowledgeDeliveryReceipt, giftReviewGate, changeDeliveryPermission,
  type GiftReviewOptions } from './watchDeliveryPermissions';

export type Outputs = GiftReviewOptions & {
  chat: boolean;
  gift: boolean;
  once: number;
  daily: number;
  used: number;
  revision: number;
  budget_unavailable?: boolean;
  scanned: boolean;
  scan_pending?: boolean;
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
  battery_balance?: number | null;
  logged_in?: boolean;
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

const GIFT_DELIVERY_LABELS: Record<string, string> = {
  submitted: '已提交，以平台为准',
  blocked: '未送出，额度已释放',
  unknown: '结果不明，额度已保留',
};

function toErrorMessage(err: unknown): string {
  if (err instanceof ApiError && err.code === 'gift_review_required') {
    return '送礼仍锁定：请等待未决回执；结果不明的礼物须先人工核对账单。';
  }
  if (err instanceof ApiError && err.code === 'no_unknown_receipt') {
    return '当前已没有待核对的礼物，无需重复确认。';
  }
  if (err instanceof ApiError && err.code === 'stale_gift_review') {
    return '待核对记录已更新，本次未确认。请核对当前显示的那一笔。';
  }
  if (err instanceof ApiError && err.code === 'budget_unavailable') {
    return '暂时无法读取电池账本，送礼保持锁定，请稍后重试。';
  }
  if (err instanceof ApiError && err.code === 'stale') {
    return '观看状态已变化，本次操作未生效。请核对最新状态后重试。';
  }
  if (err instanceof Error && err.message.trim().length > 0) {
    return '未保存，请核对直播状态和额度后重试。';
  }
  if (typeof err === 'string' && err.trim().length > 0) {
    return err;
  }
  return '操作失败，请稍后重试';
}

export default function DeliveryControls({ api, info, refresh, reason }: DeliveryControlsProps) {
  const o = info?.outputs;
  const backgroundWatching = Boolean(info?.id && info.source === 'page' &&
      !['idle', 'offline', 'closed', 'error', 'stopping', 'cleanup_unknown'].includes(info.status));
  const balance = backgroundWatching && info?.exact_room && info.logged_in === true &&
      ['playing', 'chat_only'].includes(info.status) ? info.battery_balance : null;
  const serverOnce = o?.once;
  const serverDaily = o?.daily;

  const [chatBusy, setChatBusy] = useState(false);
  const [chatError, setChatError] = useState('');

  const [giftBusy, setGiftBusy] = useState(false);
  const [giftError, setGiftError] = useState('');

  const [limitsBusy, setLimitsBusy] = useState(false);
  const [limitsError, setLimitsError] = useState('');

  const [rescanBusy, setRescanBusy] = useState(false);
  const [reviewBusy, setReviewBusy] = useState(false);
  const [wlBusy, setWlBusy] = useState(false);
  const [wlStaleOutputs, setWlStaleOutputs] = useState<Outputs | null>(null);
  const [wlWatchId, setWlWatchId] = useState<string | undefined>(info?.id);

  useEffect(() => {
    if (info?.id !== wlWatchId) {
      setWlWatchId(info?.id);
      setWlStaleOutputs(null);
      return;
    }
    if (wlStaleOutputs && o && o !== wlStaleOutputs) {
      setWlStaleOutputs(null);
    }
  }, [info?.id, o, wlStaleOutputs, wlWatchId]);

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

  const wlNeedsRefresh = Boolean(wlStaleOutputs && o === wlStaleOutputs);
  const pageReady = Boolean(info?.can_write && !reason);
  const budgetReason = o?.budget_unavailable ? '电池账本暂时无法读取，已停用送礼。恢复后需要手动开启。'
    : wlBusy ? '白名单保存中，请等待刷新完成后再开启送礼。'
    : wlNeedsRefresh ? '白名单状态待刷新，请等待状态同步后再开启送礼。'
    : limitsDirty ? '请先保存修改后的送礼上限。'
    : !o ? '' : !o.once || !o.daily ? '送礼需先填写并保存两项大于 0 元的上限。'
    : o.used >= o.daily ? '今日送礼额度已用完。' : '';

  const canInspectGifts = pageReady && Boolean(o && o.once > 0 && !o.budget_unavailable);
  const giftGate = giftReviewGate(o);
  const giftLocked = giftGate.kind !== 'ready';
  const hasGiftBudget = o !== undefined && !o.budget_unavailable && o.once > 0 && o.daily > o.used;
  const canToggleChat = info !== undefined && (chatOn || pageReady);
  const canToggleGift = info !== undefined && (giftOn || (pageReady && hasGiftBudget && !giftLocked));

  async function toggleChat(): Promise<void> {
    if (chatBusy || !info || !canToggleChat) {
      return;
    }
    const current = info.outputs;
    setChatBusy(true);
    setChatError('');
    try {
      await changeDeliveryPermission(api, info.id, current, 'chat');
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
    if (giftBusy || !info || !canToggleGift || (!giftOn && (wlBusy || wlNeedsRefresh))) {
      return;
    }
    const current = info.outputs;
    setGiftBusy(true);
    setGiftError('');
    try {
      await changeDeliveryPermission(api, info.id, current, 'gift');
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

  async function acknowledgeGiftReview(): Promise<void> {
    if (reviewBusy || !info?.id || giftGate.kind !== 'receipt') return;
    setReviewBusy(true);
    setGiftError('');
    try {
      // Acknowledge only the displayed receipt, not any later item.
      await acknowledgeDeliveryReceipt(api, info.id, info.outputs.revision, giftGate.receipt);
    } catch (err) {
      setGiftError(toErrorMessage(err));
    }
    try {
      await refresh();
    } catch (err) {
      setGiftError((prev) => prev || toErrorMessage(err));
    } finally {
      setReviewBusy(false);
    }
  }

  async function rescanGifts(): Promise<void> {
    if (rescanBusy || giftBusy || !info?.id || !canInspectGifts) {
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
    if (wlBusy || giftBusy || !info?.id || !canInspectGifts || !o?.scanned) {
      return;
    }
    const previousOutputs = info.outputs;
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
      setWlStaleOutputs(previousOutputs);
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
    if (limitsBusy) {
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
        <span className="tag">{chatOn || giftOn ? '互动已开' : pageReady ? '可开启' : info?.id ? '仅本地' : '未观看'}</span>
      </div>

      <p className="muted" id="watch-gift-lifecycle">
        送礼开启后会自动扣电池，不逐笔确认。关闭工作台标签页只会停止该页的屏幕共享，不会停止后台观看，也不会关闭已开启的送礼。
        离开前请点「停止观看」或「退出」，确认已停止再关页。
      </p>

      {reason && <p className="notice" id="watch-delivery-reason">{reason}</p>}
      <div className="field">
        <div className="section-header">
          <span>发弹幕</span>
          <button
            type="button"
            role="switch"
            aria-checked={chatOn}
            aria-label="发弹幕"
            aria-describedby={reason ? 'watch-delivery-reason' : undefined}
            className={chatOn ? 'button compact' : 'button secondary compact'}
            disabled={chatBusy || (!chatOn && giftBusy) || !canToggleChat}
            onClick={() => {
              void toggleChat();
            }}
          >
            {chatBusy ? '处理中…' : chatOn ? '已开启' : '已关闭'}
          </button>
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
          <button
            type="button"
            role="switch"
            aria-checked={giftOn}
            aria-label="送礼物"
            aria-describedby={['watch-gift-lifecycle', 'watch-gift-scope', reason && 'watch-delivery-reason', budgetReason && 'watch-gift-reason', giftLocked && 'watch-gift-review'].filter(Boolean).join(' ')}
            className={giftOn ? 'button compact' : 'button secondary compact'}
            disabled={giftBusy || !canToggleGift || (!giftOn && (chatBusy || reviewBusy || limitsDirty || limitsBusy || wlBusy || wlNeedsRefresh))}
            onClick={() => {
              void toggleGift();
            }}
          >
            {giftBusy ? '处理中…' : giftOn ? '已开启' : '已关闭'}
          </button>
        </div>
        <p className="muted" id="watch-gift-scope">
          {whitelistCount > 0
            ? "仅按单次上限与白名单过滤礼物（不再按类型过滤）。"
            : "仅按单次上限过滤礼物（不再按类型过滤），白名单为空表示不限种类。"}
        </p>
        {giftLocked && (
          <div id="watch-gift-review" className="notice">
            {giftGate.kind === 'receipt' ? <>
              <p>
                账本日 {giftGate.receipt.day}（北京时间） · {giftGate.receipt.name} × {giftGate.receipt.quantity}
                {' · '}单个 {giftGate.receipt.unit} 电池，合计 {giftGate.receipt.total} 电池（{formatYuan(giftGate.receipt.total)}）
                {' · '}{giftGate.receipt.delivery === 'pending' ? '未收到最终回执' : '结果不明'}
              </p>
              <p>本地核对编号（非平台订单号）：<code>{giftGate.receipt.reference}</code></p>
              <p>请在 B 站核对这一笔，不要重送。核对不释放保留额度，也不会开启送礼；如有其他待核对记录，需逐笔处理。</p>
              <button type="button" className="button secondary compact" disabled={reviewBusy || !info?.id}
                onClick={() => void acknowledgeGiftReview()}>
                我已在 B 站核对这一笔
              </button>
            </> : giftGate.kind === 'pending'
              ? <p>还有未决互动回执，暂不能重新开启送礼。请等待回执，不要重送。</p>
              : <p>暂时无法读取可核对的送礼记录。送礼保持锁定，请刷新后再核对，不要重送。</p>}
          </div>
        )}
        {giftError ? (
          <div className="notice error" role="alert">
            {giftError}
          </div>
        ) : null}
      </div>

      {budgetReason && <p className="muted" id="watch-gift-reason">{budgetReason}</p>}

      {o && canInspectGifts ? (
        <div className="field">
          <div className="section-header">
            <span className="muted">
              {!o.scanned
                ? '扫描礼物 / 编辑白名单'
                : (o.all_menu?.length ?? o.menu.length) === 0
                  ? '未扫到可送礼物'
                  : `白名单：${o.whitelist?.length ? `仅允许已选 ${o.whitelist.length} 种` : '未限定（允许全部已核价礼物）'}`}
            </span>
            <div className="actions">
              {(o.whitelist?.length ?? 0) > 0 && (
                <button
                  type="button"
                  className="button secondary compact"
                  disabled={wlBusy || giftBusy || !o.scanned}
                  onClick={() => void updateWhitelist([])}
                >
                  全部允许
                </button>
              )}
              <button
                type="button"
                className="button secondary compact"
                disabled={rescanBusy || giftBusy}
                onClick={() => void rescanGifts()}
              >
                {rescanBusy ? '请求中…' : o.scanned || o.scan_pending ? '重扫礼物' : '扫描礼物'}
              </button>
            </div>
          </div>
          {!o.scanned ? (
            <div className="notice" role="status">
              {o.scan_pending ? '正在读取网页礼物…' : '只读扫描不会开启送礼或扣费。扫描后可先设置白名单。'}
            </div>
          ) : (o.all_menu?.length ?? o.menu.length) === 0 ? (
            <div className="notice error" role="status">
              当前单次上限内未扫到可送礼物，可调高单次上限或点击右上「重扫礼物」重试。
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
                      disabled={wlBusy || giftBusy || !o.scanned}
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
                  <small>{row.time}</small> {row.name} × {row.quantity}（{formatYuan(row.total)}）· {GIFT_DELIVERY_LABELS[row.delivery] ?? row.delivery}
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
          ? `今日已用 ${formatYuan(o.used)} / ${formatYuan(o.daily)} · 含待核对${o.day ? `（${o.day}）` : ''}`
          : '今日已用将在开始观看后显示（北京时间每日重置）'}
      </p>
      </>}
      {typeof balance === 'number' ? (
        <p className="muted">账号当前余额：{balance} 电池（约 {formatYuan(balance)}，仅本机可见）</p>
      ) : backgroundWatching ? (
        <p className="muted">账号当前余额：未读取（登录后看播可见）</p>
      ) : null}
    </section>
  );
}
