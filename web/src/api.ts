type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'

export const OPERATOR_TOKEN_PATTERN = /^[A-Za-z0-9._~-]{32,256}$/
const ROUTE = /^\/v1\/[a-z][a-z0-9-]*(?:\/[a-z][a-z0-9-]*)*$/
const MAX_RESPONSE_BYTES = 3_000_000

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

async function smallJSON(response: Response): Promise<unknown> {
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
  try {
    for (;;) {
      const result = await reader.read()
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

export class OperatorApi {
  #token: string
  readonly #lifecycle = new AbortController()
  readonly #fetch: typeof fetch

  constructor(token: string, transport: typeof fetch = (input, init) => globalThis.fetch(input, init)) {
    if (!OPERATOR_TOKEN_PATTERN.test(token)) throw new ApiError(400, 'invalid_token')
    this.#token = token
    this.#fetch = transport
  }

  close(): void {
    this.#token = ''
    this.#lifecycle.abort()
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
    }, 7000)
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
      if (!response.ok) {
        let code: string | undefined
        try { code = responseCode(await smallJSON(response)) } catch { /* status remains authoritative */ }
        throw new ApiError(response.status, code ?? 'request_failed')
      }
      if (response.status === 204) return undefined as T
      return await smallJSON(response) as T
    } catch (error) {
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
