import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { OperatorApi, OPERATOR_TOKEN_PATTERN, apiErrorMessage } from './api'
import type { ViewerStatus } from './api'
import { startOperatorStatusFeed } from './operatorStatusFeed'
import Dashboard from './Dashboard'
import WatchDesk from './WatchDesk'
import Integrations from './Integrations'
import ModelPerception from './ModelPerception'
import WatchMediaSettings from './WatchMediaSettings'
import MockMaoLab from './MockMaoLabPanel'
import { isMockMaoLabLogin, type MockMaoLabMarker } from './mockMaoLab'
import PersonaStudio from './PersonaStudio'
import SafetyBudget from './SafetyBudget'

type OperatorSessionStatus = ViewerStatus | MockMaoLabMarker

type Tab = 'watch' | 'dashboard' | 'perception' | 'persona' | 'safety' | 'integrations'
const sessionKey = 'live-viewer-desktop'
const launchTicket = location.hash.match(/^#open=([\w-]{43})$/)?.[1]
if (location.hash.startsWith('#open=')) history.replaceState(null, '', location.pathname)
const tabs: { id: Tab; label: string; glyph: string }[] = [
  { id: 'dashboard', label: '概览', glyph: '▦' },
  { id: 'perception', label: '模型与感知', glyph: '◎' },
  { id: 'persona', label: '人设工作室', glyph: '✎' },
  { id: 'safety', label: '安全与预算', glyph: '◇' },
  { id: 'integrations', label: '接入配置', glyph: '↔' },
]

function Brand() {
  return (
    <div className="brand">
      <span className="brand-mark" aria-hidden="true"><i /><i /><i /></span>
      <span><strong>直播观察台</strong><small>LIVE AI VIEWER</small></span>
    </div>
  )
}

function Login({ onSession, initialError }: {
  onSession: (api: OperatorApi, value: OperatorSessionStatus) => void
  initialError: string
}) {
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(initialError)
  const draft = useRef<OperatorApi | null>(null)

  useEffect(() => () => {
    const outstanding = draft.current
    draft.current = null
    outstanding?.close()
  }, [])

  async function signIn(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (draft.current) return
    const value = token.trim()
    if (!OPERATOR_TOKEN_PATTERN.test(value)) {
      setError('请输入控制台启动时配置的操作员令牌。')
      return
    }
    setError('')
    setBusy(true)
    const api = new OperatorApi(value)
    draft.current = api
    try {
      const status = await api.get<OperatorSessionStatus>('/v1/status')
      isMockMaoLabLogin(status) // Reject a malformed explicit mode rather than falling back.
      if (draft.current !== api) return
      draft.current = null
      setToken('')
      setBusy(false)
      onSession(api, status)
    } catch (cause) {
      api.close()
      if (draft.current !== api) return
      draft.current = null
      setToken('')
      setBusy(false)
      setError(apiErrorMessage(cause))
    }
  }

  return (
    <main className="login-shell" id="main-content">
      <div className="login-panel">
        <Brand />
        <div className="login-copy">
          <p className="eyebrow">LOCAL OPERATOR DESK</p>
          <h1>进入控制台</h1>
          <p className="muted">观察本地模拟直播间，管理代理和建议。不连接真实直播，也不发送消息或礼物。</p>
        </div>
        <form onSubmit={signIn} className="field">
          <label htmlFor="operator-token">操作员令牌</label>
          <input
            id="operator-token" type="password" value={token} autoComplete="off" spellCheck={false}
            autoCapitalize="none" onChange={event => setToken(event.target.value)}
            required maxLength={256} aria-describedby="token-hint"
          />
          <p className="muted" id="token-hint">令牌只存在于当前页面内存，刷新或退出后需要重新输入。</p>
          {error && <p className="notice error" role="alert">{error}</p>}
          <button className="button" type="submit" disabled={busy}>
            {busy ? '正在验证…' : '进入控制台'}
          </button>
        </form>
      </div>
      <div className="login-visual" aria-hidden="true">
        <div className="vision-grid" />
        <div className="login-orbit login-orbit-one" />
        <div className="login-orbit login-orbit-two" />
        <div className="signal-caption"><span /> LOCAL SIGNAL / 01</div>
        <div className="visual-title">把建议留在<br />控制台。</div>
        <div className="visual-foot">MOCK WORKSPACE <span>NO PLATFORM WRITES</span></div>
      </div>
    </main>
  )
}

export default function App() {
  const [desktop, setDesktop] = useState(false)
  const [checking, setChecking] = useState(true)
  const [api, setApi] = useState<OperatorApi | null>(null)
  const active = useRef<OperatorApi | null>(null)
  const releaseAuthority = useRef<(() => void) | null>(null)
  const [status, setStatus] = useState<ViewerStatus | null>(null)
  const [maoLab, setMaoLab] = useState(false)
  const [tab, setTab] = useState<Tab>('dashboard')
  const [health, setHealth] = useState<'ready' | 'offline'>('ready')
  const [draftReadEpoch, setDraftReadEpoch] = useState(0)
  const draftEpoch = useRef(0)
  const currentDraftEpoch = useCallback(() => draftEpoch.current, [])
  const [loginError, setLoginError] = useState('')
  const refresh = useRef<() => void>(() => undefined)
  const main = useRef<HTMLElement>(null)

  useEffect(() => () => {
    const outstanding = active.current
    active.current = null
    releaseAuthority.current?.()
    releaseAuthority.current = null
    outstanding?.close()
  }, [])

  useEffect(() => {
    let cancelled = false
    async function start() {
      const params = { mode: 'same-origin', cache: 'no-store', credentials: 'omit',
        redirect: 'error', signal: AbortSignal.timeout(6000) } as const
      try {
        const response = await fetch('/ui/desktop', params)
        if (!response.ok || !(await response.json()).desktop || cancelled) return
        setDesktop(true)
        let token: string | null = null
        if (launchTicket) {
          const result = await fetch('/ui/unlock', { ...params, method: 'POST',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ticket: launchTicket }) })
          if (result.ok) token = (await result.json()).token
        }
        if (!token) token = sessionStorage.getItem(sessionKey)
        if (!token || cancelled) return
        const next = new OperatorApi(token)
        const status = await next.get<ViewerStatus>('/v1/status')
        if (cancelled) { next.close(); return }
        try { sessionStorage.setItem(sessionKey, token) } catch { /* tab memory only */ }
        onSession(next, status, true)
      } catch {
        try { sessionStorage.removeItem(sessionKey) } catch { /* optional */ }
      } finally { if (!cancelled) setChecking(false) }
    }
    void start()
    return () => { cancelled = true }
  }, [])

  function onSession(next: OperatorApi, initial: OperatorSessionStatus, local = false) {
    releaseAuthority.current?.()
    active.current?.close()
    active.current = next
    // Register before rendering any operator panes. Every protected call shares
    // this API instance, not just status refreshes and the live stream.
    releaseAuthority.current = next.onAuthorityLost(() => endSession(next, true))
    setApi(next)
    if (isMockMaoLabLogin(initial)) {
      setStatus(null)
      setMaoLab(true)
    } else {
      setStatus(initial)
      setMaoLab(false)
    }
    setTab(local ? 'watch' : 'dashboard')
    setHealth('ready')
    setLoginError('')
  }

  function endSession(current: OperatorApi, denied = false) {
    if (active.current !== current) return
    try { sessionStorage.removeItem(sessionKey) } catch { /* optional */ }
    // Invalidate synchronously, before React runs the old effect's cleanup.
    active.current = null
    releaseAuthority.current?.()
    releaseAuthority.current = null
    refresh.current = () => undefined
    current.close()
    setApi(null)
    setMaoLab(false)
    setStatus(null)
    setTab('dashboard')
    setLoginError(denied ? '当前授权已失效，请重新输入操作员令牌。' : '')
  }

  async function logout() {
    if (desktop && active.current) {
      const current = active.current
      try {
        const state = await current.get<{id:string}>('/v1/watch/state')
        if (state.id) await current.post('/v1/watch/stop', {id:state.id})
      } catch { /* a disconnected host also expires the feed */ }
    }
    if (active.current) endSession(active.current)
  }

  useEffect(() => {
    if (!api || maoLab) return
    const feed = startOperatorStatusFeed(api, {
      status(value) { if (active.current === api) setStatus(value) },
      health(value) {
        if (active.current !== api) return
        if (value === 'denied') endSession(api, true)
        else {
          if (value === 'offline') {
            draftEpoch.current += 1
            setDraftReadEpoch(draftEpoch.current)
          }
          setHealth(value)
        }
      },
    })
    refresh.current = feed.refresh
    return () => {
      feed.close()
      refresh.current = () => undefined
    }
  }, [api, maoLab])

  if (checking || (desktop && !api)) return <main className="login-panel">
    <Brand /><h1>{checking ? '正在打开工作台…' : '请从启动窗口重新打开'}</h1>
    {!checking && <p className="muted">回到「启动工作台」的黑色窗口，按一次回车即可进入。窗口已关闭时，请重新双击启动工作台.cmd。</p>}
  </main>
  if (api && maoLab) return <MockMaoLab api={api} onExit={logout} />
  if (!api || !status) return <Login onSession={onSession} initialError={loginError} />

  function navigate(next: Tab) {
    setTab(next)
    window.requestAnimationFrame(() => main.current?.focus())
  }

  const pages: typeof tabs = desktop ? [
    { id: 'watch', label: '直播陪看', glyph: '◉' },
    { id: 'persona', label: '人设工作室', glyph: '✎' },
    ...tabs.filter(t => t.id !== 'persona').map(t => ({
      ...t, label: t.id === 'dashboard' ? '模拟概览' : t.id === 'integrations' ? '模拟接入' : t.label
    }))
  ] : tabs
  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-content">跳到正文</a>
      <aside className="sidebar">
        <Brand />
        <p className="nav-caption">工作区</p>
        <nav className="tab-list" aria-label="控制台页面">
          {pages.map(item => (
            <button type="button" key={item.id} aria-current={tab === item.id ? 'page' : undefined}
              className={tab === item.id ? 'tab active' : 'tab'} onClick={() => navigate(item.id)}>
              <span className="tab-glyph" aria-hidden="true">{item.glyph}</span>{item.label}
            </button>
          ))}
        </nav>
        <div className="sidebar-foot"><span className="signal-dot" /> 本地操作员界面</div>
      </aside>
      <div className="workspace">
        <header className="top-bar">
          <div className="crumb"><span>控制台</span><span aria-hidden="true">/</span><strong>{pages.find(item => item.id === tab)?.label}</strong></div>
          <div className="top-actions">
            <span className={`status-pill ${health}`}>
              <span className="signal-dot" />{health === 'ready' ? '本机已连接' : '连接中断'}
            </span>
            <button className="button secondary logout" type="button" onClick={logout}>退出</button>
          </div>
        </header>
        <main className="workspace-content" id="main-content" tabIndex={-1} ref={main}>
          {health !== 'ready' && (
            <p className="notice error" role="status">
              暂时连不上本地服务，页面保留的是上次读取的状态。
            </p>
          )}
          {desktop && <div hidden={tab !== 'watch' && tab !== 'safety'}>
            <WatchDesk api={api} paused={status.safety.paused} budgetOnly={tab === 'safety'}
              onWatch={() => navigate('watch')} onSettings={() => navigate('perception')}
              onRefresh={() => refresh.current()} />
          </div>}
          {desktop && tab === 'persona' && <p className="notice">保存人设后会即时同步到正在陪看的会话，无需重启。</p>}
          {desktop && ['dashboard', 'integrations'].includes(tab) && <p className="notice">模拟演练区。直播互动与送礼上限请前往「直播陪看」或「安全与预算」。</p>}
          {tab === 'dashboard' && <Dashboard api={api} status={status} onRefresh={() => refresh.current()} />}
          {desktop && tab === 'perception' && <>
            <WatchMediaSettings api={api} onWatch={() => navigate('watch')} />
            <details className="card">
              <summary>模拟感知草稿（仅供演练，不影响真实直播陪看）</summary>
              <ModelPerception api={api} healthy={health === 'ready'} readEpoch={draftReadEpoch} currentEpoch={currentDraftEpoch} />
            </details>
          </>}
          {!desktop && tab === 'perception' && <ModelPerception api={api} healthy={health === 'ready'} readEpoch={draftReadEpoch} currentEpoch={currentDraftEpoch} />}
          {tab === 'persona' && <PersonaStudio api={api} desktop={desktop} />}
          {desktop && tab === 'dashboard' && <details className="card">
            <summary>模拟规则（仅供演练，不影响直播送礼额度）</summary>
            <SafetyBudget api={api} healthy={health === 'ready'} readEpoch={draftReadEpoch} currentEpoch={currentDraftEpoch} />
          </details>}
          {!desktop && tab === 'safety' && <SafetyBudget api={api} healthy={health === 'ready'}
            readEpoch={draftReadEpoch} currentEpoch={currentDraftEpoch} />}
          {tab === 'integrations' && <Integrations status={status} healthy={health === 'ready'} />}
        </main>
        <footer className="workspace-foot">LIVE AI VIEWER <span>{desktop ? 'AI 观众 · 互动权限由你设置' : '本地模拟 · 不实发'}</span></footer>
      </div>
    </div>
  )
}
