import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, OperatorApi } from './api'
import { stopForLogout } from './watchLogout'
import type { DesktopStatus } from './api'
import WatchDesk, {type WatchDeskControls} from './WatchDesk'
import WatchSandboxStats from './WatchSandboxStats'
import WatchMcpIntegrations from './WatchMcpIntegrations'
import WatchMediaSettings from './WatchMediaSettings'
import PersonaStudio from './PersonaStudio'
import './watchTools.css'

type Tab = 'watch' | 'persona' | 'dashboard' | 'perception' | 'safety' | 'integrations'

const sessionKey = 'live-viewer-desktop'
const launchTicket = location.hash.match(/^#open=([\w-]{43})$/)?.[1]
if (location.hash.startsWith('#open=')) history.replaceState(null, '', location.pathname)

const pages: { id: Tab; label: string; glyph: string }[] = [
  { id: 'watch', label: '直播陪看', glyph: '◉' },
  { id: 'persona', label: '人设工作室', glyph: '✎' },
  { id: 'dashboard', label: '试聊与统计', glyph: '▦' },
  { id: 'perception', label: '模型与感知', glyph: '◎' },
  { id: 'safety', label: '安全与预算', glyph: '◇' },
  { id: 'integrations', label: '外部接入', glyph: '↔' },
]

function Brand() {
  return (
    <div className="brand">
      <span className="brand-mark" aria-hidden="true"><i /><i /><i /></span>
      <span><strong>直播陪看台</strong><small>LIVE AI VIEWER</small></span>
    </div>
  )
}

export default function App() {
  const [checking, setChecking] = useState(true)
  const [api, setApi] = useState<OperatorApi | null>(null)
  const active = useRef<OperatorApi | null>(null)
  const releaseAuthority = useRef<(() => void) | null>(null)
  const [paused, setPaused] = useState(false)
  const [tab, setTab] = useState<Tab>('watch')
  const [health, setHealth] = useState<'ready' | 'offline'>('ready')
  const main = useRef<HTMLElement>(null)
  const [logoutState, setLogoutState] = useState<'idle' | 'stopping' | 'failed'>('idle')
  const stopping = useRef<OperatorApi | null>(null)
  const watchControls = useRef<WatchDeskControls | null>(null)

  const endSession = useCallback((current: OperatorApi) => {
    if (active.current !== current) return
    try { sessionStorage.removeItem(sessionKey) } catch { /* optional */ }
    active.current = null
    releaseAuthority.current?.()
    releaseAuthority.current = null
    current.close()
    setApi(null)
    setPaused(false)
    setTab('watch')
  }, [])

  const startSession = useCallback((next: OperatorApi, initial: DesktopStatus) => {
    releaseAuthority.current?.()
    active.current?.close()
    active.current = next
    releaseAuthority.current = next.onAuthorityLost(() => endSession(next))
    setApi(next)
    setPaused(Boolean(initial?.safety?.paused))
    setTab('watch')
    setHealth('ready')
    setLogoutState('idle')
  }, [endSession])

  const refreshStatus = useCallback(async () => {
    const current = active.current
    if (!current) return
    try {
      const next = await current.get<DesktopStatus>('/v1/status')
      if (active.current !== current) return
      setPaused(Boolean(next?.safety?.paused))
      setHealth('ready')
    } catch (error) {
      if (active.current !== current) return
      if (error instanceof ApiError && error.code === 'authority_lost') return
      setHealth('offline')
    }
  }, [])

  useEffect(() => () => {
    const outstanding = active.current
    active.current = null
    releaseAuthority.current?.()
    releaseAuthority.current = null
    outstanding?.close()
  }, [])

  useEffect(() => {
    let cancelled = false
    async function boot() {
      const params = {
        mode: 'same-origin',
        cache: 'no-store',
        credentials: 'omit',
        redirect: 'error',
        signal: AbortSignal.timeout(6000),
      } as const
      try {
        const response = await fetch('/ui/desktop', params)
        if (!response.ok || !(await response.json()).desktop || cancelled) return
        let token: string | null = null
        if (launchTicket) {
          const result = await fetch('/ui/unlock', {
            ...params,
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ticket: launchTicket }),
          })
          if (result.ok) token = (await result.json()).token
        }
        if (!token) token = sessionStorage.getItem(sessionKey)
        if (!token || cancelled) return
        const next = new OperatorApi(token)
        const initial = await next.get<DesktopStatus>('/v1/status')
        if (cancelled) { next.close(); return }
        try { sessionStorage.setItem(sessionKey, token) } catch { /* tab memory only */ }
        startSession(next, initial)
      } catch {
        try { sessionStorage.removeItem(sessionKey) } catch { /* optional */ }
      } finally {
        if (!cancelled) setChecking(false)
      }
    }
    void boot()
    return () => { cancelled = true }
  }, [startSession])

  useEffect(() => {
    if (!api) return
    let disposed = false
    let timer = 0
    const poll = async () => {
      if (!document.hidden) await refreshStatus()
      if (!disposed) timer = window.setTimeout(poll, 5000)
    }
    timer = window.setTimeout(poll, 5000)
    const onVisible = () => { if (!document.hidden) void refreshStatus() }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      disposed = true
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [api, refreshStatus])

  async function logout() {
    const current = active.current
    if (!current || stopping.current === current) return
    stopping.current = current
    try { watchControls.current?.holdForLogout() } catch { /* Backend emergency stop must still run. */ }
    setLogoutState('stopping')
    try {
      const stopped = await stopForLogout(current, () => endSession(current))
      if (!stopped && active.current === current) setLogoutState('failed')
    } finally {
      if (stopping.current === current) stopping.current = null
    }
  }

  if (checking || !api) {
    return (
      <main className="login-panel">
        <Brand />
        <h1>{checking ? '正在打开工作台…' : '请从启动窗口重新打开'}</h1>
        {!checking && (
          <p className="muted">
            回到「启动工作台」窗口按一次回车即可进入。窗口已关闭时，请重新双击 启动工作台.cmd。
          </p>
        )}
      </main>
    )
  }

  function navigate(next: Tab) {
    setTab(next)
    window.requestAnimationFrame(() => main.current?.focus())
  }

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-content">跳到正文</a>
      <aside className="sidebar">
        <Brand />
        <p className="nav-caption">工作区</p>
        <nav className="tab-list" aria-label="控制台页面">
          {pages.map(item => (
            <button
              type="button"
              key={item.id}
              aria-current={tab === item.id ? 'page' : undefined}
              className={tab === item.id ? 'tab active' : 'tab'}
              onClick={() => navigate(item.id)}
            >
              <span className="tab-glyph" aria-hidden="true">{item.glyph}</span>{item.label}
            </button>
          ))}
        </nav>
        <div className="sidebar-foot"><span className="signal-dot" /> 桌面 AI 观众工作台</div>
      </aside>
      <div className="workspace">
        <header className="top-bar">
          <div className="crumb">
            <span>工作台</span>
            <span aria-hidden="true">/</span>
            <strong>{pages.find(item => item.id === tab)?.label}</strong>
          </div>
          <div className="top-actions">
            <span className={`status-pill ${health}`}>
              <span className="signal-dot" />{health === 'ready' ? '本机已连接' : '连接中断'}
            </span>
            <button className="button secondary logout" type="button" disabled={logoutState === 'stopping'} onClick={logout}>
              {logoutState === 'stopping' ? '正在停止…' : '退出'}
            </button>
          </div>
        </header>
        <main className="workspace-content" id="main-content" tabIndex={-1} ref={main}>
          {logoutState === 'failed' && <p className="notice error" role="alert">
            停止后端陪看失败，后台可能仍在运行（含自动送礼），请重试退出或直接关闭启动窗口。
          </p>}
          {health !== 'ready' && (
            <p className="notice error" role="status">
              暂时连不上本地服务，页面保留的是上次读取的状态。
            </p>
          )}
          <div hidden={tab !== 'watch' && tab !== 'safety'}>
            <WatchDesk
              api={api}
              controls={watchControls}
              paused={paused}
              budgetOnly={tab === 'safety'}
              visible={tab === 'watch' || tab === 'safety'}
              onSettings={() => navigate('perception')}
              onIntegrations={() => navigate('integrations')}
              onRefresh={() => void refreshStatus()}
            />
          </div>
          {tab === 'persona' && (
            <PersonaStudio api={api} desktop onSandbox={() => navigate('dashboard')} />
          )}
          {tab === 'dashboard' && <WatchSandboxStats api={api} onNavigate={navigate} />}
          {tab === 'perception' && <WatchMediaSettings api={api} onAudioOffSaved={() => {
            if (active.current === api) watchControls.current?.audioOffSaved()
          }} />}
          {tab === 'integrations' && <WatchMcpIntegrations api={api} />}
        </main>
        <footer className="workspace-foot">LIVE AI VIEWER <span>AI 观众 · 互动权限由你设置</span></footer>
      </div>
    </div>
  )
}
