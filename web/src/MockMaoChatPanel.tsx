import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { OperatorApi } from './api'
import MockMaoAutoChatControls from './MockMaoAutoChatControls'
import { useMockMaoAutoChat } from './useMockMaoAutoChat'
import { decodeMockMaoChatState, MOCK_CHAT_ROUTE, mockMaoChatAttempt, mockMaoChatBody,
  type MockMaoChatAttempt, type MockMaoChatState } from './mockMaoChat'

type Operation = 'read' | 'run'

export default function MockMaoChat({ api }: { api: OperatorApi }) {
  const title = useId()
  const [state, setState] = useState<MockMaoChatState | null>(null)
  const [busy, setBusy] = useState<Operation | null>(null)
  const [fault, setFault] = useState('')
  const active = useRef<AbortController | null>(null)
  const lastAttempt = useRef<MockMaoChatAttempt | null>(null)
  const laneGeneration = useRef(0)
  const autoReceiptRead = useRef(false)
  const manualBusy = useCallback(() => active.current !== null, [])
  const laneChanged = useCallback(() => {
    laneGeneration.current++
    setState(null)
  }, [])
  const auto = useMockMaoAutoChat(api, manualBusy, laneChanged)
  const { blocksManual } = auto

  const operate = useCallback(async (action: Operation, shown?: MockMaoChatState | null) => {
    if (active.current || (action === 'run' && blocksManual())) return
    const generation = laneGeneration.current
    let body
    if (action === 'run') {
      const attempt = mockMaoChatAttempt(shown ?? null, lastAttempt.current)
      if (!attempt) return
      lastAttempt.current = attempt
      body = mockMaoChatBody(attempt)
      // Hide a previous round as soon as a new round starts. Only the service
      // can attest the receipt, even if this consumer loses the POST response.
      setState(null)
    }
    const controller = new AbortController()
    active.current = controller
    setBusy(action)
    setFault('')
    try {
      const response = action === 'read'
        ? await api.get<unknown>(MOCK_CHAT_ROUTE, controller.signal)
        : await api.post<unknown>(MOCK_CHAT_ROUTE, body, controller.signal)
      if (controller.signal.aborted || active.current !== controller || generation !== laneGeneration.current) return
      const value = decodeMockMaoChatState(response)
      if (action === 'run' && (value.phase === 'ready'
          || (value.receipt && value.receipt.simulationId === lastAttempt.current?.previousReceiptId))) {
        throw new Error('unexpected_mock_chat_run_result')
      }
      setState(value)
    } catch {
      if (controller.signal.aborted || active.current !== controller || generation !== laneGeneration.current) return
      setState(null)
      setFault(action === 'run'
        ? '未能确认本次模拟结果。只可读取回执，不会自动重试。'
        : '暂时无法读取模拟回执，不显示未核验结果。')
    } finally {
      if (active.current === controller) {
        active.current = null
        setBusy(null)
      }
    }
  }, [api, blocksManual])

  useEffect(() => {
    setState(null)
    setBusy(null)
    setFault('')
    lastAttempt.current = null
    autoReceiptRead.current = false
    void operate('read')
    const cancel = () => {
      active.current?.abort()
      active.current = null
    }
    const hide = () => {
      cancel()
      setState(null)
      setBusy(null)
      setFault('')
    }
    window.addEventListener('pagehide', hide)
    return () => {
      window.removeEventListener('pagehide', hide)
      cancel()
      lastAttempt.current = null
    }
  }, [operate])

  useEffect(() => {
    if (auto.state?.phase !== 'completed' || auto.state.counts.confirmed !== 1
        || auto.pending !== null || busy !== null || active.current || autoReceiptRead.current) return
    // The auto run has an aggregate confirmation; the separate shared lane
    // only attests its latest receipt, not which run produced it.
    autoReceiptRead.current = true
    void operate('read')
  }, [auto.state, auto.pending, busy, operate])

  const next = blocksManual() ? null : mockMaoChatAttempt(state, lastAttempt.current)
  const stalePreviousReceipt = state?.receipt !== null && lastAttempt.current?.previousReceiptId != null
    && state?.receipt?.simulationId === lastAttempt.current.previousReceiptId
  const receipt = busy === null && !stalePreviousReceipt ? state?.receipt : null
  return <section className="card grid gap-2" aria-labelledby={title}>
    <div className="section-header">
      <h2 id={title}>模拟弹幕（小橘）</h2>
      <span className="tag">本机合成</span>
    </div>
    <MockMaoAutoChatControls auto={auto} manualBusy={busy !== null} />
    <h3>共享模拟弹幕回执</h3>
    <p className="muted">手动按钮只运行固定样例，不调用 FakeLLM。手动和自动演练共用一个模拟通道，都不会向真实直播间发送，也不影响礼物、额度或电池手记。</p>
    {receipt && <div className="notice grid gap-2" role="group" aria-label="本机模拟回执">
      <p><strong>模拟回执已确认，未向平台发送。</strong></p>
      {state?.phase === 'ready' && <p className="muted">上一轮本机合成样例：</p>}
      <p><strong>{receipt.author}</strong>：{receipt.text}</p>
    </div>}
    {busy && <p className="notice" role="status">{busy === 'run' ? '正在等待本机模拟回执，尚未确认。' : '正在读取本机模拟回执。'}</p>}
    {fault && <p className="notice error" role="alert">{fault}</p>}
    {busy === null && state?.phase === 'pending' && <p className="notice" role="status">本机结果仍在等待，只可读取回执。</p>}
    {busy === null && state?.phase === 'unknown' && <p className="notice" role="status">本机结果未知，不会重试。</p>}
    {busy === null && state?.phase === 'failed' && <p className="notice" role="status">本次模拟未成功，不会重试。</p>}
    {busy === null && state?.phase === 'cooldown' && <p className="muted">
      规则间隔 60 秒。这次读取时还需等待 {state.waitSec} 秒；到时请手动读取，不会自动再运行。
    </p>}
    {busy === null && state?.phase === 'ready' && !next && !blocksManual() && <p className="notice" role="status">还不能核验下一轮，只可读取回执，不重试上一轮。</p>}
    {blocksManual() && <p className="muted">当前只可读取共享模拟回执，不能同时运行手动样例。</p>}
    <div className="actions">
      {next && <button type="button" className="button" disabled={busy !== null}
        onClick={() => void operate('run', state)}>运行一次模拟弹幕</button>}
      <button type="button" className="button secondary" disabled={busy !== null}
        onClick={() => void operate('read')}>读取弹幕回执</button>
    </div>
  </section>
}
