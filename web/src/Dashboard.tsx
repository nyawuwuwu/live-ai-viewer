import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ApiError, apiErrorMessage, OPERATOR_TOKEN_PATTERN } from './api'
import type { EventRow, OperatorApi, ViewerStatus } from './api'
import { copyText } from './clipboard'

type Feedback = { message: string; failed?: boolean }
type Action = 'invite' | 'unbind' | 'steer' | 'pause'
interface Invite { invite_token: string; expires_in_sec: number }

const eventLabels: Record<string, string> = {
  chat_message: '弹幕', gift: '礼物事件', super_chat: '醒目留言',
  membership: '会员事件', asr_transcript: '本地转写', audio_clip: '音频样本',
  vision_frame: '图像样本', room_status: '直播状态',
}

function readableTime(ts: number): string {
  if (!Number.isFinite(ts) || ts < 0) return '—'
  if (ts >= 946684800 && ts <= 4_102_444_800) {
    return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })
  }
  const seconds = Math.floor(ts)
  return `+${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

function eventText(row: EventRow): string {
  if (row.kind === 'room_status') {
    return row.is_live === true ? '模拟直播开始' : row.is_live === false ? '模拟直播结束' : '状态更新'
  }
  if (row.text) return row.text
  if (row.gift_name || row.tier_name) return `${row.gift_name ?? row.tier_name} ×${row.count ?? 1}`
  if (row.kind === 'vision_frame') return '本地测试画面'
  if (row.kind === 'audio_clip') return '本地测试音频'
  return '收到一条模拟事件'
}

export default function Dashboard({ api, status, onRefresh }: {
  api: OperatorApi
  status: ViewerStatus
  onRefresh: () => void
}) {
  const [busy, setBusy] = useState<Action | null>(null)
  const busyGate = useRef(false)
  const [feedback, setFeedback] = useState<Feedback | null>(null)
  const [invite, setInvite] = useState<Invite | null>(null)
  const [showInvite, setShowInvite] = useState(false)
  const [confirmUnbind, setConfirmUnbind] = useState(false)
  const [directive, setDirective] = useState('')
  const inviteInput = useRef<HTMLInputElement>(null)
  const lifecycle = useRef<AbortController | null>(null)
  const { binding, room, safety } = status
  const pendingInvite = binding.invite_pending === true || invite !== null
  const bindingLabel = binding.bound ? '已绑定' : pendingInvite ? '邀请待使用' : '未绑定'

  useEffect(() => {
    const controller = new AbortController()
    lifecycle.current = controller
    return () => { controller.abort(); lifecycle.current = null }
  }, [])
  useEffect(() => {
    if (!invite) return
    const timer = window.setTimeout(() => { setInvite(null); setShowInvite(false) }, invite.expires_in_sec * 1000)
    return () => window.clearTimeout(timer)
  }, [invite])
  useEffect(() => {
    if (binding.bound) { setInvite(null); setShowInvite(false) }
  }, [binding.bound])

  async function act(action: Action, operation: (signal: AbortSignal) => Promise<string>) {
    const controller = lifecycle.current
    if (!controller || busyGate.current) return
    busyGate.current = true
    setBusy(action)
    setFeedback(null)
    try {
      const message = await operation(controller.signal)
      if (!controller.signal.aborted) {
        setFeedback({ message })
        onRefresh()
      }
    } catch (error) {
      if (!controller.signal.aborted) setFeedback({ message: apiErrorMessage(error), failed: true })
    } finally {
      busyGate.current = false
      if (!controller.signal.aborted) setBusy(null)
    }
  }

  function requestInvite() {
    setInvite(null)
    setShowInvite(false)
    void act('invite', async signal => {
      const issued = await api.post<Invite>('/v1/agent/invite', undefined, signal)
      if (!OPERATOR_TOKEN_PATTERN.test(issued.invite_token)
          || !Number.isFinite(issued.expires_in_sec) || issued.expires_in_sec <= 0 || issued.expires_in_sec > 300) {
        throw new Error('invalid_invite')
      }
      if (!signal.aborted) setInvite(issued)
      return '一次性邀请码已生成。只交给允许绑定的本地代理。'
    })
  }

  function removeBinding() {
    setConfirmUnbind(false)
    void act('unbind', async signal => {
      const result = await api.delete<{ unbound: boolean }>('/v1/agent/binding', signal)
      setInvite(null)
      setShowInvite(false)
      return result.unbound ? '已解除代理绑定，旧会话不能再调用工具。' : '当前没有可解除的绑定。'
    })
  }

  function sendDirective(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = directive.trim()
    if (!text || !binding.joined) return
    void act('steer', async signal => {
      try {
        await api.post<{ accepted: boolean }>('/v1/agent/steer', { text }, signal)
      } catch (error) {
        if (error instanceof ApiError && error.code === 'sensitive_steer_text') setDirective('')
        throw error
      }
      setDirective('')
      return '导演指令已加入本地代理队列。'
    })
  }

  function togglePause() {
    const next = safety.paused ? 'resume' : 'pause'
    void act('pause', async signal => {
      await api.post(`/v1/safety/${next}`, undefined, signal)
      return next === 'pause' ? '已暂停建议处理，房间观察与租约仍继续。' : '已恢复建议处理，仍然不实发。'
    })
  }

  function copyInvite() {
    if (!invite || !showInvite) return
    void copyText(invite.invite_token, inviteInput.current).then(copied => {
      setFeedback({ message: copied ? '邀请码已复制，只发给本地代理。' : '未能自动复制，请选中邀请码手动复制。' })
    })
  }

  return (
    <div className="dashboard">
      <section className="dash-hero">
        <div className="hero-content">
          <p className="eyebrow">01 / 房间概览</p>
          <h1>直播间概览</h1>
          <p>查看模拟房间动态，调度本地代理。建议会记入审计，不会发送到直播间。</p>
          <div className="hero-tags">
            <span><i /> 模拟房间</span><span>仅建议 · 不实发</span>
          </div>
        </div>
        <div className="hero-scope" aria-hidden="true"><i /><i /><i /><b /><small>LOCAL<br />SIGNAL</small></div>
      </section>

      {feedback && <p className={`notice ${feedback.failed ? 'error' : ''}`}
        role={feedback.failed ? 'alert' : 'status'}>{feedback.message}</p>}

      <section className="stat-grid" aria-label="当前状态">
        <div className="card stat"><span className="eyebrow">房间 ID</span><strong>{status.room_id}</strong>
          <small>{room.is_live === null ? '暂无直播状态' : room.is_live ? '模拟直播中' : '模拟直播已结束'}</small></div>
        <div className="card stat"><span className="eyebrow">代理绑定</span><strong>{bindingLabel}</strong>
          <small>{binding.bound ? (binding.joined ? `会话剩余约 ${Math.ceil(binding.lease_remaining_sec)} 秒` : '代理未订阅房间') : pendingInvite ? '可随时撤销未使用的邀请' : '等待一次性邀请'}</small></div>
        <div className="card stat"><span className="eyebrow">安全状态</span><strong>{safety.paused ? '已暂停' : '可处理'}</strong>
          <small>{safety.execution_mode === 'dry_run' ? '本地演练，不实发' : '仅记录建议，不实发'}</small></div>
      </section>

      <div className="dash-grid">
        <section className="card dashboard-section">
          <div className="section-header"><div><p className="eyebrow">ROOM FEED</p><h2>近期事件</h2></div>
            <button type="button" className="button secondary compact" onClick={onRefresh}>刷新</button></div>
          <p className="muted">只显示房间内最近的模拟事件，内容经过脱敏。</p>
          {room.recent.length === 0 ? <div className="empty-state"><span aria-hidden="true">◎</span>
            <strong>还没有房间事件</strong><span>收到本地模拟事件后会显示在这里。</span></div>
            : <ol className="event-list">{room.recent.slice().reverse().map((entry, index) =>
              <li key={`${entry.ts}-${entry.kind}-${index}`}>
                <time>{readableTime(entry.ts)}</time>
                <div><span className="event-kind">{eventLabels[entry.kind] ?? '模拟事件'}</span><p>{eventText(entry)}</p></div>
              </li>)}</ol>}
        </section>

        <div className="dashboard-tools">
          <section className="card dashboard-section">
            <div className="section-header"><div><p className="eyebrow">AGENT LINK</p><h2>代理绑定</h2></div>
              <span className={`tag ${binding.bound ? 'positive' : ''}`}>{bindingLabel}</span></div>
            <p className="muted">{status.agent_rpc_enabled === false
              ? '尚未启用代理接入。请配置独立代理令牌并重启本地服务。'
              : '邀请只使用一次，不提供操作员权限。'}</p>
            <div className="actions">
              <button type="button" className="button" onClick={requestInvite} disabled={busy !== null || binding.bound || status.agent_rpc_enabled === false}>
                生成一次性邀请
              </button>
              <button type="button" className="button secondary" onClick={() => setConfirmUnbind(true)}
                disabled={busy !== null}>解除绑定</button>
            </div>
            {pendingInvite && !invite && <p className="muted invite-pending">已有未用邀请；安全起见不会重新显示原值，可以先撤销再生成。</p>}
            {confirmUnbind && <div className="notice" role="group" aria-label="确认解除绑定">
              <p>旧邀请码和代理会话将失效。解除后需重新邀请。</p>
              <div className="actions"><button type="button" className="button danger" onClick={removeBinding}>确认解除</button>
                <button type="button" className="button secondary" onClick={() => setConfirmUnbind(false)}>取消</button></div>
            </div>}
            {invite && <div className="invite-card field">
              <label htmlFor="invite-value">一次性邀请码</label>
              <input id="invite-value" ref={inviteInput} type={showInvite ? 'text' : 'password'}
                value={showInvite ? invite.invite_token : 'xxxxxxxxxxxxxxxx'} readOnly autoComplete="off" spellCheck={false} />
              <div className="actions">
                <button type="button" className="button secondary compact" onClick={() => setShowInvite(value => !value)}>
                  {showInvite ? '隐藏邀请码' : '显示邀请码'}
                </button>
                <button type="button" className="button secondary compact" disabled={!showInvite} onClick={copyInvite}>复制邀请码</button>
              </div>
              <small className="muted">约 {Math.ceil(invite.expires_in_sec)} 秒后失效。邀请码不是接入配置中的代理令牌。</small>
            </div>}
          </section>

          <section className="card dashboard-section">
            <div className="section-header"><div><p className="eyebrow">OPERATOR DESK</p><h2>导演控制</h2></div></div>
            <form onSubmit={sendDirective} className="field">
              <label htmlFor="director-text">导演指令</label>
              <textarea id="director-text" rows={3} value={directive} maxLength={512}
                onChange={event => setDirective(event.target.value)} placeholder="例如：这一段先保持安静" aria-describedby="director-hint" />
              <small id="director-hint" className="muted">指令会交给已绑定的代理。不要粘贴令牌、密码或其他隐私信息。</small>
              <div className="actions">
                <button className="button" type="submit"
                  disabled={busy !== null || !binding.joined || !directive.trim()}>递交指令</button>
                <button type="button" className={safety.paused ? 'button secondary' : 'button danger'}
                  onClick={togglePause} disabled={busy !== null}>{safety.paused ? '恢复处理' : '暂停处理'}</button>
              </div>
              <small className="muted">暂停只影响建议处理，不停止房间观察或代理租约。</small>
              {!binding.joined && <small className="muted">代理订阅房间后才能递交指令。</small>}
            </form>
          </section>
        </div>
      </div>
    </div>
  )
}
