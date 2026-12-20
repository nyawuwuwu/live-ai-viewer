import type { OperatorApi } from './api.ts'

/** Refuse to discard the owner's only controls until the server confirms shutdown. */
export async function stopForLogout(api: Pick<OperatorApi, 'post'>, onStopped: () => void): Promise<boolean> {
  let ack: { stopped?: boolean } | null
  try {
    ack = await api.post('/v1/watch/emergency-stop')
  } catch {
    return false
  }
  if (ack?.stopped !== true) return false
  onStopped()
  return true
}

/** Release both the job and its capture, even when a cancellation callback throws. */
export function releaseWatchHandles(
  quick: { current: { cancel(): void } | null },
  capture: { current: { tab: { stop(): void } } | null },
): void {
  const job = quick.current
  const shared = capture.current
  quick.current = capture.current = null
  try { job?.cancel() } finally { shared?.tab.stop() }
}
