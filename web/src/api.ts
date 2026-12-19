type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'

export const OPERATOR_TOKEN_PATTERN = /^[A-Za-z0-9._~-]{32,256}$/
const ROUTE = /^\/v1\/[a-z][a-z0-9-]*(?:\/[a-z][a-z0-9-]*)*$/
const MAX_RESPONSE_BYTES = 3_000_000
// Let the server report its own bounded model/CLI errors before the browser aborts.
const WATCH_TIMEOUT_MS: Record<string, number> = {
  '/v1/watch/sandbox/chat': 55_000,
  '/v1/watch/llm/test': 55_000,
  '/v1/watch/media/test': 25_000,
  '/v1/watch/cli-models': 12_000,
  '/v1/watch/stop': 20_000,
}

export class ApiError extends Error {
  readonly status: number
  readonly code: string

  constructor(status: number, code: string) {
    super(code)
    this.name = 'ApiError'
    this.status = status
    this.code = code
  }
}

async function smallJSON(response: Response, signal: AbortSignal): Promise<unknown> {
  const type = response.headers.get('content-type')?.split(';', 1)[0]?.trim()
  if (type !== 'application/json') throw new ApiError(response.status, 'invalid_response')
  const declared = response.headers.get('content-length')
  if (declared !== null && (!/^\d{1,10}$/.test(declared) || Number(declared) > MAX_RESPONSE_BYTES)) {
    throw new ApiError(response.status, 'invalid_response')
  }
  if (!response.body) throw new ApiError(response.status, 'invalid_response')
  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let body = ''
  let bytes = 0
  const cancel = () => { void reader.cancel().catch(() => undefined) }
  signal.addEventListener('abort', cancel, { once: true })
  try {
    if (signal.aborted) { cancel(); throw new Error('cancelled') }
    for (;;) {
      const result = await reader.read()
      if (signal.aborted) throw new Error('cancelled')
      if (result.done) break
      bytes += result.value.byteLength
      if (bytes > MAX_RESPONSE_BYTES) {
        await reader.cancel()
        throw new ApiError(response.status, 'invalid_response')
      }
      body += decoder.decode(result.value, { stream: true })
    }
    return JSON.parse(body + decoder.decode())
  } catch {
    throw new ApiError(response.status, 'invalid_response')
  } finally {
    signal.removeEventListener('abort', cancel)
    reader.releaseLock()
  }
}

function responseCode(value: unknown): string | undefined {
  if (typeof value !== 'object' || value === null) return undefined
  for (const key of ['error', 'code', 'detail'] as const) {
    const detail = (value as Record<string, unknown>)[key]
    if (typeof detail === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(detail)) return detail
  }
  return undefined
}

export function apiErrorMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return '操作暂未完成，请重试。'
  if (error.status === 401 || error.status === 403) return '令牌无效或当前操作未获授权。'
  if (error.code === 'sensitive_steer_text') return '指令含有控制台令牌，未递交。请写一条不包含密钥的指令。'
  if (error.code === 'agent_rpc_disabled') return '代理接入未启用。请配置独立代理令牌并重启本地服务。'
  if (error.status === 409) return '当前状态已变化，请刷新后重试。'
  if (error.status === 400 || error.status === 422) return '输入不符合要求，请检查后重试。'
  if (error.code === 'request_cancelled') return '请求已取消。'
  if (error.code === 'request_timeout') return '本地服务响应超时，请重试。'
  if (error.status === 0) return '连不上本地服务，请确认控制台已启动。'
  return '本地服务未完成操作，请稍后重试。'
}

const NOTICE_NAMES = ['binding_changed', 'proposal_recorded', 'room_changed', 'safety_changed', 'steer_ready'] as const
type NoticeName = typeof NOTICE_NAMES[number]

export type OperatorNotice =
  | { kind: 'snapshot' | 'heartbeat' }
  | { kind: 'change', kinds: NoticeName[] }

const MAX_SSE_BYTES = 65_536
const MAX_SSE_FRAME = 4096
const MAX_SSE_FRAMES = 96

function exact(value: unknown, keys: string[]): Record<string, unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value)
      || Object.keys(value).length !== keys.length
      || !keys.every(name => Object.hasOwn(value, name))) throw new Error('invalid_event')
  return value as Record<string, unknown>
}

function readNotice(frame: string, hasSnapshot: boolean): OperatorNotice {
  if (frame === ': keepalive' && hasSnapshot) return { kind: 'heartbeat' }
  const [event, payload, extra] = frame.split('\n')
  if (extra !== undefined || !payload?.startsWith('data: ')) throw new Error('invalid_event')
  const data: unknown = JSON.parse(payload.slice(6))
  if (event === 'event: snapshot' && !hasSnapshot) {
    const { status } = exact(data, ['status'])
    const { platform, binding, safety, room, agent_rpc_enabled } =
      exact(status, ['platform', 'binding', 'safety', 'room', 'agent_rpc_enabled'])
    const { bound, joined, invite_pending } = exact(binding, ['bound', 'joined', 'invite_pending'])
    const { paused, execution_mode, platform_writes_enabled } =
      exact(safety, ['paused', 'execution_mode', 'platform_writes_enabled'])
    const { is_live, frame_available, audio_available } =
      exact(room, ['is_live', 'frame_available', 'audio_available'])
    if (platform !== 'mock' || platform_writes_enabled !== false
        || !['proposal_only', 'dry_run'].includes(execution_mode as string)
        || (is_live !== null && typeof is_live !== 'boolean')
        || ![bound, joined, invite_pending, paused, frame_available, audio_available, agent_rpc_enabled]
          .every(value => typeof value === 'boolean')) throw new Error('invalid_event')
    // The push stream is an invalidation signal, never a second status data source.
    return { kind: 'snapshot' }
  }
  if (event === 'event: change' && hasSnapshot) {
    const { kinds } = exact(data, ['kinds'])
    if (!Array.isArray(kinds) || kinds.length < 1 || kinds.length > NOTICE_NAMES.length
        || new Set(kinds).size !== kinds.length
        || !kinds.every(kind => NOTICE_NAMES.includes(kind))) throw new Error('invalid_event')
    return { kind: 'change', kinds: kinds as NoticeName[] }
  }
  throw new Error('invalid_event')
}

async function readOperatorEvents(
  response: Response, signal: AbortSignal, onNotice: (notice: OperatorNotice) => void,
): Promise<void> {
  const type = response.headers.get('content-type')?.split(';', 1)[0]?.trim()
  if (type !== 'text/event-stream' || !response.body) {
    throw new ApiError(response.status, 'stream_unsupported')
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let pending = ''
  let bytes = 0
  let frames = 0
  let hasSnapshot = false
  const cancel = () => { void reader.cancel().catch(() => undefined) }
  signal.addEventListener('abort', cancel, { once: true })
  try {
    if (signal.aborted) return
    for (;;) {
      // Transport errors, unlike an incompatible protocol, may benefit from reconnect.
      const { value, done } = await reader.read()
      if (signal.aborted) return
      try {
        if (done) {
          if (!hasSnapshot || pending + decoder.decode() !== '') throw new Error('invalid_event')
          return
        }
        bytes += value.byteLength
        if (bytes > MAX_SSE_BYTES) throw new Error('invalid_event')
        pending += decoder.decode(value, { stream: true })
        for (;;) {
          const end = pending.indexOf('\n\n')
          if (end < 0) break
          if (++frames > MAX_SSE_FRAMES || end > MAX_SSE_FRAME) throw new Error('invalid_event')
          const notice = readNotice(pending.slice(0, end), hasSnapshot)
          hasSnapshot ||= notice.kind === 'snapshot'
          pending = pending.slice(end + 2)
          onNotice(notice)
          if (signal.aborted) return
        }
        if (pending.length > MAX_SSE_FRAME) throw new Error('invalid_event')
      } catch {
        throw new ApiError(response.status, 'stream_unsupported')
      }
    }
  } finally {
    signal.removeEventListener('abort', cancel)
    cancel()
    reader.releaseLock()
  }
}

export class OperatorApi {
  #token: string
  readonly #lifecycle = new AbortController()
  readonly #fetch: typeof fetch
  readonly #authorityListeners = new Set<() => void>()

  constructor(token: string, transport: typeof fetch = (input, init) => globalThis.fetch(input, init)) {
    if (!OPERATOR_TOKEN_PATTERN.test(token)) throw new ApiError(400, 'invalid_token')
    this.#token = token
    this.#fetch = transport
  }

  close(): void {
    this.#token = ''
    this.#authorityListeners.clear()
    this.#lifecycle.abort()
  }

  onAuthorityLost(listener: () => void): () => void {
    if (!this.#lifecycle.signal.aborted) this.#authorityListeners.add(listener)
    return () => { this.#authorityListeners.delete(listener) }
  }

  #checkAuthority(response: Response): void {
    if (response.status !== 401 && response.status !== 403) return
    const listeners = [...this.#authorityListeners]
    // Clear the operator capability before invoking current-session observers.
    // Subsequent concurrent failures or a user-initiated close cannot re-notify.
    this.close()
    void response.body?.cancel().catch(() => undefined)
    for (const listener of listeners) {
      try { listener() } catch { /* a stale UI observer cannot keep authority alive */ }
    }
    throw new ApiError(response.status, 'authority_lost')
  }

  get<T>(path: string, signal?: AbortSignal): Promise<T> {
    return this.#request<T>('GET', path, undefined, signal)
  }
  post<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
    return this.#request<T>('POST', path, body, signal)
  }
  put<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
    return this.#request<T>('PUT', path, body, signal)
  }
  patch<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
    return this.#request<T>('PATCH', path, body, signal)
  }
  delete<T>(path: string, signal?: AbortSignal): Promise<T> {
    return this.#request<T>('DELETE', path, undefined, signal)
  }

  async watchEvents(onNotice: (notice: OperatorNotice) => void, signal?: AbortSignal): Promise<void> {
    if (!this.#token || this.#lifecycle.signal.aborted || signal?.aborted) {
      throw new ApiError(0, 'request_cancelled')
    }
    if (typeof globalThis.location !== 'undefined'
        && (globalThis.location.protocol !== 'http:'
          || !['127.0.0.1', '[::1]', 'localhost'].includes(globalThis.location.hostname))) {
      throw new ApiError(0, 'stream_unsupported')
    }
    const controller = new AbortController()
    const cancel = () => controller.abort()
    this.#lifecycle.signal.addEventListener('abort', cancel, { once: true })
    signal?.addEventListener('abort', cancel, { once: true })
    let timedOut = false
    const timeout = () => { timedOut = true; cancel() }
    // Expect the first frame promptly; a verified connection cannot outlive the API's 30s window
    // by more than the explicit client allowance.
    const first = globalThis.setTimeout(timeout, 7000)
    const lifetime = globalThis.setTimeout(timeout, 38_000)
    let response: Response | undefined
    try {
      response = await this.#fetch('/v1/events', {
        method: 'GET',
        headers: {
          Authorization: `Bearer ${this.#token}`,
          Accept: 'text/event-stream',
          'X-Live-AI-Viewer-Stream': 'true',
        },
        credentials: 'omit',
        mode: 'same-origin',
        redirect: 'error',
        cache: 'no-store',
        referrerPolicy: 'no-referrer',
        signal: controller.signal,
      })
      if (controller.signal.aborted) throw new ApiError(0, 'request_cancelled')
      this.#checkAuthority(response)
      if (!response.ok) throw new ApiError(response.status, 'stream_request_failed')
      await readOperatorEvents(response, controller.signal, notice => {
        if (notice.kind === 'snapshot') globalThis.clearTimeout(first)
        onNotice(notice)
      })
      if (controller.signal.aborted) throw new ApiError(0, 'request_cancelled')
    } catch (error) {
      if (error instanceof ApiError && error.code === 'authority_lost') throw error
      if (controller.signal.aborted) throw new ApiError(0, timedOut ? 'request_timeout' : 'request_cancelled')
      if (error instanceof ApiError) throw error
      throw new ApiError(0, 'network_unavailable')
    } finally {
      // A rejected non-SSE response is not read or logged.
      if (response?.body && !response.body.locked) void response.body.cancel().catch(() => undefined)
      globalThis.clearTimeout(first)
      globalThis.clearTimeout(lifetime)
      this.#lifecycle.signal.removeEventListener('abort', cancel)
      signal?.removeEventListener('abort', cancel)
    }
  }

  async #request<T>(method: HttpMethod, path: string, data?: unknown, signal?: AbortSignal): Promise<T> {
    if (!ROUTE.test(path) || (path === '/v1/agent-rpc' || path.startsWith('/v1/agent-rpc/'))) throw new ApiError(400, 'invalid_route')
    if (!this.#token || this.#lifecycle.signal.aborted || signal?.aborted) {
      throw new ApiError(0, 'request_cancelled')
    }
    if (path === '/v1/agent/steer' && typeof data === 'object' && data !== null
        && 'text' in data && typeof data.text === 'string' && data.text.includes(this.#token)) {
      throw new ApiError(400, 'sensitive_steer_text')
    }
    const controller = new AbortController()
    const cancel = () => controller.abort()
    this.#lifecycle.signal.addEventListener('abort', cancel, { once: true })
    signal?.addEventListener('abort', cancel, { once: true })
    let timedOut = false
    const timer = globalThis.setTimeout(() => {
      timedOut = true
      controller.abort()
    }, WATCH_TIMEOUT_MS[path] ?? 7000)
    try {
      const headers: Record<string, string> = {
        Accept: 'application/json',
        Authorization: `Bearer ${this.#token}`,
      }
      if (data !== undefined) headers['Content-Type'] = 'application/json'
      const response = await this.#fetch(path, {
        method,
        headers,
        body: data === undefined ? undefined : JSON.stringify(data),
        credentials: 'omit',
        mode: 'same-origin',
        redirect: 'error',
        cache: 'no-store',
        referrerPolicy: 'no-referrer',
        signal: controller.signal,
      })
      if (controller.signal.aborted) {
        void response.body?.cancel().catch(() => undefined)
        throw new ApiError(0, 'request_cancelled')
      }
      this.#checkAuthority(response)
      if (!response.ok) {
        let code: string | undefined
        try { code = responseCode(await smallJSON(response, controller.signal)) } catch { /* status remains authoritative */ }
        throw new ApiError(response.status, code ?? 'request_failed')
      }
      if (response.status === 204) return undefined as T
      const value = await smallJSON(response, controller.signal)
      if (controller.signal.aborted) throw new ApiError(0, 'request_cancelled')
      return value as T
    } catch (error) {
      if (error instanceof ApiError && error.code === 'authority_lost') throw error
      if (controller.signal.aborted) throw new ApiError(0, timedOut ? 'request_timeout' : 'request_cancelled')
      if (error instanceof ApiError) throw error
      throw new ApiError(0, 'network_unavailable')
    } finally {
      globalThis.clearTimeout(timer)
      this.#lifecycle.signal.removeEventListener('abort', cancel)
      signal?.removeEventListener('abort', cancel)
    }
  }
}

export interface EventRow {
  kind: string
  ts: number
  text?: string
  is_live?: boolean
  gift_name?: string
  tier_name?: string
  count?: number
}

export interface ViewerStatus {
  platform: 'mock'
  room_id: string
  agent_rpc_enabled?: boolean
  mock_observer?: unknown
  mock_observer_mode?: unknown
  binding: {
    bound: boolean
    joined: boolean
    invite_pending?: boolean
    lease_remaining_sec: number
    dropped_events: number
  }
  safety: {
    execution_mode: 'proposal_only' | 'dry_run'
    paused: boolean
    platform_writes_enabled: false
  }
  room: {
    platform: 'mock'
    room_id: string
    is_live: boolean | null
    recent: EventRow[]
    frame_available: boolean
    audio_available: boolean
  }
}
