export const MOCK_CHAT_ROUTE = '/v1/mock-mao-lab/chat-receipt'
const VERSION = 'mock-demo-chat-v1'
const INTERVAL = 60
const AUTHOR = '小橘'
const TEXT = '这是一条模拟弹幕。'
const REVISION = /^[0-9a-f]{48}$/
const RECEIPT_ID = /^[0-9a-f]{32}$/

type Receipt = Readonly<{ simulationId: string; author: typeof AUTHOR; text: typeof TEXT }>
export type MockMaoChatState =
  | Readonly<{ phase: 'ready'; revision: string; waitSec: 0; receipt: Receipt | null }>
  | Readonly<{ phase: 'cooldown'; revision: null; waitSec: number; receipt: Receipt }>
  | Readonly<{ phase: 'pending' | 'unknown' | 'failed'; revision: null; waitSec: 0; receipt: null }>
export type MockMaoChatAttempt = Readonly<{ revision: string; previousReceiptId: string | null }>

function invalid(): never {
  throw new Error('invalid_mock_chat_state')
}

function record(value: unknown, keys: string[]): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)
      || Object.keys(value).length !== keys.length || !keys.every(key => Object.hasOwn(value, key))) invalid()
  return value as Record<string, unknown>
}

function isOpaque(value: unknown, pattern: RegExp): value is string {
  return typeof value === 'string' && pattern.test(value)
}

function decodeReceipt(value: unknown): Receipt | null {
  if (value === null) return null
  const item = record(value, ['simulation_id', 'author', 'text', 'status', 'simulated'])
  if (!isOpaque(item.simulation_id, RECEIPT_ID) || item.author !== AUTHOR || item.text !== TEXT
      || item.status !== 'CONFIRMED' || item.simulated !== true) invalid()
  return { simulationId: item.simulation_id, author: AUTHOR, text: TEXT }
}

export function decodeMockMaoChatState(value: unknown): MockMaoChatState {
  const item = record(value, ['contract_version', 'simulated', 'phase', 'run_revision',
    'min_message_interval_sec', 'retry_after_sec', 'receipt'])
  if (item.contract_version !== VERSION || item.simulated !== true || item.min_message_interval_sec !== INTERVAL) invalid()
  const receipt = decodeReceipt(item.receipt)
  const waitSec = item.retry_after_sec
  if (typeof waitSec !== 'number' || !Number.isInteger(waitSec) || Object.is(waitSec, -0)
      || waitSec < 0 || waitSec > INTERVAL) invalid()
  if (item.phase === 'ready' && isOpaque(item.run_revision, REVISION) && waitSec === 0) {
    return { phase: 'ready', revision: item.run_revision, waitSec, receipt }
  }
  if (item.run_revision !== null) invalid()
  if (item.phase === 'cooldown' && waitSec > 0 && receipt) {
    return { phase: 'cooldown', revision: null, waitSec, receipt }
  }
  if ((item.phase === 'pending' || item.phase === 'unknown' || item.phase === 'failed')
      && waitSec === 0 && receipt === null) {
    return { phase: item.phase, revision: null, waitSec, receipt }
  }
  return invalid()
}

export function mockMaoChatAttempt(
  state: MockMaoChatState | null, previous: MockMaoChatAttempt | null,
): MockMaoChatAttempt | null {
  if (state?.phase !== 'ready') return null
  // An apparently ready old revision, or a changed revision without evidence of a
  // completed new run, cannot make an attempted write eligible to repeat on this page.
  if (previous && (previous.revision === state.revision || !state.receipt
      || previous.previousReceiptId === state.receipt.simulationId)) return null
  return { revision: state.revision, previousReceiptId: state.receipt?.simulationId ?? null }
}

export function mockMaoChatBody(attempt: MockMaoChatAttempt) {
  return { contract_version: VERSION, run_revision: attempt.revision, simulated: true } as const
}
