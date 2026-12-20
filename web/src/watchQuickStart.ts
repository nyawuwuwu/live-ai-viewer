import { ApiError, type OperatorApi } from './api.ts'

export type CompanionMode = 'codex' | 'agy' | 'api'
export const companionModes: [CompanionMode, string][] = [
  ['codex', 'Codex CLI'],
  ['agy', '反重力 CLI'],
  ['api', '自定义 API'],
]
export type QuickStage = 'opening' | 'waiting' | 'launching' | 'held' | 'cancelling'

export const quickStages: Record<QuickStage, string> = {
  opening: '正在启动后台观看…',
  waiting: '等待指定房间的画面或弹幕…',
  launching: '正在启动观众…',
  held: '已暂停自动启动。可手动停止观看，或重试退出。',
  cancelling: '正在取消并停止本次观看…',
}

export class QuickStartError extends Error {}

export const unconfirmedStopHint = '尚未确认旧的后台观看窗口已关闭。请先确认窗口已关闭，再重新启动。';

type WatchApi = Pick<OperatorApi, 'get' | 'post'>

interface WatchSourceState {
  id: string
  source: string
  room: string
  status: string
  room_rejection_reason?: string
  ready: boolean
  exact_room: boolean
}

function timeoutDetail(status: string, rejection: string): string {
  if (status === 'room_unverified') {
    if (rejection === 'room_mismatch' || rejection === 'route_unrecognized') return '（页面已跳转到其他位置）'
    if (rejection === 'metadata_conflict') return '（页面房间信息冲突）'
    return '（未能核实当前房间信息）'
  }
  if (status === 'waiting') return '（已进入页面，但未收到播放器首帧或弹幕）'
  if (status === 'opening') return '（后台浏览器仍在加载页面）'
  if (status === 'stalled') return '（播放器画面中断未恢复）'
  return ''
}

const blockedStatus: Record<string, string> = {
  offline: '后台显示该房间未开播，没有启动观众。',
  verify: '后台需要验证，或已跳转到其他页面。请检查后重试。',
  login: '后台需要登录。请先停止观看，再点「登录 B 站」。',
  denied: '后台拒绝访问。请检查直播间和登录状态。',
  error: '后台采集失败。请检查 Edge 和本机依赖。',
  closed: '后台窗口已关闭，没有启动观众。',
  cleanup_unknown: unconfirmedStopHint,
}

export function watchRoomNumber(value: string): string {
  const raw = value.trim()
  const number = /^[1-9][0-9]{0,18}$/.test(raw)
    ? raw : /^(?:https?:\/\/)?live\.bilibili\.com\/([1-9][0-9]{0,18})\/?(?:[?#].*)?$/i.exec(raw)?.[1]
  return number && BigInt(number) <= 9223372036854775807n ? number : ''
}

function pauseFor(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise(resolve => {
    if (signal.aborted) return resolve()
    const timer = globalThis.setTimeout(finish, ms)
    function finish() {
      globalThis.clearTimeout(timer)
      signal.removeEventListener('abort', finish)
      resolve()
    }
    signal.addEventListener('abort', finish, { once: true })
  })
}

/** Wait for the exact server-owned room, then launch once. Never enable either delivery permission. */
export function beginQuickWatch(
  api: WatchApi,
  { room, kind }: { room: string; kind: CompanionMode },
  onStage: (stage: QuickStage) => void,
  { deadlineMs = 45_000, pollMs = 1_200, onWatchStarted }: {
    deadlineMs?: number; pollMs?: number; onWatchStarted?: (id: string) => void
  } = {},
) {
  const wait = new AbortController()
  const stopRequested = new AbortController()
  let held = false
  let id = ''
  let cancelled = false
  let finished = false
  let timedOut = false
  let stopRequest: Promise<void> | undefined
  let timer: ReturnType<typeof setTimeout> | undefined

  function stopMatchingWatch(): Promise<void> {
    if (!id) return Promise.resolve()
    if (!stopRequest) {
      stopRequest = api.post('/v1/watch/stop', { id }).then(() => {}, error => {
        // The matching session already ended. Do not stop its replacement.
        if (error instanceof ApiError && error.status === 503 && error.code === 'stop_unconfirmed') {
          throw new QuickStartError(unconfirmedStopHint)
        }
        if (!(error instanceof ApiError && error.status === 409 && error.code === 'stale')) {
          throw new QuickStartError('未能确认本次观看是否停止，请检查当前直播状态。')
        }
      })
      void stopRequest.catch(() => {}) // also awaited by done
    }
    return stopRequest
  }

  const done = (async () => {
    let launching = false
    let lastStatus = ''
    let lastRejection = ''
    try {
      if (!room) throw new QuickStartError('请检查 B 站房间号或直播间链接。')
      // Keep the POST response even if cancelled, so we can stop only its returned session.
      const started = await api.post<{id: string}>('/v1/watch/start', {source: 'page', room})
      id = started.id
      if (held || cancelled) return
      onWatchStarted?.(id)
      onStage('waiting')
      timer = globalThis.setTimeout(() => { timedOut = true; wait.abort() }, deadlineMs)
      while (!wait.signal.aborted) {
        const snapshot = await api.get<WatchSourceState>('/v1/watch/state', wait.signal)
        if (wait.signal.aborted) break
        lastStatus = snapshot.status || ''
        lastRejection = snapshot.room_rejection_reason || ''
        if (snapshot.id !== id) throw new QuickStartError('本次观看已结束或被替换，没有启动观众。')
        if (snapshot.room !== room || snapshot.source !== 'page') {
          throw new QuickStartError('观看来源已变化，没有启动观众。')
        }
        if (Object.hasOwn(blockedStatus, snapshot.status)) {
          throw new QuickStartError(blockedStatus[snapshot.status])
        }
        if (snapshot.ready) {
          if (!snapshot.exact_room) {
            throw new QuickStartError('后台未确认是指定房间，没有启动观众。请使用实际房间号重试。')
          }
          break
        }
        await pauseFor(pollMs, wait.signal)
      }
      if (held || cancelled) return
      if (timedOut) {
        throw new QuickStartError(`等待指定房间就绪超时${timeoutDetail(lastStatus, lastRejection)}，没有启动观众。可检查预览或停止观看重试。`)
      }
      globalThis.clearTimeout(timer)
      onStage('launching')
      if (held || cancelled) return
      launching = true
      await api.post('/v1/watch/client', {id, room, kind}, wait.signal)
    } catch (issue) {
      if (held || cancelled) return
      if (timedOut) {
        throw new QuickStartError(`等待指定房间就绪超时${timeoutDetail(lastStatus, lastRejection)}，没有启动观众。可检查预览或停止观看重试。`)
      }
      if (launching && (!(issue instanceof ApiError) || issue.status === 0)) {
        await stopMatchingWatch()
        throw new QuickStartError('无法确认观众是否启动，已停止本次观看。请重试。')
      }
      if (issue instanceof ApiError) {
        if (issue.status === 503 && issue.code === 'stop_unconfirmed') throw new QuickStartError(unconfirmedStopHint)
        if (issue.code === 'model_unavailable') throw new QuickStartError('所选模型未配置或客户端未检测到，没有启动观众。')
        if (issue.code === 'room_unverified') throw new QuickStartError('房间状态已变化，没有启动观众。')
      }
      throw issue
    } finally {
      globalThis.clearTimeout(timer)
      // Keep the original watch and its Stop control while logout is unconfirmed.
      // It cannot resume automatically even if a stale ready response arrives.
      if (held && !cancelled) {
        await new Promise<void>(resolve => stopRequested.signal.addEventListener('abort', () => resolve(), {once:true}))
      }
      finished = true
      if (cancelled) {
        // Without the start acknowledgement we cannot guess which watch to stop.
        if (!id) throw new QuickStartError('已取消自动启动，但未能确认采集是否启动，请检查当前直播状态。')
        await stopMatchingWatch()
      }
    }
  })()

  return {
    done,
    holdForLogout() {
      if (finished || cancelled || held) return
      held = true
      wait.abort()
      onStage('held')
    },
    cancel() {
      if (finished || cancelled) return
      cancelled = true
      wait.abort()
      stopRequested.abort()
      onStage('cancelling')
      // Start stopping immediately, even if the launch POST is still in flight.
      if (id) void stopMatchingWatch()
    },
  }
}
