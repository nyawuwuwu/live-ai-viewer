import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ApiError, OperatorApi, OPERATOR_TOKEN_PATTERN, apiErrorMessage } from './api'
import type { ViewerStatus } from './api'
import Dashboard from './Dashboard'
import Integrations from './Integrations'
import ModelPerception from './ModelPerception'
import PersonaStudio from './PersonaStudio'
import SafetyBudget from './SafetyBudget'

type Tab = 'dashboard' | 'perception' | 'persona' | 'safety' | 'integrations'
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

function Login({ onSession }: { onSession: (api: OperatorApi, value: ViewerStatus) => void }) {
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const draft = useRef<OperatorApi | null>(null)

  useEffect(() => () => draft.current?.close(), [])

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
      const status = await api.get<ViewerStatus>('/v1/status')
      draft.current = null
      setToken('')
      onSession(api, status)
    } catch (cause) {
      api.close()
      draft.current = null
      setToken('')
      setError(apiErrorMessage(cause))
    } finally {
      setBusy(false)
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
  const [api, setApi] = useState<OperatorApi | null>(null)
  const active = useRef<OperatorApi | null>(null)
  const [status, setStatus] = useState<ViewerStatus | null>(null)
  const [tab, setTab] = useState<Tab>('dashboard')
  const [health, setHealth] = useState<'ready' | 'offline' | 'denied'>('ready')
  const [revision, setRevision] = useState(0)
  const main = useRef<HTMLElement>(null)

  useEffect(() => () => active.current?.close(), [])

  function onSession(next: OperatorApi, initial: ViewerStatus) {
    active.current?.close()
    active.current = next
    setApi(next)
    setStatus(initial)
    setTab('dashboard')
    setHealth('ready')
  }

  function logout() {
    active.current?.close()
    active.current = null
    setApi(null)
    setStatus(null)
    setTab('dashboard')
  }

  useEffect(() => {
    if (!api) return
    const controller = new AbortController()
    let timer: number | undefined
    async function update() {
      if (!api) return
      try {
        const value = await api.get<ViewerStatus>('/v1/status', controller.signal)
        if (!controller.signal.aborted) {
          setStatus(value)
          setHealth('ready')
        }
      } catch (error) {
        if (controller.signal.aborted) return
        setHealth(error instanceof ApiError && [401, 403].includes(error.status) ? 'denied' : 'offline')
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(update, 4000)
      }
    }
    if (revision === 0) timer = window.setTimeout(update, 4000)
    else void update()
    return () => {
      controller.abort()
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [api, revision])

  if (!api || !status) return <Login onSession={onSession} />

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
          {tabs.map(item => (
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
          <div className="crumb"><span>控制台</span><span aria-hidden="true">/</span><strong>{tabs.find(item => item.id === tab)?.label}</strong></div>
          <div className="top-actions">
            <span className={`status-pill ${health}`}>
              <span className="signal-dot" />{health === 'ready' ? '本机已连接' : health === 'denied' ? '授权失效' : '连接中断'}
            </span>
            <button className="button secondary logout" type="button" onClick={logout}>退出</button>
          </div>
        </header>
        <main className="workspace-content" id="main-content" tabIndex={-1} ref={main}>
          {health !== 'ready' && (
            <p className="notice error" role="status">
              {health === 'denied' ? '当前授权已失效，请退出后重新输入令牌。' : '暂时连不上本地服务，页面保留的是上次读取的状态。'}
            </p>
          )}
          {tab === 'dashboard' && <Dashboard api={api} status={status} onRefresh={() => setRevision(n => n + 1)} />}
          {tab === 'perception' && <ModelPerception api={api} />}
          {tab === 'persona' && <PersonaStudio api={api} />}
          {tab === 'safety' && <SafetyBudget api={api} />}
          {tab === 'integrations' && <Integrations enabled={status.agent_rpc_enabled} />}
        </main>
        <footer className="workspace-foot">LIVE AI VIEWER <span>本地模拟 · 不实发</span></footer>
      </div>
    </div>
  )
}
