import { useCallback, useEffect, useRef, useState } from 'react'
import type { OperatorApi } from './api'
import MockManualBatteryNote from './MockManualBatteryNote'
import MockMaoChat from './MockMaoChatPanel'
import { decodeMockMaoLabState, mockMaoConfirmation, stageMockMaoQuote, type MockMaoLabState } from './mockMaoLab'
import { formatMockMao } from './mockMoneyWireV2'

const PATH = '/v1/mock-mao-lab/'
type Action = 'state' | 'arm' | 'quote' | 'confirm' | 'exercise-cap'
type Display = Omit<MockMaoLabState, 'quote'>
type Ticket = NonNullable<ReturnType<typeof stageMockMaoQuote>>

const statusText = {
  PENDING: '已占用模拟额度，仍在等回执。不要重试。',
  CONFIRMED: '模拟派发已确认，不扣款。',
  UNKNOWN_TIMEOUT: '结果未知。保留占用，不重试。',
  FAILED: '模拟派发未成功，已释放这笔占用。不重试。',
} as const

export default function MockMaoLab({ api, onExit }: { api: OperatorApi; onExit: () => void }) {
  const [snapshot, setSnapshot] = useState<Display | null>(null)
  const [review, setReview] = useState(false)
  const [awaitingReceipt, setAwaitingReceipt] = useState(false)
  const [busy, setBusy] = useState<Action | null>(null)
  const [fault, setFault] = useState('')
  const [notice, setNotice] = useState('')
  const current = useRef<AbortController | null>(null)
  const ticket = useRef<Ticket | null>(null)
  const confirmAttemptOpen = useRef(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const clearReview = useCallback(() => {
    ticket.current = null
    if (timer.current !== null) clearTimeout(timer.current)
    timer.current = null
    setReview(false)
  }, [])

  const operate = useCallback(async (action: Action) => {
    if (current.current || (confirmAttemptOpen.current && action !== 'state')) return
    let confirmation
    if (action === 'confirm') {
      const approved = ticket.current
      confirmation = approved && mockMaoConfirmation(approved, performance.now())
      if (!confirmation) {
        clearReview()
        setNotice('这份报价已不能确认。请重新审阅新报价。')
        return
      }
      confirmAttemptOpen.current = true
      setAwaitingReceipt(true)
    }
    // No existing quote survives a manual read, attempted confirm, or a new quote.
    clearReview()
    const controller = new AbortController()
    current.current = controller
    setBusy(action)
    setFault('')
    setNotice('')
    const began = performance.now()
    try {
      const response = action === 'state'
        ? await api.get<unknown>(PATH + 'state', controller.signal)
        : await api.post<unknown>(PATH + action, confirmation, controller.signal)
      if (controller.signal.aborted || current.current !== controller) return
      const value = decodeMockMaoLabState(response)
      if (action === 'confirm' && value.receipt === null) throw new Error('missing_simulated_receipt')
      if (confirmAttemptOpen.current && value.receipt !== null) {
        confirmAttemptOpen.current = false
        setAwaitingReceipt(false)
      }
      const { quote: _privateQuote, ...display } = value
      setSnapshot(display)
      // A state refresh may observe another tab's quote but must never adopt it.
      if (action === 'quote') {
        const now = performance.now()
        const staged = stageMockMaoQuote(value, began, now)
        if (staged) {
          ticket.current = staged
          setReview(true)
          timer.current = setTimeout(() => {
            if (ticket.current !== staged) return
            clearReview()
            setNotice('这份报价的本地审阅时间已到。请重新审阅新报价。')
          }, staged.deadline - now)
        } else {
          setNotice('没有可确认的新报价，请先读取当前账本。')
        }
      }
    } catch {
      if (controller.signal.aborted || current.current !== controller) return
      // Previous state is not evidence after a conflicting or ambiguous response.
      setSnapshot(null)
      setFault(action === 'state'
        ? '未能核验本机模拟账本。请重新读取，不显示推测金额。'
        : '未能确认操作结果。不会自动重试，请先重新读取模拟账本。')
    } finally {
      if (current.current === controller) {
        current.current = null
        setBusy(null)
      }
    }
  }, [api, clearReview])

  useEffect(() => {
    setSnapshot(null)
    confirmAttemptOpen.current = false
    setAwaitingReceipt(false)
    void operate('state')
    return () => {
      current.current?.abort()
      current.current = null
      ticket.current = null
      if (timer.current !== null) clearTimeout(timer.current)
      timer.current = null
    }
  }, [operate])

  useEffect(() => {
    const hide = () => {
      current.current?.abort()
      current.current = null
      clearReview()
    }
    const restore = (event: PageTransitionEvent) => { if (event.persisted) onExit() }
    window.addEventListener('pagehide', hide)
    window.addEventListener('pageshow', restore)
    return () => {
      window.removeEventListener('pagehide', hide)
      window.removeEventListener('pageshow', restore)
    }
  }, [clearReview, onExit])

  const phase = snapshot?.phase
  const canQuote = !awaitingReceipt && (phase === 'armed' || phase === 'quoted')
  const reviewing = review ? ticket.current?.quote ?? null : null

  return <main className="workspace-content dashboard mx-auto max-w-5xl" id="main-content">
    <header className="section-header">
      <span className="tag">独立本机演练 · 模拟，不扣款</span>
      <button type="button" className="button secondary compact" onClick={onExit}>退出</button>
    </header>
    <section className="dash-hero" aria-labelledby="mao-heading">
      <div className="hero-content">
        <p className="eyebrow">A / B / C · CNY_MAO</p>
        <h1 id="mao-heading">整毛额度演练</h1>
        <p>合成数据检验结果未知、人工确认和额度拦截。不会发真实弹幕、送真实礼物或扣款；不读取账户余额。</p>
      </div>
    </section>
    <section className="card grid gap-2" aria-labelledby="mao-ledger-heading">
      <div className="section-header">
        <h2 id="mao-ledger-heading">共享模拟账本</h2>
        <button type="button" className="button secondary compact" disabled={busy !== null}
          onClick={() => void operate('state')}>读取账本</button>
      </div>
      {snapshot ? <dl className="grid gap-2 sm:grid-cols-2">
        <div><dt className="muted">每日共享上限</dt><dd><strong>{formatMockMao(snapshot.cap)}</strong></dd></div>
        <div><dt className="muted">当前累计占用</dt><dd><strong>{formatMockMao(snapshot.total)}</strong></dd></div>
      </dl> : <p className="muted">尚未确认账本，不显示金额。</p>}
      {busy !== null && <p role="status" className="notice">
        {busy === 'state' ? '正在读取本地账本。' : '正在等待本机回执，尚未确认。'}
      </p>}
      {fault && <p role="alert" className="notice error">{fault}</p>}
      {awaitingReceipt && busy !== 'confirm' && <p className="notice" role="status">
        B 的确认仍待核验。只可读取账本，本次页面不会重新报价或再次确认。
      </p>}
      {notice && <p role="status" className="notice">{notice}</p>}
    </section>
    <div className="grid gap-3 md:grid-cols-3">
      <section className="card grid content-start gap-2" aria-labelledby="mao-a-heading">
        <p className="eyebrow">A · 未知结果</p>
        <h2 id="mao-a-heading">保留待核对占用</h2>
        {snapshot ? <>
          <p><strong>{formatMockMao(snapshot.aReceipt.virtual_reserved_mao)}</strong></p>
          <p>{statusText[snapshot.aReceipt.status]}</p>
          <p className="muted">这是预置的模拟回执，未启用演练也能查到。没有重试入口。</p>
        </> : <p className="muted">等待账本确认。</p>}
      </section>
      <section className="card grid content-start gap-2" aria-labelledby="mao-b-heading">
        <p className="eyebrow">B · 人工确认</p>
        <h2 id="mao-b-heading">审阅固定模拟报价</h2>
        {snapshot?.receipt
          ? <><p>{statusText[snapshot.receipt.status]}</p>
            <p className="muted">回执占用：{formatMockMao(snapshot.receipt.virtual_reserved_mao)}</p></>
          : <p className="muted">还没有经过核验的 B 回执。</p>}
        {phase === 'unarmed' && !awaitingReceipt && <button type="button" className="button" disabled={busy !== null}
          onClick={() => void operate('arm')}>启用本次演练</button>}
        {canQuote && !reviewing && <button type="button" className="button" disabled={busy !== null}
          onClick={() => void operate('quote')}>审阅 B 的报价</button>}
        {reviewing && <div className="notice grid gap-2" role="group" aria-label="B 的服务器报价">
          <p>固定模拟礼物 × {reviewing.quantity.toString()}；{formatMockMao(reviewing.virtual_amount_mao)}。</p>
          <button type="button" className="button" disabled={busy !== null}
            onClick={() => void operate('confirm')}>确认 B（仅模拟）</button>
        </div>}
      </section>
      <section className="card grid content-start gap-2" aria-labelledby="mao-c-heading">
        <p className="eyebrow">C · 额度校验</p>
        <h2 id="mao-c-heading">验证下一笔是否被挡</h2>
        {snapshot?.capCheck ? <>
          <p><strong>达到共享上限，模拟请求已拒绝。</strong></p>
          <p>请求：{formatMockMao(snapshot.capCheck.amount)}。</p>
          <p>账本：{formatMockMao(snapshot.capCheck.before)} → {formatMockMao(snapshot.capCheck.after)}。</p>
          <p className="muted">没有派发，也没有新增占用。</p>
        </> : phase === 'confirmed' && !awaitingReceipt
          ? <button type="button" className="button" disabled={busy !== null}
            onClick={() => void operate('exercise-cap')}>验证 C 的额度</button>
          : <p className="muted">B 的模拟回执确认后才能验证 C。</p>}
      </section>
    </div>
    <MockMaoChat api={api} />
    <MockManualBatteryNote api={api} />
    <footer className="muted">本次合成账本与报价仅在演练进程内保留。刷新不会沿用旧报价；服务重启开始新一轮。</footer>
  </main>
}
