import { useCallback, useEffect, useRef, useState } from 'react'
import type { OperatorApi } from './api'
import { AUTO_CHAT_PATH, autoChatStartBody, autoChatTerminal, decodeAutoChatState, type AutoChatState } from './mockMaoAutoChat'

// Reads report a real server snapshot. They never advance its virtual clock.
const READ_INTERVAL_MS = 400
const ACTIVE_READ_LIMIT = 12

type Action = 'start' | 'stop'

export function useMockMaoAutoChat(api: OperatorApi, manualBusy: () => boolean, laneChanged: () => void) {
  const [state, setState] = useState<AutoChatState | null>(null)
  const [pending, setPending] = useState<Action | null>(null)
  const [reading, setReading] = useState(false)
  const [fault, setFault] = useState('')
  const snapshot = useRef<AutoChatState | null>(null)
  const scope = useRef({ epoch: 0, attempted: false, stopAttempted: false, open: false })
  const request = useRef<{ read?: AbortController; start?: AbortController; stop?: AbortController }>({})

  const publish = useCallback((value: AutoChatState | null) => {
    const previous = snapshot.current
    snapshot.current = value
    setState(value)
    if (value && value.phase !== 'ready' && previous?.phase !== value.phase) laneChanged()
  }, [laneChanged])

  const read = useCallback(async (silent = false) => {
    const control = scope.current
    if (!control.open || request.current.read || request.current.stop) return
    const epoch = control.epoch
    const controller = new AbortController()
    request.current.read = controller
    if (!silent) {
      setReading(true)
      setFault('')
    }
    try {
      const raw = await api.get<unknown>(AUTO_CHAT_PATH, controller.signal)
      if (controller.signal.aborted || !control.open || control.epoch !== epoch) return
      publish(decodeAutoChatState(raw))
      setFault('')
    } catch {
      if (controller.signal.aborted || !control.open || control.epoch !== epoch) return
      if (!silent) {
        publish(null)
        setFault('暂时无法读取监听状态。不会显示未经确认的回执。')
      }
    } finally {
      if (request.current.read === controller) {
        request.current.read = undefined
        if (!silent) setReading(false)
      }
    }
  }, [api, publish])

  const cancelRead = useCallback(() => {
    request.current.read?.abort()
    request.current.read = undefined
    setReading(false)
  }, [])

  const run = useCallback(async (action: Action) => {
    const control = scope.current
    if (!control.open || request.current.stop) return
    const body = action === 'start' ? autoChatStartBody(snapshot.current, control.attempted) : undefined
    if (action === 'start') {
      if (!body || request.current.start || manualBusy()) return
      control.attempted = true
    } else {
      if (control.stopAttempted || snapshot.current?.phase !== 'running') return
      control.stopAttempted = true
    }
    const epoch = ++control.epoch
    cancelRead()
    const controller = new AbortController()
    request.current[action] = controller
    setPending(action)
    setFault('')
    publish(null)
    laneChanged()
    try {
      const raw = await api.post<unknown>(AUTO_CHAT_PATH + '/' + action, body, controller.signal)
      if (controller.signal.aborted || !control.open || control.epoch !== epoch) return
      const value = decodeAutoChatState(raw)
      if (!autoChatTerminal(value.phase)) throw new Error('unconfirmed_auto_chat_control')
      cancelRead()
      publish(value)
    } catch {
      if (controller.signal.aborted || !control.open || control.epoch !== epoch) return
      cancelRead()
      publish(null)
      setFault(action === 'stop'
        ? '未能确认停止结果。只可读取状态，不会自动重试。'
        : '未能确认本次监听结果。请读取状态，不会重复启动。')
    } finally {
      if (request.current[action] === controller) request.current[action] = undefined
      if (control.open && control.epoch === epoch) {
        if (action === 'stop') {
          // Keep the held Start alive while Stop is in flight, then drop it.
          // On an uncertain stop this is also a second best-effort revocation.
          request.current.start?.abort()
          request.current.start = undefined
        }
        setPending(null)
      }
    }
  }, [api, cancelRead, laneChanged, manualBusy, publish])

  useEffect(() => {
    const control = scope.current
    control.epoch++
    control.open = true
    control.attempted = false
    control.stopAttempted = false
    publish(null)
    setPending(null)
    setReading(false)
    setFault('')
    void read()
    const close = () => {
      control.open = false
      control.epoch++
      for (const controller of Object.values(request.current)) controller?.abort()
      request.current = {}
      snapshot.current = null
    }
    const hide = () => {
      close()
      setState(null)
      setPending(null)
      setReading(false)
      setFault('')
    }
    window.addEventListener('pagehide', hide)
    return () => {
      window.removeEventListener('pagehide', hide)
      close()
    }
  }, [publish, read])

  useEffect(() => {
    if (pending !== 'start') return
    let remaining = ACTIVE_READ_LIMIT
    const timer = window.setInterval(() => {
      if (remaining-- <= 0) window.clearInterval(timer)
      else if (scope.current.open && request.current.start) void read(true)
    }, READ_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [pending, read])

  const blocksManual = useCallback(() => {
    const phase = snapshot.current?.phase
    return !scope.current.open || Boolean(request.current.start || request.current.stop)
      || phase === 'running' || phase === 'unknown'
      || (scope.current.attempted && (!phase || phase === 'ready'))
  }, [])

  return { state, pending, reading, fault, run, read, blocksManual,
    canStart: autoChatStartBody(state, scope.current.attempted) !== null && !pending,
    canStop: state?.phase === 'running' && pending !== 'stop' && !scope.current.stopAttempted }
}
