import DeliveryControls, {type Outputs} from './DeliveryControls'
import AgentButtons, { type SessionFlags } from './AgentButtons'
import OwnerMessageBox, {type OwnerMessageReceipt} from './OwnerMessageBox'
import type { MediaSettingsPublic } from './WatchMediaSettings'
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type MutableRefObject } from 'react'
import { ApiError, type OperatorApi } from './api'
import { captureTab } from './share'
import { releaseWatchHandles } from './watchLogout'
import { isApiInputUnavailable, sessionResetOption, watchAccountChangedHint, watchAgyPathHint,
  watchApiReady, watchLaunchErrorHint, watchTask } from './watchShared'
import { createWalletVisibility } from './watchWalletVisibility'
import { beginQuickWatch, companionModes, quickStages, watchRoomNumber, QuickStartError, unconfirmedStopHint,
  type CompanionMode, type QuickStage } from './watchQuickStart'
import './watch.css'

type Source = 'page' | 'share'
type Reply = { delivery: 'local'|'limited'|'blocked'|'unknown'|'pending'|'submitted', text: string, time: string, version: number }
interface SpeechRow { text: string, time: string }
interface State {
  outputs: Outputs, exact_room: boolean, logged_in?: boolean, chat_max_length?: number
  battery_balance?: number | null
  ready: boolean, can_write: boolean, external: boolean
  auth_mode: '' | 'managed_cli' | 'managed_api' | 'external'
  runner: {kind:string, phase:string, detail:string, resumed?:boolean}
  sessions?: SessionFlags
  resolved_room?: string
  media?: MediaSettingsPublic & { llm_api_ready?: boolean; audio_ready?: boolean }
  id: string, status: string, source: Source | 'login' | '', allowed: boolean, room: string
  share_has_audio?: boolean
  cloud_audio_allowed?: boolean
  capture_epoch?: string
  local_preview_jpeg?: string
  video_frame_unavailable?: boolean
  read_only_video?: boolean
  room_rejection_reason?: string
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
  agy_path_issue?: string
  audio_mode: string
  audio_ready: boolean
  llm_api_ready?: boolean
  llm_api_model?: string
  probe_errors?: string[]
}
const probeNames: Record<string, string> = {
  node: 'Node.js', playwright: 'Playwright', edge: 'Edge', codex: 'Codex', agy: '反重力',
  media: '模型与感知设置', audio_ready: '听声配置', llm_api_ready: '对话 API',
}
const inputs: [Source, string][] = [['page', '后台看直播'], ['share', '共享标签页']]
const ROOM_UNVERIFIED = '正在核实房间信息，暂未接入观众。'
const messages: Record<string, string> = {
  idle: '尚未观看', opening: '正在启动后台浏览器并加载直播间…', login: '请停止观看，再点「登录 B 站」完成验证。', verify: '网页要求验证，请先登录 B 站或改用共享标签页。',
  chat_only: '暂时只有弹幕。可以先让她读文字，等视频恢复后再开启互动。',
  waiting: '已进入房间，等待网页播放器首帧；若一直没有画面，可改用共享标签页',
  room_unverified: ROOM_UNVERIFIED,
  playing: '正在观看', offline: '当前未开播', stalled: '画面暂时中断，正在等待播放器恢复',
  error: '读取失败，请检查网络、Edge 和本机依赖，或改用共享标签页',
  closed: '窗口已关闭，登录结果以 B 站页面为准', stopping: '正在停止…',
  cleanup_unknown: unconfirmedStopHint,
}
function roomUnverifiedText(reason?: string): string {
  if (reason === 'room_mismatch' || reason === 'route_unrecognized') return '页面已离开所选直播，暂未接入观众。'
  if (reason === 'metadata_conflict') return '页面房间信息冲突，出于安全未接入观众。'
  if (reason === 'navigation_changed') return '页面正在跳转，正在重新核实房间…'
  return ROOM_UNVERIFIED
}
function pagePlaceholder(info?: State): string {
  if (info?.video_frame_unavailable) return '播放器在播，但未能取到画面'
  switch (info?.status) {
    case 'login': return '网页弹出登录窗口，请停止观看后点「登录 B 站」'
    case 'verify': return '网页触发风控验证，请先登录 B 站或改用共享标签页'
    case 'offline': return '当前房间未开播'
    case 'error': return '后台采集失败，请检查网络、Edge 或改用共享标签页'
    case 'closed': return '后台采集窗口已关闭'
    case 'stalled': return '画面暂时中断，正在等待播放器恢复…'
    case 'chat_only': return '已读到弹幕，正在等待视频画面…'
    case 'opening': return '正在打开后台浏览器并加载直播间…'
    case 'room_unverified':
      if (info.room_rejection_reason === 'room_mismatch' || info.room_rejection_reason === 'route_unrecognized') {
        return '页面已跳转到其他位置，未接入该房间'
      }
      if (info.room_rejection_reason === 'metadata_conflict') {
        return '页面房间信息冲突，出于安全未接入'
      }
      if (info.room_rejection_reason === 'navigation_changed') {
        return '页面跳转中，正在重新核实房间…'
      }
      return '正在核实房间信息，暂未取到首帧（加载过久可使用标签页共享）'
    default:
      return '等待网页画面 · 加载过久可使用标签页共享'
  }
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
export type WatchDeskControls = {
  audioOffSaved(): void
  holdForLogout(): void
}

export default function WatchDesk({api, controls, paused, visible, budgetOnly, onSettings, onRefresh, onIntegrations}: {
  controls: MutableRefObject<WatchDeskControls | null>
  visible: boolean
  onIntegrations: () => void
  api: OperatorApi, paused: boolean, budgetOnly: boolean, onSettings?: () => void, onRefresh: () => void
}) {
  const [info, setInfo] = useState<State>()
  const [source, choose] = useState<Source>('page')
  const [room, setRoom] = useState(() => { try { return localStorage.getItem('watch-room') || '' } catch { return '' } })
  const [shareRoom, setShareRoom] = useState('')
  const [audio, setAudio] = useState(false)
  const [error, setError] = useState('')
  const [lastReset, setLastReset] = useState<{id: string; kind: CompanionMode; result: 'cleared' | 'failed'}>()
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState('')
  const [unavailable, setUnavailable] = useState(false)
  const [preflight, setPreflight] = useState<Preflight | null>(null)
  const [preflightBusy, setPreflightBusy] = useState(true)
  const [preflightFailed, setPreflightFailed] = useState(false)
  const preflightRequest = useRef<AbortController | null>(null)
  const failedProbes = new Set(preflight?.probe_errors ?? [])
  const probeFailed = (...names: string[]) => names.some(name => failedProbes.has(name))
  const [engine, setEngine] = useState<CompanionMode>(() => {
    try {
      const saved = localStorage.getItem('watch-launch-kind')
      if (saved === 'codex' || saved === 'agy' || saved === 'api') return saved
    } catch { /* optional */ }
    return 'codex'
  })
  const [quickStage, setQuickStage] = useState<QuickStage | null>(null)
  const quick = useRef<ReturnType<typeof beginQuickWatch> | null>(null)
  const capture = useRef<{id: string, tab: Capture} | null>(null)
  const logoutHolding = useRef(false)
  const [captureHeld, setCaptureHeld] = useState(false)
  const [lateShareId, setLateShareId] = useState('')
  const manualBusy = useRef(false)
  const sourceForm = useId()
  const agyPathHintId = useId()
  const form = useRef<HTMLFormElement>(null)
  const serial = useRef(0)
  const walletView = useRef(createWalletVisibility())
  const alive = useRef(true)
  const active = Boolean(info?.id)
  const login = info?.source === 'login'
  const effective = info?.source || source
  const granted = Boolean(info?.allowed)
  const externalGranted = info?.auth_mode === 'external'
  const managedGranted = info?.auth_mode === 'managed_cli' || info?.auth_mode === 'managed_api'
  const finished = ['closed', 'error', 'denied', 'cleanup_unknown'].includes(info?.status || '')
  const accountWarning = active && !finished && !paused && !unavailable ? watchAccountChangedHint(info) : ''
  const showRoomInput = effective !== 'page' || Boolean(info?.exact_room)
  const fresh = showRoomInput && info?.agent_age != null && info.agent_age < 90
  const running = ['starting','waiting','running','stopping'].includes(info?.runner?.phase ?? '')
  const controlsBusy = busy || quickStage !== null
  const ready = Boolean(info?.ready && showRoomInput && !paused && !unavailable)
  const localPreview = !paused && !unavailable && effective === 'page' && info?.status === 'room_unverified'
    ? info.local_preview_jpeg || '' : ''
  const confirmedSelection = !unavailable && (effective === 'page' ? Boolean(info?.exact_room) : ready)
  const selectionStatus = !active || login || finished ? '未选择直播'
    : confirmedSelection ? '已选择' : localPreview ? '已选择 · 本地预览' : '已选择 · 正在加载'

  const reason = unavailable ? '工作台连接中断，正在重连。'
    : paused ? '工作台已暂停，请先恢复。'
    : !info ? '正在连接工作台…'
    : !active ? (source === 'page' ? '输入直播间号后，可以一键启动观众，也可以先仅预览。'
      : '先选择标签页，等预览就绪即可启动本地回复。')
    : login ? (finished ? '登录窗口已关闭，请返回并开始观看。' : '登录页不会共享。完成登录后请关闭窗口，再开始观看。')
    : info.status === 'room_unverified' ? accountWarning || roomUnverifiedText(info.room_rejection_reason)
    : ready ? '' : ['playing','chat_only'].includes(info.status) ? '未读到近期画面或弹幕，请等直播更新或切换观看方式。'
    : messages[info.status] || '请检查直播预览。'
  const launchReason = externalGranted ? '已授权外部 MCP。启动内置客户端前请先撤销外部授权。' : reason
  const apiInputUnavailable = active && !finished && isApiInputUnavailable(engine, info)
  const sessionReset = !paused && !unavailable ? sessionResetOption(engine, info) : ''
  const resetResult = lastReset && lastReset.id === info?.id && lastReset.kind === engine ? lastReset.result : undefined
  const interactionReason = effective === 'share' && !login
      ? '共享标签页无法确认画面和弹幕来自同一房间，只在本地显示 AI 回复，不发弹幕或送礼。需要真实互动时，请用「后台看直播」。'
      : accountWarning || reason || (info?.status !== 'playing' ? '等后台视频播放后才能实发。'
        : !info.exact_room ? '网页跳转到了其他房间号，请用跳转后的完整房间号重新观看。'
        : info.logged_in === false ? '后台独立浏览器当前为游客状态，请先停止观看并点「登录 B 站」完成登录后再开启互动。'
        : info.read_only_video ? '当前内嵌播放器仅供陪看。'
        : !granted ? '先点上方任一「允许并启动」按钮，或单独允许 Agent 陪看。'
        : !info.can_write ? '直播更新中断，恢复后才能开启互动。' : '')

  async function refresh() {
    if (logoutHolding.current && capture.current) return
    const order = ++serial.current
    const walletRequest = document.hidden ? undefined : walletView.current.begin()
    try {
      const data = await api.get<State>('/v1/watch/state')
      if (order !== serial.current || !alive.current) return
      data.audio_mode ??= data.media?.audio_mode ?? 'off'
      if (data.audio_mode !== 'api' && data.audio_mode !== 'local') data.audio_mode = 'off'
      const shared = capture.current
      if (shared) {
        if (shared.id !== data.id || data.source !== 'share') disposeCapture(shared.id)
        else {
          // Close the old audio gate before an epoch rotation can allocate a replacement tap.
          if (data.audio_mode === 'off') shared.tab.setAudioEnabled(false)
          shared.tab.setEpoch(data.capture_epoch ?? '')
          shared.tab.setAudioEnabled(data.audio_mode !== 'off')
        }
      }
      const acceptWallet = !document.hidden && walletView.current.accepts(walletRequest)
      setInfo(acceptWallet ? data : {...data, battery_balance: null})
      setUnavailable(false)
    } catch {
      if (order === serial.current && alive.current) {
        capture.current?.tab.setAudioEnabled(false)
        setUnavailable(true)
        setInfo(prior => prior?.battery_balance != null ? {...prior, battery_balance: null} : prior)
      }
    }
  }
  const refreshPreflight = useCallback(async () => {
    preflightRequest.current?.abort()
    const request = new AbortController()
    preflightRequest.current = request
    setPreflightBusy(true)
    setPreflightFailed(false)
    try {
      const data = await api.get<Preflight>('/v1/watch/preflight', request.signal)
      if (!request.signal.aborted) setPreflight(data)
    } catch {
      if (!request.signal.aborted) { setPreflight(null); setPreflightFailed(true) }
    } finally {
      if (!request.signal.aborted) setPreflightBusy(false)
    }
  }, [api])
  useLayoutEffect(() => {
    alive.current = true
    logoutHolding.current = false
    setCaptureHeld(false)
    setLateShareId('')
    const immediate: WatchDeskControls = {
      audioOffSaved() {
        ++serial.current // The save acknowledgment supersedes any already requested snapshot.
        capture.current?.tab.setAudioEnabled(false)
        setInfo(previous => previous ? {...previous, audio_mode:'off', battery_balance:null} : previous)
      },
      holdForLogout() {
        logoutHolding.current = true
        ++serial.current
        walletView.current.hide()
        setInfo(prior => prior?.battery_balance != null ? {...prior, battery_balance:null} : prior)
        quick.current?.holdForLogout()
        capture.current?.tab.suspend()
        setCaptureHeld(true)
      },
    }
    controls.current = immediate
    void refreshPreflight()
    const leaving = () => {
      quick.current?.cancel()
      if (capture.current) void stop(capture.current.id).catch(() => {})
    }
    window.addEventListener('pagehide', leaving)
    return () => {
      alive.current = false
      if (controls.current === immediate) controls.current = null
      preflightRequest.current?.abort()
      window.removeEventListener('pagehide', leaving)
      releaseWatchHandles(quick, capture)
    }
  }, [api, controls, refreshPreflight])

  useEffect(() => { if (paused) quick.current?.cancel() }, [paused])

  useLayoutEffect(() => {
    let leftPage = false
    const scope = walletView.current
    const conceal = () => {
      scope.hide()
      setInfo(prior => prior?.battery_balance != null ? {...prior, battery_balance: null} : prior)
    }
    const sync = () => {
      if (visible && !paused && !leftPage && !logoutHolding.current && !document.hidden) scope.show()
      else conceal()
    }
    const leave = () => { leftPage = true; conceal() }
    const enter = () => {
      leftPage = false
      sync()
      if (scope.begin() !== undefined) void refresh()
    }
    // Mask before paint when switching panels/owner sessions. A fresh GET may
    // restore the balance only after that same panel is visible again.
    conceal()
    sync()
    document.addEventListener('visibilitychange', sync)
    window.addEventListener('pagehide', leave)
    window.addEventListener('pageshow', enter)
    return () => {
      scope.hide()
      document.removeEventListener('visibilitychange', sync)
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('pageshow', enter)
    }
  }, [api, visible, paused, budgetOnly])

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
  }, [api, visible, paused, budgetOnly])

  async function run(action: () => Promise<void>) {
    if (manualBusy.current) return
    manualBusy.current = true
    setBusy(true)
    setError('')
    try { await action() } catch (e) {
      setError(e instanceof ApiError
        ? watchLaunchErrorHint(e) || (e.status === 503 && e.code === 'stop_unconfirmed' ? unconfirmedStopHint
          : e.status === 400 ? '请检查 B 站房间号格式。' : '操作未完成，请检查连接、暂停状态和当前观看会话。')
        : '共享未开始。请使用 Edge 或 Chrome，选择一个浏览器标签页。')
    } finally { await refresh(); manualBusy.current = false; setBusy(false) }
  }
  function disposeCapture(id: string) {
    const owned = capture.current
    if (owned?.id !== id) return
    capture.current = null
    setLateShareId(previous => previous === id ? '' : previous)
    owned.tab.stop()
  }
  async function stop(id: string) {
    if (!id) return
    disposeCapture(id)
    await api.post('/v1/watch/stop', {id})
  }
  function launch(kind: 'codex'|'agy'|'api'|'stop') {
    void run(async () => {
      if (kind !== 'stop') setLastReset(undefined)
      await api.post('/v1/watch/client', {id:info?.id, kind})
    })
  }
  function resetSession(kind: CompanionMode = engine) {
    const id = info?.id
    if (!id) return
    void run(async () => {
      setLastReset(undefined)
      try {
        await api.post('/v1/watch/session/reset', {id, kind})
        setLastReset({id, kind, result: 'cleared'})
      } catch (issue) {
        if (!(issue instanceof ApiError && issue.status === 503 && issue.code === 'history_storage_unavailable')) throw issue
        setLastReset({id, kind, result: 'failed'})
      }
    })
  }
  async function start(mode: Source | 'login') {
    if (logoutHolding.current) return
    let tab: Capture | undefined
    let id = ''
    let ended = false
    if (mode === 'share') {
      tab = await captureTab(audio && audioMode !== 'off', () => {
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
      // The global mode may change while the picker or start request is open. Leave
      // the selected audio track disabled until the new watch's first owner snapshot.
      tab.setAudioEnabled(false)
    }
    try {
      if (!alive.current || ended || logoutHolding.current) return
      const result = await api.post<{id: string; capture_epoch?: string}>('/v1/watch/start', {
        source: mode, room: (mode === 'share' ? shareRoom : room).trim(), allow_cloud_audio: false,
        ...(tab ? { has_audio: tab.hasAudio } : {}),
      })
      id = result.id
      if (!alive.current || ended) { await stop(id); return }
      // A GET that began before this POST must not tear down the new capture.
      ++serial.current
      if (mode === 'page') {
        rememberRoom(watchRoomNumber(room))
      }
      if (tab) {
        capture.current = {id, tab}
        if (logoutHolding.current) {
          // The start HTTP request preceded logout; retain this handle without ever sampling it.
          tab.suspend()
          setLateShareId(id)
          return
        }
        tab.setEpoch(result.capture_epoch ?? '')
        tab.start(async (capture_epoch, jpeg, wav, thumb, signal) => {
          try {
            await api.post('/v1/watch/frame', {id, capture_epoch, jpeg, wav, thumb}, signal)
          } catch (error) {
            if (signal.aborted) return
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

  const audioMode = info?.audio_mode ?? info?.media?.audio_mode ?? preflight?.audio_mode ?? 'off'
  const maySendAudio = audioMode === 'api' && info?.cloud_audio_allowed === true
  const audioSummary = audioMode === 'off' ? '已关音频'
    : audioMode === 'local' ? '本地听声（未向听声 API 发送音频）'
    : maySendAudio ? (audioApiStatusLabels[info?.audio_api_status || 'idle'] || '已允许听声 API')
    : '未授权听声 API，不发送音频'
  const audioReady = (audioMode === 'api' || audioMode === 'local') && Boolean(info?.media?.audio_ready ?? preflight?.audio_ready)
  const apiReady = watchApiReady(info?.media, preflight)
  const agyPathWarning = watchAgyPathHint(preflight?.agy_path_issue)
  const engineLabel = companionModes.find(([kind]) => kind === engine)?.[1] ?? engine
  const engineAvailable = engine === 'api' ? apiReady : Boolean(preflight?.[engine]) && (engine !== 'agy' || !agyPathWarning)

  function rememberRoom(number: string) {
    if (!number) return
    setRoom(number)
    try { localStorage.setItem('watch-room', number) } catch { /* optional */ }
  }
  function chooseEngine(kind: CompanionMode) {
    setEngine(kind)
    try { localStorage.setItem('watch-launch-kind', kind) } catch { /* optional */ }
  }
  function startTogether() {
    if (logoutHolding.current || quick.current || manualBusy.current || active || !info || paused || unavailable || !engineAvailable) return
    const number = watchRoomNumber(room)
    if (!number) { setError('请检查 B 站房间号或直播间链接。'); return }
    rememberRoom(number)
    setError('')
    setQuickStage('opening')
    const job = beginQuickWatch(api, {room: number, kind: engine}, stage => {
      if (alive.current) setQuickStage(stage)
    })
    quick.current = job
    void job.done.catch(error => {
      if (alive.current && quick.current === job) setError(watchLaunchErrorHint(error) || (error instanceof QuickStartError
        ? error.message : '未能启动观众，请检查直播状态、所选模型与本机服务连接。'))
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
      {unavailable ? '连接中断' : !active ? '未观看' : granted ? (fresh ? 'AI 陪看中' : '已授权 · 等待读取') : maySendAudio ? '预览 · 已允许听声 API' : '仅本机预览'}
    </span></div>
    {(error || unavailable || paused) && <p role="alert" className="notice error">
      {paused ? '工作台已暂停。恢复后请重新开始观看。' : unavailable ? '暂时无法获取状态，下方为上次预览。' : error}
    </p>}
    {captureHeld && active && effective === 'share' && <p className="notice">
      本页已暂停采集标签页的画面和声音。可重试退出，或手动停止观看。
    </p>}
    {lateShareId && lateShareId !== info?.id && <p className="notice">
      标签页共享已暂停，尚未确认后台停止。{' '}
      <button type="button" className="button danger compact" disabled={busy}
        onClick={() => void run(() => stop(lateShareId))}>停止共享标签页</button>
    </p>}
    {!budgetOnly && <div className="watch-preflight" aria-label="本机运行体检">
      <button type="button" className="button compact secondary" disabled={preflightBusy}
        onClick={() => void refreshPreflight()}>{preflightBusy ? '正在预检…' : '刷新预检'}</button>
      {preflightFailed && <span className="notice error" role="alert">本机预检失败，暂时无法确认依赖。请检查工作台连接后刷新预检。</span>}
      {failedProbes.size > 0 && <span className="notice error" role="alert">
        部分预检失败：{Object.entries(probeNames).filter(([key]) => failedProbes.has(key)).map(([, name]) => name).join('、') || '未知检测项'}。其他检测结果仍可用。
      </span>}
      {preflight && <><span className={'tag ' + (preflight.edge && preflight.node && preflight.playwright ? 'positive' : '')}>
        采集环境：{probeFailed('edge','node','playwright') ? '检测未完成' : preflight.edge && preflight.node && preflight.playwright ? '依赖已就绪' : '缺少依赖'}
      </span>
      <span className={'tag ' + (preflight.codex ? 'positive' : '')}>
        Codex：{probeFailed('codex') ? '检测失败' : preflight.codex ? '可用' : '未检测到'}
      </span>
      <span className={'tag ' + (preflight.agy && !agyPathWarning ? 'positive' : '')}>
        反重力：{agyPathWarning ? '目录不支持' : probeFailed('agy') ? '检测失败' : preflight.agy ? '可用' : '未检测到'}
      </span>
      {agyPathWarning && <span id={agyPathHintId} className="notice error" role="status">{agyPathWarning}</span>}
      <span className={'tag ' + (apiReady ? 'positive' : '')}>
        对话 API：{!info?.media && probeFailed('media','llm_api_ready') ? '检测失败' : apiReady ? (info?.media?.llm_api_model || preflight.llm_api_model || '已配置') : '未配置'}
      </span>
      <span className={'tag ' + (audioReady ? 'positive' : '')}>
        听声：{!info?.media && probeFailed('media','audio_ready') ? '检测失败' : audioReady ? (audioMode === 'local' ? '本地就绪' : '已配置') : audioMode === 'off' ? '已关闭' : audioMode === 'local' ? '本地待配置' : '未配转写'}
      </span>
      {active && !login && effective === 'page' && (
        <span className={'tag ' + (!accountWarning && info?.logged_in && info.exact_room && info.status === 'playing' ? 'positive' : '')}>
          B站账号：{accountWarning ? '已关闭发送' : info?.logged_in === false ? '未登录或仅看播'
            : info?.exact_room && info.status === 'playing' ? '已登录' : '检查中'}
        </span>
      )}</>}
    </div>}
    {(budgetOnly || paused) && <article className="card watch-safety">
      <div className="section-header">
        <h2>{paused ? '已暂停' : '工作台安全控制'}</h2>
        <button type="button" className={'button compact ' + (paused ? '' : 'danger')} disabled={busy || unavailable}
          onClick={() => void run(async () => {
            if (!paused) quick.current?.cancel()
            await api.post(paused ? '/v1/safety/resume' : '/v1/safety/pause')
            onRefresh()
          })}>{paused ? '恢复工作台' : '暂停工作台'}</button>
      </div>
      <p>暂停会结束观看、停止后台 Agent 并关闭两项互动。这里和主页共用同一份送礼上限，保存后立即生效。</p>
    </article>}
    <div className="watch-columns">
      <div className="watch-stack watch-source" tabIndex={-1} hidden={budgetOnly}>
        {quickStage && <div className="card section-header">
          <p role="status">{localPreview && quickStage === 'waiting' ? '本地预览中，正在连接观众…' : quickStages[quickStage]}</p>
          <button type="button" className="button danger compact" disabled={quickStage === 'cancelling'}
            onClick={() => { quick.current?.cancel() }}>停止启动并结束观看</button>
        </div>}
        <article className="card">
          {!active ? <form id={sourceForm} ref={form} className="watch-form" autoComplete="off"
            onSubmit={e => { e.preventDefault(); if (source === 'page') startTogether(); else void run(() => start(source)) }}>
            <div className="watch-switch">{inputs.map(([id, label]) =>
              <button type="button" key={id} aria-pressed={source === id} disabled={controlsBusy}
                onClick={() => { choose(id); setError('') }}>{label}</button>)}</div>
            <div className="field">
              <label htmlFor="watch-room">{source === 'share' ? '另读 B 站房间弹幕（可选：房间号或链接）' : 'B 站直播间号或链接'}</label>
              <input id="watch-room" value={source === 'share' ? shareRoom : room} onChange={e => {
                  const next = e.target.value
                  if (source === 'share') setShareRoom(next)
                  else setRoom(next)
                }}
                required={source !== 'share'} maxLength={2048} disabled={controlsBusy}
                placeholder={source === 'share' ? '可选：读取指定房间的弹幕，不会发送' : '房间号或 https://live.bilibili.com/…'} />
            </div>
            {source === 'page' && <>
              <p>已选 {engineLabel}。一键启动会先确认指定房间，再让模型开始陪看；不会开启发弹幕或送礼物。</p>
              {!engineAvailable && !(engine === 'agy' && agyPathWarning) && <p className="muted">请先配置所选模型或安装并登录对应 CLI，也可先仅预览。</p>}
            </>}
            <p className="muted" id={sourceForm + '-preview-audio'}>
              仅预览不会向听声 API 发送音频。{audioMode === 'api'
                ? '已配置 API 转写；启动内置观众后，音频片段可能发往所设服务。'
                : '当前未启用 API 转写。'}
            </p>
            {source === 'share' && <>
              <p>选中后会采集整个标签页，请先关闭私信等敏感内容。填写房号可另读该房间弹幕，但共享画面与房号无法核对，AI 只在本地回复，不会发弹幕或送礼。</p>
              <label><input type="checkbox" checked={audio && audioMode !== 'off'} disabled={controlsBusy || audioMode === 'off'}
                aria-describedby={audioMode === 'off' ? sourceForm + '-audio-off' : undefined}
                onChange={e => setAudio(e.target.checked)} /> 同时共享标签页声音</label>
              {audioMode === 'off' && <small id={sourceForm + '-audio-off'}>全局音频已关闭</small>}
            </>}
          </form> : <>
            <div className="section-header">
              <h2>{login ? '独立浏览器登录' : effective === 'share' ? (info?.room ? '标签页共享 · 另读弹幕 ' + info.room : '标签页共享') : '房间 ' + info?.room}</h2>
              {!quickStage && <button type="button" className="button danger compact" disabled={busy || !info?.id} onClick={() => { void run(() => stop(info?.id ?? '')) }}>
                {finished ? '返回' : login ? '关闭登录窗口' : '停止观看'}</button>}
            </div>
            <p className={finished && info?.status !== 'closed' ? 'notice error' : 'muted'}>
              {login && !finished ? '请在登录窗口操作。'
                : accountWarning && ['room_unverified', 'playing', 'chat_only'].includes(info?.status ?? '') ? accountWarning
                : localPreview ? '本地预览 · 无声'
                : info?.status === 'room_unverified' ? roomUnverifiedText(info.room_rejection_reason)
                : messages[info?.status || '']}
            </p>
            {login ? <p className="notice">在 B 站官方页面扫码或验证，完成后关闭登录窗口，再返回输入房间号。登录状态由独立浏览器保存，Agent 不能查看登录页。</p>
              : <div className="watch-video">
                {showRoomInput && info?.jpeg ? <img src={'data:image/jpeg;base64,' + info.jpeg} alt="最近一帧直播画面" />
                  : localPreview ? <img src={'data:image/jpeg;base64,' + localPreview} alt="本地直播预览画面" />
                  : <span>{effective === 'page' ? pagePlaceholder(info) : '等待共享画面'}</span>}
              </div>}
          </>}
          {active && !login && <OwnerMessageBox key={(info?.id ?? '') + ':' + (info?.owner_message?.run ?? '')}
            api={api} receipt={info?.owner_message} watchId={info?.id ?? ''} room={info?.room ?? ''}
            disabled={!active || paused || unavailable || finished} refresh={refresh} />}
          {!active ? <div className="actions">
              <button className="button" type="submit" form={sourceForm} disabled={captureHeld || controlsBusy || paused || !info || unavailable || (source === 'page' && !engineAvailable)}>
                {source === 'page' ? '一键启动观众' : '选择标签页'}
              </button>
              {source === 'page' && <button className="button secondary" type="button" disabled={captureHeld || controlsBusy || paused || !info || unavailable}
                aria-describedby={sourceForm + '-preview-audio'}
                onClick={() => { if (form.current?.reportValidity()) void run(() => start('page')) }}>仅预览</button>}
              <button className="button secondary" type="button" disabled={captureHeld || controlsBusy || paused || !info || unavailable}
                onClick={() => void run(() => start('login'))}>登录 B 站</button>
            </div> : !login && (
            <p className="watch-meta">更新 {info?.version} 次　{info?.age != null && info.age + ' 秒前　'}{audioSummary}{cadenceSummary ? '　' + cadenceSummary : ''}</p>
          )}
        </article>
        {active && !login && showRoomInput && (info?.audio_mode === 'api' || info?.audio_mode === 'local' || (info?.speech?.length ?? 0) > 0) && <article className="card">
          <div className="section-header"><h2>主播语音转写</h2><span className="tag">{audioSummary}</span></div>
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
          <div className="section-header">
            <h2>让她一起看</h2>
            <div className="watch-agent-meta">
              {fresh && <small>{info?.agent_age} 秒前读取</small>}
              <span className={'tag ' + (confirmedSelection ? 'positive' : '')} role="status">{selectionStatus}</span>
            </div>
          </div>
          {!running && <p>选择启动方式后，可从左侧一键启动，或在预览确认后单独启动。允许后内容可能发往所选模型。{audioMode === 'api' && '启动内置观众还会允许把直播音频发往所配听声 API。'}</p>}
          <AgentButtons activeWatch={active && !login && !finished} ready={ready && !externalGranted} busy={controlsBusy} allowed={managedGranted} launch={launch}
            selectedKind={engine} chooseKind={chooseEngine} selectionOnly={!active || quickStage !== null}
            runner={info?.runner ?? {kind:'',phase:'idle',detail:''}} sessionReset={sessionReset}
            apiReady={apiReady} apiInputUnavailable={apiInputUnavailable} agyPathHintId={agyPathWarning ? agyPathHintId : undefined} onSettings={onSettings}
            resetResult={resetResult}
            onResetSession={() => resetSession(engine)} reason={launchReason} />
          {!running && !managedGranted && !quickStage && (ready || externalGranted) && <div className="actions"><button type="button" className={'button compact ' + (externalGranted ? 'danger' : 'secondary')}
            disabled={busy}
            onClick={() => void run(async () => {
              await api.post('/v1/watch/access', {id:info?.id, allow:!externalGranted})
            })}>
            {externalGranted ? '撤销外部授权' : '允许外部接入'}</button>
            <small>{externalGranted ? '撤销会同步关闭互动' : '仅授权给外部 MCP 客户端读取'}</small></div>}
          {externalGranted && <div className="actions">
            <button type="button" className="button secondary compact" onClick={()=>void copy(watchTask)}>
              {copied === watchTask ? '已复制' : '复制外部陪看指令'}</button>
            <button type="button" className="button secondary compact" onClick={onIntegrations}>外部接入详情</button>
          </div>}
        </article>
        <DeliveryControls api={api}
          info={info && (!visible || paused || document.hidden ? {...info, battery_balance: null} : info)}
          refresh={refresh} reason={interactionReason} />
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
    <p className="muted">{{local:'仅本地展示（未发弹幕）',submitted:'已点击发送，以平台为准',unknown:'结果待核对，请勿重发',limited:'已限频或超长，仅本地',blocked:'网页未能提交，仅本地',pending:'正在提交…'}[reply.delivery]}</p>
    <textarea readOnly={['submitted','unknown','pending'].includes(reply.delivery)} aria-label="编辑候选弹幕"  rows={2} maxLength={160} value={text} onChange={e => setText(e.target.value)} />
    <div className="section-header"><small>{reply.time} · 第 {reply.version} 次更新</small>
      <button className="button compact" type="button" disabled={!text.trim() || ["submitted","unknown","pending"].includes(reply.delivery)} onClick={() => void copy(text)}>{copied === text ? '已复制' : '复制弹幕'}</button>
    </div>
  </div>
}
