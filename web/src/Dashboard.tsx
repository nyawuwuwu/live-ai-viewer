import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ApiError, apiErrorMessage, OPERATOR_TOKEN_PATTERN } from './api'
import type { EventRow, OperatorApi, ViewerStatus } from './api'
import { copyText } from './clipboard'
import { hasLocalMockRoom, OFFICIAL_READ_ONLY_COMMAND } from './consoleRoomSource'
import { dashboardObservation } from './dashboardObservation'

type InvitePurpose = 'ordinary' | 'observe' | 'preview'
type InviteContext = { room: string; purpose: InvitePurpose | null }
type Feedback = { message: string; failed?: boolean; inviteContext?: InviteContext }
type Action = 'invite' | 'unbind' | 'steer' | 'pause'
interface Invite { invite_token: string; expires_in_sec: number }
type LocalInvite = Invite & { context: InviteContext }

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
  const [invite, setInvite] = useState<LocalInvite | null>(null)
  const [showInvite, setShowInvite] = useState(false)
  const [confirmUnbind, setConfirmUnbind] = useState(false)
  const [directive, setDirective] = useState('')
  const inviteInput = useRef<HTMLInputElement>(null)
  const lifecycle = useRef<AbortController | null>(null)
  const { binding, room, safety } = status
  const observation = dashboardObservation(status)
  const mockRoom = hasLocalMockRoom(status)
  const recent = mockRoom && Array.isArray(room.recent) ? room.recent : []
  const roomLive = !mockRoom || (observation && observation.state !== 'observing') || typeof room.is_live !== 'boolean'
    ? null : room.is_live
  const canInvite = observation?.canInvite ?? status.agent_rpc_enabled !== false
  const purpose: InvitePurpose | null = !canInvite || binding.bound ? null
    : observation?.mode === 'bridge' ? (observation.state === 'finished' ? 'preview' : 'observe')
      : 'ordinary'
  const inviteContext = useRef<InviteContext>({ room: status.room_id, purpose })
  const currentInvite = (context: InviteContext) => context === inviteContext.current
    && context.room === status.room_id && context.purpose === purpose && purpose !== null
  const visibleInvite = invite && currentInvite(invite.context) ? invite : null
  const visibleFeedback = feedback && (!feedback.inviteContext || currentInvite(feedback.inviteContext))
    ? feedback : null
  const pendingInvite = binding.invite_pending === true || visibleInvite !== null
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
  useLayoutEffect(() => {
    const previous = inviteContext.current
    if (previous.room !== status.room_id || previous.purpose !== purpose) {
      // Invalidate this issuance even if another accepted snapshot later
      // returns to the same eligible state.
      inviteContext.current = { room: status.room_id, purpose }
      setInvite(null)
      setShowInvite(false)
    }
  }, [status.room_id, purpose])

  async function act(
    action: Action, operation: (signal: AbortSignal) => Promise<string | null>, startedInvite?: InviteContext,
  ) {
    const controller = lifecycle.current
    if (!controller || busyGate.current) return
    busyGate.current = true
    setBusy(action)
    setFeedback(null)
    try {
      const message = await operation(controller.signal)
      if (!controller.signal.aborted && (!startedInvite || startedInvite === inviteContext.current)) {
        if (message !== null) setFeedback({ message, inviteContext: startedInvite })
        onRefresh()
      }
    } catch (error) {
      if (!controller.signal.aborted && (!startedInvite || startedInvite === inviteContext.current)) {
        setFeedback({ message: apiErrorMessage(error), failed: true })
      }
    } finally {
      busyGate.current = false
      if (!controller.signal.aborted) setBusy(null)
    }
  }

  function requestInvite() {
    const attempt = inviteContext.current
    if (!currentInvite(attempt)) return
    setInvite(null)
    setShowInvite(false)
    void act('invite', async signal => {
      const issuanceStarted = performance.now()
      const issued = await api.post<Invite>('/v1/agent/invite', undefined, signal)
      if (signal.aborted || attempt !== inviteContext.current) return null
      if (typeof issued?.invite_token !== 'string' || !OPERATOR_TOKEN_PATTERN.test(issued.invite_token)
          || !Number.isFinite(issued.expires_in_sec) || issued.expires_in_sec <= 0 || issued.expires_in_sec > 300) {
        throw new Error('invalid_invite')
      }
      if (attempt.purpose !== 'ordinary') {
        // Push only invalidates the status view; a pause, binding, or revoked
        // invite may reach the server before that status refresh arrives.
        const latest = await api.get<ViewerStatus>('/v1/status', signal)
        const bridge = dashboardObservation(latest)
        if (signal.aborted || attempt !== inviteContext.current || latest.room_id !== attempt.room
            || bridge?.mode !== 'bridge' || !bridge.canInvite || latest.binding.bound !== false
            || latest.binding.invite_pending !== true || (bridge.state === 'finished') !== (attempt.purpose === 'preview')) {
          return null
        }
      }
      const remaining = issued.expires_in_sec
        - (attempt.purpose === 'ordinary' ? 0 : (performance.now() - issuanceStarted) / 1000)
      if (remaining <= 0) return null
      setInvite({ invite_token: issued.invite_token, expires_in_sec: remaining, context: attempt })
      return attempt.purpose === 'preview'
        ? '一次性邀请码已生成。代理只能查看脱敏预览，不会收到新事件。'
        : '一次性邀请码已生成。只交给允许绑定的本地代理。'
    }, attempt)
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
    if (observation || !text || !binding.joined) return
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
    if (observation) return
    const next = safety.paused ? 'resume' : 'pause'
    void act('pause', async signal => {
      await api.post(`/v1/safety/${next}`, undefined, signal)
      return next === 'pause' ? '已暂停建议处理，房间观察与租约仍继续。' : '已恢复建议处理，仍然不实发。'
    })
  }

  function pauseObservation() {
    const action = observation?.pauseAction
    if (!action) return
    void act('pause', async signal => {
      await api.post('/v1/safety/pause', undefined, signal)
      return action === 'disable_preview'
        ? '已停用只读预览。本次模拟不会重新读取。'
        : '已暂停观察，不再接收本次事件，不能恢复或重播。'
    })
  }

  function copyInvite() {
    if (!visibleInvite || !showInvite) return
    const { context, invite_token } = visibleInvite
    void copyText(invite_token, inviteInput.current).then(copied => {
      if (context === inviteContext.current && lifecycle.current && !lifecycle.current.signal.aborted) {
        setFeedback({ message: copied ? '邀请码已复制，只发给本地代理。' : '未能自动复制，请选中邀请码手动复制。',
          inviteContext: context })
      }
    })
  }

  return (
    <div className="dashboard">
      <section className="dash-hero">
        <div className="hero-content">
          <p className="eyebrow">01 / 房间概览</p>
          <h1>直播间概览</h1>
          <p>{!mockRoom ? '当前房间来源未核验，不展示房间事件。' : observation?.mode === 'bridge'
            ? '只读取本地模拟事件，不生成或记录建议，不发弹幕、不送礼。'
            : observation?.mode === 'standalone'
              ? '独立观察本地模拟房间。生成的建议只记录在本地，不会发送。'
              : observation?.mode === 'unknown'
                ? '暂时无法确认观察模式。请刷新状态。'
                : '查看模拟房间动态，调度本地代理。建议会记入审计，不会发送到直播间。'}</p>
          <div className="hero-tags">
            <span><i /> {mockRoom ? '本机模拟数据' : '房间数据来源未核验'}</span>
            <span>B站真实直播未接入本工作台</span>
            <span>{observation?.mode === 'bridge' ? '只读观察 · 不记建议'
              : observation?.mode === 'unknown' ? '模式未确认 · 不实发' : '仅建议 · 不实发'}</span>
          </div>
        </div>
        <div className="hero-scope" aria-hidden="true"><i /><i /><i /><b /><small>LOCAL<br />SIGNAL</small></div>
      </section>

      <section className="card grid gap-2" aria-labelledby="official-live-status">
        <h2 id="official-live-status">B站真实直播接入</h2>
        <p>本工作台不核验 B站官方授权，也不接收真实直播事件。</p>
        <p className="muted">本机已连接、代理已绑定或下方出现模拟事件，都不代表已接入 B站。</p>
        <details>
          <summary>怎么单独核验 B站授权只读接收？</summary>
          <p className="muted">取得主播许可后，按项目说明 docs/bilibili-readonly.md 在本机配置官方凭据。开播时在终端运行以下命令，把 YOUR_AUTHORIZED_ROOM_ID 换成获准房间的数字房间号：</p>
          <code className="break-words">{OFFICIAL_READ_ONLY_COMMAND}</code>
          <p className="muted">命令只读，结果仅在终端查看，不会导入这个页面。授权会话建立不等于收到事件；没有事件不能算接收验证通过。不要在网页或聊天中粘贴凭据。</p>
        </details>
      </section>

      {visibleFeedback && <p className={`notice ${visibleFeedback.failed ? 'error' : ''}`}
        role={visibleFeedback.failed ? 'alert' : 'status'}>{visibleFeedback.message}</p>}

      <section className="stat-grid" aria-label="当前状态">
        <div className="card stat"><span className="eyebrow">房间来源</span>
          <strong>{mockRoom ? '本机模拟房间' : '来源未核验'}</strong>
          <small>{roomLive === null ? '暂无模拟房间状态' : roomLive ? '模拟直播中' : '模拟直播已结束'}</small></div>
        <div className="card stat"><span className="eyebrow">代理绑定</span><strong>{bindingLabel}</strong>
          <small>{binding.bound ? (binding.joined ? `本机代理会话剩余约 ${Math.ceil(binding.lease_remaining_sec)} 秒` : '代理未订阅模拟房间') : pendingInvite ? '可随时撤销未使用的邀请' : '等待一次性邀请'}</small></div>
        <div className="card stat"><span className="eyebrow">{observation ? '观察状态' : '安全状态'}</span>
          <strong>{observation?.label ?? (safety.paused ? '已暂停' : '可处理')}</strong>
          <small>{observation?.mode === 'bridge'
            ? (observation.state === 'finished' ? '只保留脱敏预览，不读取新事件'
              : observation.state === 'finishing' ? '已停止接收新事件，正在核验源已关闭' : '不生成建议，不实发')
            : observation?.mode === 'unknown' ? '请刷新后确认可用操作'
              : safety.execution_mode === 'dry_run' ? '本地演练，不实发' : '仅记录建议，不实发'}</small></div>
      </section>

      <div className="dash-grid">
        <section className="card dashboard-section">
          <div className="section-header"><div><p className="eyebrow">LOCAL SOURCE</p><h2>本机模拟历史</h2></div>
            <button type="button" className="button secondary compact" onClick={onRefresh}>刷新</button></div>
          <p className="muted">{!mockRoom ? '来源未核验，不展示这批事件。' : observation?.state === 'finished'
            ? '这里只保留已读取的本机模拟预览。刷新不会重播，也不会读取新事件。'
            : observation?.state === 'finishing'
              ? '当前只显示已读取的本机模拟预览，不再接收新事件。'
              : '只显示本机房间最近的模拟事件，内容经过脱敏。不是 B站直播历史。'}</p>
          {!mockRoom ? null : recent.length === 0 ? <div className="empty-state"><span aria-hidden="true">◎</span>
            <strong>还没有本机模拟事件</strong><span>{observation?.state === 'waiting_for_join'
              ? '代理绑定后还需加入本机模拟房间，才开始本次读取。'
              : observation && observation.pauseAction !== 'pause_observation'
                ? '当前没有可显示的预览。'
                : '收到本地模拟事件后会显示在这里。'}</span></div>
            : <ol className="event-list">{recent.slice().reverse().map((entry, index) =>
              <li key={`${entry.ts}-${entry.kind}-${index}`}>
                <time>{readableTime(entry.ts)}</time>
                <div><span className="event-kind">{eventLabels[entry.kind] ?? '模拟事件'}</span><p>{eventText(entry)}</p></div>
              </li>)}</ol>}
        </section>

        <div className="dashboard-tools">
          <section className="card dashboard-section">
            <div className="section-header"><div><p className="eyebrow">AGENT LINK</p><h2>本机代理绑定</h2></div>
              <span className={`tag ${binding.bound ? 'positive' : ''}`}>{bindingLabel}</span></div>
            <p className="muted">{observation?.mode === 'standalone'
              ? '独立观察不接受代理绑定。'
              : observation?.mode === 'unknown' ? '请刷新观察状态后再生成邀请。'
                : observation?.state === 'finishing' ? '正在确认源已关闭，暂不接受新邀请，仍可解除已有绑定。'
                  : observation?.mode === 'bridge' && (safety.paused || ['paused', 'stopped', 'unavailable'].includes(observation.state ?? ''))
                    ? '当前不接受新邀请；仍可解除已有绑定。'
                    : status.agent_rpc_enabled === false || (observation?.mode === 'bridge' && status.agent_rpc_enabled !== true)
                      ? '尚未启用代理接入。请配置独立代理令牌并重启本地服务。'
                      : observation?.state === 'finished'
                        ? '可邀请代理查看脱敏预览，不会读取新事件。'
                        : '邀请只使用一次，不提供操作员权限。'}</p>
            <p className="muted">只管理本机 Agent 会话，不提供 B站账号或官方授权。</p>
            <div className="actions">
              <button type="button" className="button" onClick={requestInvite} disabled={busy !== null || binding.bound || !canInvite}>
                生成一次性邀请
              </button>
              <button type="button" className="button secondary" onClick={() => setConfirmUnbind(true)}
                disabled={busy !== null}>解除绑定</button>
            </div>
            {pendingInvite && !visibleInvite && <p className="muted invite-pending">{observation && !canInvite
              ? '已有未用邀请，可通过解除绑定撤销。'
              : '已有未用邀请；安全起见不会重新显示原值，可以先撤销再生成。'}</p>}
            {confirmUnbind && <div className="notice" role="group" aria-label="确认解除绑定">
              <p>{observation?.mode === 'bridge' && observation.state === 'observing'
                ? '旧邀请码和代理会话将失效，并停止本次读取，不能重播。'
                : observation?.state === 'finishing'
                  ? '旧邀请码和代理会话将失效。当前将继续核验源是否已关闭。'
                  : observation && !canInvite
                    ? '旧邀请码和代理会话将失效，当前不接受新邀请。'
                    : '旧邀请码和代理会话将失效。解除后需重新邀请。'}</p>
              <div className="actions"><button type="button" className="button danger" onClick={removeBinding}>确认解除</button>
                <button type="button" className="button secondary" onClick={() => setConfirmUnbind(false)}>取消</button></div>
            </div>}
            {visibleInvite && <div className="invite-card field">
              <label htmlFor="invite-value">一次性邀请码</label>
              <input id="invite-value" ref={inviteInput} type={showInvite ? 'text' : 'password'}
                value={showInvite ? visibleInvite.invite_token : 'xxxxxxxxxxxxxxxx'} readOnly autoComplete="off" spellCheck={false} />
              <div className="actions">
                <button type="button" className="button secondary compact" onClick={() => setShowInvite(value => !value)}>
                  {showInvite ? '隐藏邀请码' : '显示邀请码'}
                </button>
                <button type="button" className="button secondary compact" disabled={!showInvite} onClick={copyInvite}>复制邀请码</button>
              </div>
              <small className="muted">约 {Math.ceil(visibleInvite.expires_in_sec)} 秒后失效。邀请码不是接入配置中的代理令牌。</small>
            </div>}
          </section>

          <section className="card dashboard-section">
            <div className="section-header"><div><p className="eyebrow">OPERATOR DESK</p>
              <h2>{observation ? '观察控制' : '导演控制'}</h2></div></div>
            {observation ? <>
              <p className="muted">{observation.mode === 'unknown'
                ? '状态未确认，不能发送指令、暂停或恢复。'
                : observation.mode === 'bridge'
                  ? (observation.state === 'finished'
                    ? '只可查阅已读取的脱敏预览。停用后不能继续邀请或重播。'
                    : observation.state === 'finishing'
                      ? '正在核验源是否已关闭。可以暂停本次观察，但不能恢复或重播。'
                      : '只读观察不支持导演指令。暂停会停止本次读取，不能恢复或重播。')
                  : '独立观察不接受导演指令。暂停会停止本次读取，不能恢复或重播。'}</p>
              {observation.pauseAction && <div className="actions">
                <button type="button" className="button danger" onClick={pauseObservation} disabled={busy !== null}>
                  {observation.pauseAction === 'disable_preview' ? '停用只读预览' : '暂停观察'}
                </button>
              </div>}
            </> : <form onSubmit={sendDirective} className="field">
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
            </form>}
          </section>
        </div>
      </div>
    </div>
  )
}
