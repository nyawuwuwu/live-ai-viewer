import { useEffect, useRef, useState } from 'react'
import { ApiError, type OperatorApi } from './api'

export interface OwnerMessageHistoryItem {
  sequence: number
  id: string
  state: 'idle' | 'queued' | 'sending' | 'forwarded' | 'unknown' | 'not_sent'
  reason: string
  notice?: string
}

export interface OwnerMessageReceipt extends OwnerMessageHistoryItem {
  run: string
  available?: boolean
  gift_blocker?: string
  recent?: OwnerMessageHistoryItem[]
}

type Attempt = { id: string, sequence: number, text: string }
const giftHints: Record<string, string> = {
  read_only: '共享标签页仅可陪看，不能送礼。',
  login_required: 'B 站未登录，不能送礼。',
  unverified: '只有房间已核实、后台视频正常时才可送礼。',
  budget_unavailable: '礼物额度记录暂不可用，不能送礼。',
  previous_unknown: '上一笔礼物结果未知，已停止送礼，不会自动重试。',
  gift_off: '送礼开关未开启，带话不会打开它。',
  receipt_pending: '上一笔仍在等回执，暂不能送礼。',
  cooldown: '上一笔礼物仍在冷却，暂不能再送。',
  budget: '可用额度不足以送出当前允许的礼物。',
  midnight_guard: '北京时间 23:59:45 至 23:59:59 暂停送礼，避免跨日记账。',
  scanning: '正在识别礼物，识别完成前不能送礼。',
  no_allowed_gift: '未找到符合白名单的已识别礼物。',
}

function statusText(item?: Pick<OwnerMessageHistoryItem, 'state' | 'reason'>) {
  switch (item?.state) {
    case 'queued': return '已排队，等 AI 观众下一轮读取。'
    case 'sending': return '正在交给当前模型…'
    case 'forwarded': return '已交给本轮客户端；是否送礼以礼物回执为准。'
    case 'unknown': return '未确认模型收到，不会自动重发。'
    case 'not_sent': return ({
      expired: '等待下一轮超时，带话未发出。',
      run_ended: '本轮已结束，带话未发出。',
      stream_ended: '直播已结束，带话未发出。',
      room_unverified: '房间未核实，带话未发出。',
      settings_changed: '模型或采集设置已变化，带话未发出。',
    } as Record<string, string>)[item.reason] || '带话未发出。'
    default: return ''
  }
}

function mergedHistory(receipt?: OwnerMessageReceipt, local?: OwnerMessageReceipt): OwnerMessageHistoryItem[] {
  const bySeq = new Map<number, OwnerMessageHistoryItem>()
  const add = (row?: OwnerMessageHistoryItem) => {
    if (!row || !row.sequence || row.state === 'idle') return
    bySeq.set(row.sequence, row)
  }
  for (const row of receipt?.recent ?? []) add(row)
  if (receipt && receipt.sequence > 0 && !bySeq.has(receipt.sequence)) add(receipt)
  if (local && local.sequence > 0) {
    const existing = bySeq.get(local.sequence)
    if (!existing) add(local)
  }
  return [...bySeq.values()].sort((a, b) => b.sequence - a.sequence)
}

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
}

export default function OwnerMessageBox({api, receipt, watchId, room, disabled, refresh}: {
  api: OperatorApi, receipt?: OwnerMessageReceipt, watchId: string, room: string,
  disabled: boolean, refresh: () => Promise<void>,
}) {
  const [draft, setDraft] = useState('')
  const [local, setLocal] = useState<OwnerMessageReceipt | undefined>()
  const [attempt, setAttempt] = useState<Attempt | undefined>()
  const [alert, setAlert] = useState('')
  const [busy, setBusy] = useState(false)
  const submitting = useRef(false)
  const state = local && local.sequence > (receipt?.sequence ?? 0) ? local : receipt
  const history = mergedHistory(receipt, local)
  const uncertain = Boolean(attempt && alert && (receipt?.sequence ?? 0) < attempt.sequence)
  const canSend = Boolean(!disabled && !busy && receipt?.available && receipt.run
    && state?.state !== 'queued' && state?.state !== 'sending' && draft.trim())

  useEffect(() => {
    if (!attempt || !receipt || receipt.sequence < attempt.sequence) return
    if (receipt.id === attempt.id) {
      setDraft(value => value === attempt.text ? '' : value)
      setAlert('')
    } else {
      setAlert('这次未送出：本轮已有更新的带话。你可以重新发送。')
    }
    setAttempt(undefined)
  }, [attempt, receipt])

  async function send() {
    if (submitting.current || !canSend || !receipt) return
    submitting.current = true
    setBusy(true)
    setAlert('')
    try {
      const pending = attempt ?? { id: requestId(), sequence: (state?.sequence ?? 0) + 1, text: draft.trim() }
      setAttempt(pending)
      const accepted = await api.post<OwnerMessageReceipt>('/v1/watch/owner-message', {
        id: watchId, room, run: receipt.run, sequence: pending.sequence, request_id: pending.id, text: pending.text,
      })
      setLocal(accepted)
      setDraft('')
      setAttempt(undefined)
    } catch (error) {
      if (error instanceof ApiError && error.code === 'invalid_owner_message') {
        setAlert('带话为空、太长或包含不受支持的字符、密码或密钥。请检查后再发送。')
        setAttempt(undefined)
      } else if (error instanceof ApiError && error.status === 409) {
        setAlert(error.code === 'owner_message_pending' ? '上一条还在排队或发送中，本条未发出。'
          : '本轮状态已变化，这条带话没有发送。')
        setAttempt(undefined)
      } else {
        setAlert('未确认工作台收到了带话，不会自动重发。也可以手动用同一发送编号检查。')
      }
    } finally {
      await refresh()
      submitting.current = false
      setBusy(false)
    }
  }

  return <form className="field watch-owner-message" aria-label="运行中给她的话" autoComplete="off"
    onSubmit={e => { e.preventDefault(); void send() }}>
    <label htmlFor="watch-owner-message">运行中给她的话</label>
    <div className="watch-owner-message-row">
      <input id="watch-owner-message" maxLength={300} value={draft}
        onChange={e => setDraft(e.target.value)} readOnly={busy || uncertain}
        disabled={disabled || !receipt?.available} aria-describedby="watch-owner-message-help"
        placeholder="例如，送个小礼物鼓励一下主播" />
      <button className="button compact" type="submit" disabled={!canSend}>
        {busy ? '发送中…' : uncertain ? '确认发送' : '发送'}
      </button>
    </div>
    <small id="watch-owner-message-help">
      {!receipt?.available ? 'AI 观众运行后才可输入和发送，启动时不会自动发送。' : '只交给当前 AI 的下一轮，不直接发弹幕或送礼。'}
      {receipt?.available && '所选客户端或服务可能留存，不要发送敏感信息。'}
    </small>
    {receipt?.gift_blocker && giftHints[receipt.gift_blocker] &&
      <small>{giftHints[receipt.gift_blocker]}</small>}
    {history.length === 1 && statusText(history[0]) && <p role="status">{statusText(history[0])}</p>}
    {history.length > 1 && <div className="watch-owner-history" role="status">
      {history.slice(0, 5).map(item => (
        <div key={item.sequence + ':' + item.id}>
          <span>第 {item.sequence} 条：{statusText(item)}</span>
          {item.notice === 'private_quote_blocked' && <span>（已拦截复述）</span>}
        </div>
      ))}
    </div>}
    {history.length <= 1 && receipt?.notice === 'private_quote_blocked' &&
      <p role="status">已拦截对带话的复述，没有显示或发出该回复。</p>}
    {alert && <p role="alert">{alert}</p>}
  </form>
}
