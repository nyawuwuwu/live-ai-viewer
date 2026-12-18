import type { OperatorApi, OperatorNotice, ViewerStatus } from './api'

export type OperatorHealth = 'ready' | 'offline' | 'denied'
type Callbacks = { status(value: ViewerStatus): void, health(value: OperatorHealth): void }

interface FeedClock {
  now(): number
  schedule(operation: () => void, delayMs: number): number
  cancel(id: number): void
}

const browserClock: FeedClock = {
  now: () => performance.now(),
  schedule: (operation, delay) => window.setTimeout(operation, delay),
  cancel: id => window.clearTimeout(id),
}

const LEGACY_POLL_MS = 4000
const MIN_REFRESH_MS = 250
const MIN_HEALTHY_STREAM_MS = 4000
const NORMAL_RECONNECT_MS = 1000
const BACKOFF_BASE_MS = 8000
const BACKOFF_MAX_MS = 32_000

function isStatus(error: unknown, statuses: number[]): boolean {
  return typeof error === 'object' && error !== null && 'status' in error
    && typeof error.status === 'number' && statuses.includes(error.status)
}

function isCode(error: unknown, code: string): boolean {
  return typeof error === 'object' && error !== null && 'code' in error && error.code === code
}

/** Push triggers coalesced reads of the existing authoritative dashboard status endpoint. */
export function startOperatorStatusFeed(
  api: Pick<OperatorApi, 'get' | 'watchEvents'>, callbacks: Callbacks, clock = browserClock,
): { refresh(): void, close(): void } {
  const controller = new AbortController()
  const { signal } = controller
  let poll: number | undefined
  let reconnect: number | undefined
  let refreshTimer: number | undefined
  let lastRefreshStarted = -Infinity
  let refreshPending = false
  let refreshing = false
  let failures = 0

  const stopPolling = () => {
    if (poll !== undefined) clock.cancel(poll)
    poll = undefined
  }
  const close = () => {
    controller.abort()
    stopPolling()
    if (reconnect !== undefined) clock.cancel(reconnect)
    if (refreshTimer !== undefined) clock.cancel(refreshTimer)
    reconnect = refreshTimer = undefined
  }
  const deny = () => {
    close()
    callbacks.health('denied')
  }

  function refresh() {
    if (signal.aborted) return
    refreshPending = true
    if (refreshing || refreshTimer !== undefined) return
    const delay = lastRefreshStarted + MIN_REFRESH_MS - clock.now()
    if (delay > 0) {
      refreshTimer = clock.schedule(() => { refreshTimer = undefined; refresh() }, delay)
    } else void readStatus()
  }

  async function readStatus() {
    refreshPending = false
    refreshing = true
    lastRefreshStarted = clock.now()
    try {
      const value = await api.get<ViewerStatus>('/v1/status', signal)
      if (!signal.aborted) {
        callbacks.status(value)
        callbacks.health('ready')
      }
    } catch (error) {
      if (signal.aborted) return
      if (isStatus(error, [401, 403])) deny()
      else if (isCode(error, 'request_cancelled')) close()
      else callbacks.health('offline')
    } finally {
      refreshing = false
      if (refreshPending) refresh()
    }
  }

  function startPolling() {
    if (signal.aborted || poll !== undefined) return
    poll = clock.schedule(() => {
      poll = undefined
      refresh()
      startPolling()
    }, LEGACY_POLL_MS)
  }

  function scheduleConnection(delay: number) {
    if (signal.aborted || reconnect !== undefined) return
    reconnect = clock.schedule(() => {
      reconnect = undefined
      void connect()
    }, delay)
  }

  async function connect() {
    if (signal.aborted) return
    stopPolling()
    const started = clock.now()
    let snapshot = false
    let normalEnd = false
    try {
      await api.watchEvents((notice: OperatorNotice) => {
        if (signal.aborted) return
        if (notice.kind === 'snapshot') snapshot = true
        if (notice.kind !== 'change'
            || notice.kinds.some(kind => ['binding_changed', 'room_changed', 'safety_changed'].includes(kind))) {
          refresh()
        }
      }, signal)
      normalEnd = true
    } catch (error) {
      if (signal.aborted) return
      if (isCode(error, 'request_cancelled')) {
        close()
        return
      }
      if (isStatus(error, [401, 403])) {
        deny()
        return
      }
      // Old servers return a one-shot payload. Stop attempting push for this login,
      // but preserve the existing read-only refresh. Transient failures retry later.
      if (isStatus(error, [404, 405, 406, 415, 501]) || isCode(error, 'stream_unsupported')) {
        startPolling()
        return
      }
    }
    if (signal.aborted) return
    if (snapshot && clock.now() - started >= MIN_HEALTHY_STREAM_MS) {
      failures = 0
      if (normalEnd) {
        scheduleConnection(NORMAL_RECONNECT_MS)
        return
      }
    }
    startPolling()
    const delay = Math.min(BACKOFF_MAX_MS, BACKOFF_BASE_MS * 2 ** failures)
    failures = Math.min(2, failures + 1)
    scheduleConnection(delay)
  }

  // Defer the first wire read so a teardown before the first browser tick opens no stream.
  scheduleConnection(0)
  return { refresh, close }
}
