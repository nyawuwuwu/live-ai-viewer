import DeliveryControls, {type Outputs} from './DeliveryControls'
import AgentButtons, { type SessionFlags } from './AgentButtons'
import OwnerMessageBox, {type OwnerMessageReceipt} from './OwnerMessageBox'
import type { MediaSettingsPublic } from './WatchMediaSettings'
import { useEffect, useId, useRef, useState } from 'react'
import { ApiError, type OperatorApi } from './api'
import { captureTab } from './share'
import { watchTask } from './watchShared'
import { beginQuickWatch, companionModes, quickStages, watchRoomNumber, QuickStartError,
  type CompanionMode, type QuickStage } from './watchQuickStart'
import { currentInteractionDraft, toggleInteractionDraft, type DraftContext,
  type InteractionChannel, type InteractionDraft } from './interactionDraft'
import './watch.css'

type Source = 'page' | 'share'
type Reply = { delivery: 'local'|'limited'|'blocked'|'unknown'|'pending'|'submitted', text: string, time: string, version: number }
interface SpeechRow { text: string, time: string }
interface State {
  outputs: Outputs, exact_room: boolean, logged_in?: boolean, chat_max_length?: number
  ready: boolean, can_write: boolean, external: boolean
  runner: {kind:string, phase:string, detail:string, resumed?:boolean}
  sessions?: SessionFlags
  media?: MediaSettingsPublic
  id: string, status: string, source: Source | 'login' | '', allowed: boolean, room: string
  capture_epoch?: string
  delivery_room_epoch?: number
  owner_message?: OwnerMessageReceipt
  lines: string[], speech?: SpeechRow[], jpeg: string, audio: boolean
  audio_mode?: 'off' | 'api' | 'local', audio_api_status?: string, audio_dropped_ms?: number, audio_rms?: number, last_diff?: number | null
  replies: Reply[], version: number
  age: number | null, agent_age: number | null
}
interface Preflight {
  node: boolean
  playwright: boolean
  edge: boolean
  codex: boolean
  agy: boolean
  audio_mode: string
  audio_ready: boolean
  llm_api_ready?: boolean
  llm_api_model?: string
}
const inputs: [Source, string][] = [['page', '后台看直播'], ['share', '共享标签页']]
const ROOM_UNVERIFIED = '未确认网页与目标房间一致。已暂停采集画面、弹幕和语音。'
const messages: Record<string, string> = {
  idle: '尚未观看', opening: '正在启动，等待读取直播内容…', login: '请停止观看，再点「登录 B 站」完成验证。', verify: '网页要求验证，请先登录 B 站或改用共享标签页。',
  chat_only: '暂时只有弹幕。可以先让她读文字，等视频恢复后再开启互动。',
  waiting: '等待网页播放器，若一直没有画面，可改用共享标签页',
  room_unverified: ROOM_UNVERIFIED,
  playing: '正在观看', offline: '当前未开播', stalled: '画面暂时中断，正在等待播放器恢复',
  error: '读取失败，请检查网络、Edge 和本机依赖，或改用共享标签页',
  closed: '窗口已关闭，登录结果以 B 站页面为准', stopping: '正在停止…',
  cleanup_unknown: '未确认连接已关闭，请检查后台服务',
}
const audioApiStatusLabels: Record<string, string> = {
  idle: '听声 API 待命',
  silent: '听声 API · 静音跳过',
  listening: '正在听声转写…',
  ok: '听声 API 就绪',
  empty: '听声 API 就绪（暂无语音）',
  config_incomplete: '听声 API 缺少配置',
  auth_error: '听声 API 鉴权失败',
  http_error: '听声 API 请求失败',
  timeout: '听声 API 超时',
  local_unavailable: '本地听声未加载权重',
}

type Capture = Awaited<ReturnType<typeof captureTab>>

export default function WatchDesk({api, paused, visible, budgetOnly, onWatch, onSettings, onRefresh, onIntegrations}: {
  visible: boolean
  onIntegrations: () => void
  api: OperatorApi, paused: boolean, budgetOnly: boolean, onWatch: () => void, onSettings?: () => void, onRefresh: () => void
}) {
  const [info, setInfo] = useState<State>()
  const [source, choose] = useState<Source>('page')
  const [room, setRoom] = useState(() => { try { return localStorage.getItem('watch-room') || '' } catch { return '' } })
  const [shareRoom, setShareRoom] = useState('')
  const [audio, setAudio] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState('')
  const [unavailable, setUnavailable] = useState(false)
  const [preflight, setPreflight] = useState<Preflight | null>(null)
  const [engine, setEngine] = useState<CompanionMode>(() => {
    try {
      const saved = localStorage.getItem('watch-launch-kind')
      if (saved === 'codex' || saved === 'agy' || saved === 'api') return saved
    } catch { /* optional */ }
    return 'codex'
  })
  const [quickStage, setQuickStage] = useState<QuickStage | null>(null)
  const [interactionDraft, setInteractionDraft] = useState<InteractionDraft | null>(null)
  const [startedId, setStartedId] = useState('')
  const quick = useRef<ReturnType<typeof beginQuickWatch> | null>(null)
  const capture = useRef<{id: string, tab: Capture} | null>(null)
  const manualBusy = useRef(false)
  const sourceForm = useId()
  const form = useRef<HTMLFormElement>(null)
  const serial = useRef(0)
  const alive = useRef(true)
  const active = Boolean(info?.id)
  const login = info?.source === 'login'
  const effective = info?.source || source
  const granted = Boolean(info?.allowed)
  const finished = ['closed', 'error', 'denied', 'cleanup_unknown'].includes(info?.status || '')
  const showRoomInput = effective !== 'page' || Boolean(info?.exact_room)
  const fresh = showRoomInput && info?.agent_age != null && info.agent_age < 90
  const running = ['starting','waiting','running','stopping'].includes(info?.runner?.phase ?? '')
  const controlsBusy = busy || quickStage !== null
  const ready = Boolean(info?.ready && showRoomInput && !paused && !unavailable)
  const draftContext: DraftContext = {
    room: effective === 'page' ? (active ? info?.room || '' : watchRoomNumber(room)) : '',
    watch: info, startedId, starting: controlsBusy, blocked: paused || unavailable || finished || login,
  }
  const visibleDraft = currentInteractionDraft(interactionDraft, draftContext, Date.now())
  const confirmedSelection = !unavailable && (effective === 'page' ? Boolean(info?.exact_room) : ready)
  const selectionStatus = !active || login || finished ? '未选择直播'
    : confirmedSelection ? '已选择' : '已选择 · 等待确认'

  useEffect(() => {
    if (visibleDraft !== interactionDraft) setInteractionDraft(current => current === interactionDraft ? visibleDraft : current)
  }, [interactionDraft, visibleDraft])
  useEffect(() => {
    if (!interactionDraft) return
    const timer = window.setTimeout(() => setInteractionDraft(current => current === interactionDraft ? null : current),
      Math.max(0, interactionDraft.expiresAt - Date.now()))
    return () => window.clearTimeout(timer)
  }, [interactionDraft])
  useEffect(() => { setInteractionDraft(null); setStartedId('') }, [api]);

  function clearInteraction() { setInteractionDraft(null) }
  function abandonWatchIntent() { clearInteraction(); setStartedId('') }
  function prepareInteraction(channel: InteractionChannel) {
    setInteractionDraft(old => toggleInteractionDraft(old, draftContext, channel, Date.now()))
  }
  const reason = unavailable ? '工作台连接中断，正在重连。'
    : paused ? '工作台已暂停，请先恢复。'
    : !info ? '正在连接工作台…'
    : !active ? (source === 'page' ? '输入直播间号后，可以一键启动观众，也可以先仅预览。'
      : '先选择标签页，等预览就绪即可启动本地回复。')
    : login ? (finished ? '登录窗口已关闭，请返回并开始观看。' : '登录页不会共享。完成登录后请关闭窗口，再开始观看。')
    : info.status === 'room_unverified' ? ROOM_UNVERIFIED
    : ready ? '' : ['playing','chat_only'].includes(info.status) ? '未读到近期画面或弹幕，请等直播更新或切换观看方式。'
    : messages[info.status] || '请检查直播预览。'
  const launchReason = info?.external ? '其他 Agent 已连接。切换客户端请先撤销陪看。' : reason
  const interactionReason = effective === 'share' && !login
      ? '共享标签页无法确认画面和弹幕来自同一房间，只在本地显示 AI 回复，不发弹幕或送礼。需要真实互动时，请用「后台看直播」。'
      : reason || (info?.status !== 'playing' ? '等后台视频播放后才能实发。'
        : !info.exact_room ? '网页跳转到了其他房间号，请用跳转后的完整房间号重新观看。'
        : info.logged_in === false ? '后台独立浏览器当前为游客状态，请先停止观看并点「登录 B 站」完成登录后再开启互动。'
        : !granted ? '先点上方任一「允许并启动」按钮，或单独允许 Agent 陪看。'
        : !info.can_write ? '直播更新中断，恢复后才能开启互动。' : '')

  async function refresh() {
    const order = ++serial.current
    try {
      const data = await api.get<State>('/v1/watch/state')
      if (order !== serial.current || !alive.current) return
      const shared = capture.current
      if (shared) {
        if (shared.id !== data.id || data.source !== 'share') disposeCapture(shared.id)
        else shared.tab.setEpoch(data.capture_epoch ?? '')
      }
      setInfo(data)
      setUnavailable(false)
    } catch {
      if (order === serial.current) setUnavailable(true)
    }
  }
  useEffect(() => {
    alive.current = true
    void api.get<Preflight>('/v1/watch/preflight').then(data => {
      if (alive.current) setPreflight(data)
    }).catch(() => {})
    const leaving = () => {
      quick.current?.cancel()
      if (capture.current) void stop(capture.current.id).catch(() => {})
    }
    window.addEventListener('pagehide', leaving)
    return () => {
      alive.current = false
      window.removeEventListener('pagehide', leaving)
      quick.current?.cancel()
      if (capture.current) disposeCapture(capture.current.id)
    }
  }, [api])

  useEffect(() => { if (paused) quick.current?.cancel() }, [paused])

  useEffect(() => {
    let timer = 0
    let disposed = false
    const poll = async () => {
      // Keep monitoring a shared tab for revocation even when its preview is hidden.
      if (capture.current || (visible && !document.hidden)) await refresh()
      if (!disposed) timer = window.setTimeout(poll, 1600)
    }
    const onVisible = () => {
      if (visible && !document.hidden) void refresh()
    }
    document.addEventListener('visibilitychange', onVisible)
    void poll()
    return () => {
      disposed = true
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [api, visible])

  async function run(action: () => Promise<void>) {
    if (manualBusy.current) return
    manualBusy.current = true
    setBusy(true)
    setError('')
    try { await action() } catch (e) {
      setError(e instanceof ApiError
        ? (e.status === 400 ? '请检查 B 站房间号格式。' : '操作未完成，请检查连接、暂停状态和当前观看会话。')
        : '共享未开始。请使用 Edge 或 Chrome，选择一个浏览器标签页。')
    } finally { await refresh(); manualBusy.current = false; setBusy(false) }
  }
  function disposeCapture(id: string) {
    const owned = capture.current
    if (owned?.id !== id) return
    capture.current = null
    owned.tab.stop()
  }
  async function stop(id: string) {
    if (!id) return
    disposeCapture(id)
    await api.post('/v1/watch/stop', {id})
  }
  function launch(kind: 'codex'|'agy'|'api'|'stop') {
    if (kind === 'stop') clearInteraction()
    void run(async () => {
      await api.post('/v1/watch/client', {id:info?.id, kind})
    })
  }
  function resetSession() {
    void run(async () => {
      await api.post('/v1/watch/session/reset', {id:info?.id, kind:'all'})
    })
  }
  function goToSource() {
    if (budgetOnly) onWatch()
    window.requestAnimationFrame(() => {
      const target = document.querySelector<HTMLElement>('.watch-form input, .watch-form .button, .watch-launch .button:enabled')
        ?? document.querySelector<HTMLElement>('.watch-source')
      target?.scrollIntoView({block:'center'})
      target?.focus({preventScroll:true})
    })
  }
  async function start(mode: Source | 'login') {
    if (mode !== 'page') abandonWatchIntent()
    let tab: Capture | undefined
    let id = ''
    let ended = false
    if (mode === 'share') {
      tab = await captureTab(audio, () => {
        ended = true
        const owned = capture.current
        if (!id || owned?.id !== id || owned.tab !== tab) return
        setError('共享已结束。需要继续时请重新选择标签页。')
        void stop(id).catch(issue => {
          if (!(issue instanceof ApiError && issue.status === 409 && issue.code === 'stale')) {
            setError('共享已结束，但未能确认后台会话是否已关闭。')
          }
        }).finally(refresh)
      })
    }
    try {
      if (!alive.current || ended) return
      const result = await api.post<{id: string; capture_epoch?: string}>('/v1/watch/start', {source:mode, room:(mode === 'share' ? shareRoom : room).trim()})
      id = result.id
      if (!alive.current || ended) { await stop(id); return }
      // A GET that began before this POST must not tear down the new capture.
      ++serial.current
      if (mode === 'page') {
        setStartedId(id)
        rememberRoom(watchRoomNumber(room))
      }
      if (tab) {
        capture.current = {id, tab}
        tab.setEpoch(result.capture_epoch ?? '')
        tab.start(async (capture_epoch, jpeg, wav, thumb) => {
          try {
            await api.post('/v1/watch/frame', {id, capture_epoch, jpeg, wav, thumb})
          } catch (error) {
            if (!(error instanceof ApiError && error.status === 409 && error.code === 'stale_capture')) throw error
            // Do not retry the old media, and do not close the selected tab.
            // A fresh owner state updates its epoch before the next sample.
            await refresh()
          }
        })
      }
    } finally { if (tab && capture.current?.tab !== tab) tab.stop() }
  }
  async function copy(text: string) {
    try { await navigator.clipboard.writeText(text); setCopied(text) }
    catch { setError('无法自动复制，请直接选中文字复制。') }
  }

  const audioSummary = info?.audio_mode === 'off' || !info?.audio_mode
    ? '已关音频'
    : (audioApiStatusLabels[info.audio_api_status || 'idle'] || '听声转写')
  const audioMode = info?.media?.audio_mode ?? info?.audio_mode ?? preflight?.audio_mode ?? 'off'
  const audioReady = (audioMode === 'api' || audioMode === 'local') && Boolean(info?.media?.audio_ready ?? preflight?.audio_ready)
  const apiReady = info?.media
    ? Boolean(
        info.media.llm_api_model
        && (info.media.llm_api_has_key || /^https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:\/|$)/i.test(info.media.llm_api_base_url))
      )
    : Boolean(preflight?.llm_api_ready)
  const engineLabel = companionModes.find(([kind]) => kind === engine)?.[1] ?? engine
  const engineAvailable = engine === 'api' ? apiReady : Boolean(preflight?.[engine])

  function rememberRoom(number: string) {
    if (!number) return
    setRoom(number)
    try { localStorage.setItem('watch-room', number) } catch { /* optional */ }
  }
  function chooseEngine(kind: CompanionMode) {
    if (engine !== kind) clearInteraction()
    setEngine(kind)
    try { localStorage.setItem('watch-launch-kind', kind) } catch { /* optional */ }
  }
  function startTogether() {
    if (quick.current || manualBusy.current || active || !info || paused || unavailable || !engineAvailable) return
    const number = watchRoomNumber(room)
    if (!number) { setError('请检查 B 站房间号或直播间链接。'); return }
    rememberRoom(number)
    setError('')
    setQuickStage('opening')
    const job = beginQuickWatch(api, {room: number, kind: engine}, stage => {
      if (alive.current) setQuickStage(stage)
    }, {onWatchStarted: id => { if (alive.current) setStartedId(id) }})
    quick.current = job
    void job.done.catch(error => {
      if (alive.current && quick.current === job) setError(error instanceof QuickStartError
        ? error.message : '未能启动观众，请检查直播状态、所选模型与本机服务连接。')
    }).finally(async () => {
      if (alive.current && quick.current === job) await refresh()
      if (quick.current === job) {
        quick.current = null
        if (alive.current) setQuickStage(null)
      }
    })
  }

  const cadenceSummary = info?.media
    ? `画面 ${info.media.image_fast_sec}/${info.media.image_slow_sec}s · 语音 ${info.media.audio_interval_sec}s · 发言 ${info.media.reply_cooldown_sec}s${info.media.hide_cli ? '' : ' · 显示CLI'}`
    : ''

  return <section className={budgetOnly ? 'watch watch-budget' : 'watch'}>
    <div className="watch-title"><div>
      <p className="eyebrow">LIVE COMPANION</p>
      <h1>{budgetOnly ? '安全与预算' : '直播陪看'}</h1>
    </div><span className={'tag ' + (granted ? 'positive' : '')}>
      {unavailable ? '工作台断开' : granted ? (fresh ? 'Agent 最近查询过' : '已允许 · 等待 Agent') : '仅本机预览'}
    </span></div>
    {(error || unavailable || paused) && <p role="alert" className="notice error">
      {paused ? '工作台已暂停。恢复后请重新开始观看。' : unavailable ? '暂时无法获取状态，下方为上次预览。' : error}
    </p>}
    {!budgetOnly && preflight && <div className="actions" aria-label="本机运行体检">
      <span className={'tag ' + (preflight.edge && preflight.node && preflight.playwright ? 'positive' : '')}>
        网页采集：{preflight.edge && preflight.node && preflight.playwright ? '就绪' : '缺少依赖'}
      </span>
      <span className={'tag ' + (preflight.codex ? 'positive' : '')}>
        Codex：{preflight.codex ? '已检测到' : '未检测到'}
      </span>
      <span className={'tag ' + (preflight.agy ? 'positive' : '')}>
        反重力：{preflight.agy ? '已检测到' : '未检测到'}
      </span>
      <span className={'tag ' + (apiReady ? 'positive' : '')}>
        对话 API：{apiReady ? (info?.media?.llm_api_model || preflight.llm_api_model || '已配置') : '未配置'}
      </span>
      <span className={'tag ' + (audioReady ? 'positive' : '')}>
        听声：{audioReady ? (audioMode === 'local' ? '本地就绪' : '已配置') : audioMode === 'off' ? '已关闭' : audioMode === 'local' ? '本地待配置' : '未配转写'}
      </span>
      {active && !login && effective === 'page' && (
        <span className={'tag ' + (info?.logged_in && info.exact_room && info.status === 'playing' ? 'positive' : '')}>
          B站账号：{info?.logged_in === false ? '未登录或仅看播' : info?.exact_room && info.status === 'playing' ? '已检测到登录' : '检查中'}
        </span>
      )}
    </div>}
    {(budgetOnly || paused) && <article className="card watch-safety">
      <div className="section-header">
        <h2>{paused ? '已暂停' : '工作台安全控制'}</h2>
        <button type="button" className={'button compact ' + (paused ? '' : 'danger')} disabled={busy || unavailable}
          onClick={() => void run(async () => {
            if (!paused) { abandonWatchIntent(); quick.current?.cancel() }
            await api.post(paused ? '/v1/safety/resume' : '/v1/safety/pause')
            onRefresh()
          })}>{paused ? '恢复工作台' : '暂停工作台'}</button>
      </div>
      <p>暂停会结束观看、停止后台 Agent 并关闭两项互动。这里和主页共用同一份送礼上限，保存后立即生效。</p>
    </article>}
    <div className="watch-columns">
      <div className="watch-stack watch-source" tabIndex={-1} hidden={budgetOnly}>
        {quickStage && <div className="card section-header">
          <p role="status">{quickStages[quickStage]}</p>
          <button type="button" className="button danger compact" disabled={quickStage === 'cancelling'}
            onClick={() => { abandonWatchIntent(); quick.current?.cancel() }}>停止启动并结束观看</button>
        </div>}
        <article className="card">
          {!active ? <form id={sourceForm} ref={form} className="watch-form" autoComplete="off"
            onSubmit={e => { e.preventDefault(); if (source === 'page') startTogether(); else void run(() => start(source)) }}>
            <div className="watch-switch">{inputs.map(([id, label]) =>
              <button type="button" key={id} aria-pressed={source === id} disabled={controlsBusy}
                onClick={() => { if (source !== id) abandonWatchIntent(); choose(id); setError('') }}>{label}</button>)}</div>
            <div className="field">
              <label htmlFor="watch-room">{source === 'share' ? '另读 B 站房间弹幕（可选：房间号或链接）' : 'B 站直播间号或链接'}</label>
              <input id="watch-room" value={source === 'share' ? shareRoom : room} onChange={e => {
                  const next = e.target.value
                  if (source === 'share') setShareRoom(next)
                  else { if (watchRoomNumber(next) !== watchRoomNumber(room)) abandonWatchIntent(); setRoom(next) }
                }}
                required={source !== 'share'} maxLength={2048} disabled={controlsBusy}
                placeholder={source === 'share' ? '可选：读取指定房间的弹幕，不会发送' : '房间号或 https://live.bilibili.com/…'} />
            </div>
            {source === 'page' && <>
              <p>已选 {engineLabel}。一键启动会先确认指定房间，再让模型开始陪看；不会开启发弹幕或送礼物。</p>
              {!engineAvailable && <p className="muted">请先配置所选模型或安装并登录对应 CLI，也可先仅预览。</p>}
            </>}
            {source === 'share' && <>
              <p>选中后会采集整个标签页，请先关闭私信等敏感内容。填写房号可另读该房间弹幕，但共享画面与房号无法核对，AI 只在本地回复，不会发弹幕或送礼。</p>
              <label><input type="checkbox" checked={audio} onChange={e => setAudio(e.target.checked)} /> 同时共享标签页声音</label>
            </>}
          </form> : <>
            <div className="section-header">
              <h2>{login ? '独立浏览器登录' : effective === 'share' ? (info?.room ? '标签页共享 · 另读弹幕 ' + info.room : '标签页共享') : '房间 ' + info?.room}</h2>
              {!quickStage && <button type="button" className="button danger compact" disabled={busy || !info?.id} onClick={() => { abandonWatchIntent(); void run(() => stop(info?.id ?? '')) }}>
                {finished ? '返回' : login ? '关闭登录窗口' : '停止观看'}</button>}
            </div>
            <p className={finished && info?.status !== 'closed' ? 'notice error' : 'muted'}>{login && !finished ? '请在登录窗口操作。' : messages[info?.status || '']}</p>
            {login ? <p className="notice">在 B 站官方页面扫码或验证，完成后关闭登录窗口，再返回输入房间号。登录状态由独立浏览器保存，Agent 不能查看登录页。</p>
              : <div className="watch-video">
                {showRoomInput && info?.jpeg ? <img src={'data:image/jpeg;base64,' + info.jpeg} alt="最近一帧直播画面" />
                  : <span>{info?.status === 'room_unverified' ? '等待确认房间' : effective === 'page' ? '等待网页画面 · 加载过久可使用标签页共享' : '等待共享画面'}</span>}
              </div>}
          </>}
          {!login && <OwnerMessageBox key={(info?.id ?? '') + ':' + (info?.owner_message?.run ?? '')}
            api={api} receipt={info?.owner_message} watchId={info?.id ?? ''} room={info?.room ?? ''}
            disabled={!active || paused || unavailable || finished} refresh={refresh} />}
          {!active ? <div className="actions">
              <button className="button" type="submit" form={sourceForm} disabled={controlsBusy || paused || !info || unavailable || (source === 'page' && !engineAvailable)}>
                {source === 'page' ? '一键启动观众' : '选择标签页'}
              </button>
              {source === 'page' && <button className="button secondary" type="button" disabled={controlsBusy || paused || !info || unavailable}
                onClick={() => { if (form.current?.reportValidity()) void run(() => start('page')) }}>仅预览</button>}
              <button className="button secondary" type="button" disabled={controlsBusy || paused || !info || unavailable}
                onClick={() => void run(() => start('login'))}>登录 B 站</button>
              {onSettings && <button className="button secondary" type="button" onClick={onSettings}>采样与听声设置</button>}
            </div> : !login && <>
            <p className="watch-meta">更新 {info?.version} 次　{info?.age != null && info.age + ' 秒前'}　{audioSummary}{cadenceSummary ? '　' + cadenceSummary : ''}</p>
            {onSettings && <div className="actions"><button type="button" className="button secondary compact" onClick={onSettings}>调整采样与听声设置</button></div>}
          </>}
        </article>
        {active && !login && showRoomInput && (info?.audio_mode === 'api' || info?.audio_mode === 'local' || (info?.speech?.length ?? 0) > 0) && <article className="card">
          <div className="section-header"><h2>主播语音转写</h2><span className="tag">{audioApiStatusLabels[info?.audio_api_status || 'idle'] || '听声 API'}</span></div>
          {(info?.audio_dropped_ms ?? 0) > 0 && <p className="notice">转写跟不上采集速度，已跳过约 {Math.ceil((info?.audio_dropped_ms ?? 0) / 1000)} 秒较早音频。</p>}
          {!info?.speech?.length && <p className="muted">暂未转写出主播语音。</p>}
          <div className="watch-chat">{info?.speech?.slice().reverse().map((row,i) => <div key={i}><small>{row.time}</small> {row.text}</div>)}</div>
        </article>}
        {active && !login && showRoomInput && (effective !== 'share' || Boolean(info?.room)) && <article className="card">
          <div className="section-header"><h2>最近弹幕</h2><span className="tag">网页文字</span></div>
          {!info?.lines.length && <p className="muted">暂未读到弹幕。</p>}
          <div className="watch-chat">{info?.lines.slice().reverse().map((line,i) => <div key={i}>{line}</div>)}</div>
        </article>}
      </div>
      <div className="watch-stack">
        <article className="card watch-agent" hidden={budgetOnly}>
          <div className="section-header"><h2>让她一起看</h2>{fresh && <small>{info?.agent_age} 秒前查询</small>}</div>
          <p>先选客户端，可一键启动或在预览后启动。允许后，她可读取当前图文、已选声音、语音转写、人设和留言。内容可能会发给云端模型。</p>
          <AgentButtons ready={ready && !info?.external} busy={controlsBusy} allowed={granted} launch={launch}
            selectedKind={engine} chooseKind={chooseEngine} selectionOnly={!active || quickStage !== null}
            runner={info?.runner ?? {kind:'',phase:'idle',detail:''}} sessions={info?.sessions}
            apiReady={apiReady} onSettings={onSettings}
            onResetSession={resetSession} reason={launchReason} />
          {!running && !quickStage && (ready || granted) && <div className="actions"><button type="button" className={'button compact ' + (granted ? 'danger' : 'secondary')}
            disabled={busy}
            onClick={() => void run(async () => {
              if (granted) clearInteraction()
              await api.post('/v1/watch/access', {id:info?.id, allow:!granted})
            })}>
            {granted ? '撤销陪看' : '允许 Agent 陪看'}</button>
            <small>{granted ? '撤销会关闭互动' : '只授权，稍后再启动'}</small></div>}
          <p className="muted" role="status">{selectionStatus}</p>
          <div className="actions"><small>想用自己的 MCP 客户端？</small>
            <button type="button" className="button secondary compact" onClick={onIntegrations}>前往外部接入</button>
            {info?.external && <button type="button" className="button secondary compact" onClick={()=>void copy(watchTask)}>
              {copied === watchTask ? '已复制' : '复制陪看指令'}</button>}
          </div>
        </article>
        <DeliveryControls api={api} info={info} refresh={refresh} reason={interactionReason} budgetOnly={budgetOnly}
          goToSource={goToSource} draft={visibleDraft} draftContext={draftContext}
          onPrepare={prepareInteraction} onClearDraft={clearInteraction} />
        <article className="card" hidden={budgetOnly}>
          <div className="section-header"><h2>她的回复</h2><span className="tag">{info?.outputs.chat ? '自动弹幕已开' : '仅本地'}</span></div>
          {!info?.replies.length && <p className="muted">她决定接话时，弹幕和提交状态会出现在这里。</p>}
          {info?.replies.slice().reverse().map(r => <Suggestion key={info.id + r.version} reply={r} copy={copy} copied={copied} />)}
        </article>
      </div>
    </div>
  </section>
}

function Suggestion({reply, copy, copied}: {reply: Reply, copy:(value:string)=>Promise<void>, copied:string}) {
  const [text, setText] = useState(reply.text)
  return <div className="watch-reply field">
    <p className="muted">{{local:'只留在本地',submitted:'已点击发送，请以平台为准',unknown:'结果不明，请勿重复发送',limited:'已限频或内容不符合要求，仅本地',blocked:'网页未能提交，仅本地',pending:'正在提交'}[reply.delivery]}</p>
    <textarea readOnly={['submitted','unknown','pending'].includes(reply.delivery)} aria-label="编辑候选弹幕"  rows={2} maxLength={160} value={text} onChange={e => setText(e.target.value)} />
    <div className="section-header"><small>{reply.time} · 第 {reply.version} 次更新</small>
      <button className="button compact" type="button" disabled={!text.trim() || ["submitted","unknown","pending"].includes(reply.delivery)} onClick={() => void copy(text)}>{copied === text ? '已复制' : '复制弹幕'}</button>
    </div>
  </div>
}
