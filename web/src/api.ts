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
  '/v1/watch/model-catalog/api': 12_000,
  '/v1/watch/model-catalog/codex': 12_000,
  '/v1/watch/model-catalog/agy': 12_000,
  '/v1/watch/stop': 20_000,
  '/v1/watch/emergency-stop': 25_000,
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
  if (error.status === 409) return '当前状态已变化，请刷新后重试。'
  if (error.status === 400 || error.status === 422) return '输入不符合要求，请检查后重试。'
  if (error.code === 'request_cancelled') return '请求已取消。'
  if (error.code === 'request_timeout') return '本地服务响应超时，请重试。'
  if (error.status === 0) return '连不上本地服务，请确认工作台已启动。'
  return '本地服务未完成操作，请稍后重试。'
}

export class OperatorApi {
  #token: string
  #stopUnconfirmed = false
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
    // A rejected request (including a concurrent status poll) does not prove
    // the backend stopped. Keep the session and its controls available to retry.
    if (this.#stopUnconfirmed) {
      void response.body?.cancel().catch(() => undefined)
      throw new ApiError(response.status, 'stop_unconfirmed')
    }
    const listeners = [...this.#authorityListeners]
    this.close()
    void response.body?.cancel().catch(() => undefined)
    for (const listener of listeners) {
      try { listener() } catch { /* ignore stale observer */ }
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

  async #request<T>(method: HttpMethod, path: string, data?: unknown, signal?: AbortSignal): Promise<T> {
    if (!ROUTE.test(path) || path.startsWith('/v1/watch-agent/')) {
      throw new ApiError(400, 'invalid_route')
    }
    if (!this.#token || this.#lifecycle.signal.aborted || signal?.aborted) {
      throw new ApiError(0, 'request_cancelled')
    }
    if (method === 'POST' && path === '/v1/watch/emergency-stop') this.#stopUnconfirmed = true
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

export interface DesktopStatus {
  platform?: string
  safety: {
    paused: boolean
  }
}
