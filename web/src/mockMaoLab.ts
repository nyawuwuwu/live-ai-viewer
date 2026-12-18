import { decodeMockMoneyConfirmV2, decodeMockMoneyStateV2 } from './mockMoneyWireV2.ts'

const VERSION = 'mock-demo-cny-mao-v2'
const PHASES = ['unarmed', 'armed', 'quoted', 'pending', 'confirmed', 'cap_denied', 'unknown', 'failed'] as const
type Phase = typeof PHASES[number]
type WireState = ReturnType<typeof decodeMockMoneyStateV2>
type Receipt = NonNullable<WireState['receipt']>
type Quote = NonNullable<WireState['quote']>
type CapCheck = { amount: bigint, before: bigint, after: bigint }

export type MockMaoLabMarker = { mock_mao_lab: true }
export type MockMaoLabState = {
  phase: Phase
  cap: bigint
  total: bigint
  aReceipt: Receipt
  quote: Quote | null
  receipt: Receipt | null
  capCheck: CapCheck | null
}

function invalid(): never {
  throw new Error('invalid_mock_mao_lab_response')
}

function exact(value: unknown, fields: readonly string[]): Record<string, unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value)
      || Object.keys(value).length !== fields.length
      || !fields.every(key => Object.hasOwn(value, key))) return invalid()
  return value as Record<string, unknown>
}

// Only the exact positive mode marker from authenticated /v1/status opts in.
export function isMockMaoLabLogin(value: unknown): value is MockMaoLabMarker {
  if (value === null || typeof value !== 'object' || !Object.hasOwn(value, 'mock_mao_lab')) return false
  if (exact(value, ['mock_mao_lab']).mock_mao_lab !== true) return invalid()
  return true
}

export function decodeMockMaoLabState(value: unknown): MockMaoLabState {
  const row = exact(value, [
    'contract_version', 'currency', 'amount_unit', 'simulated', 'phase', 'cap_mao', 'reserved_total_mao',
    'a_receipt', 'quote', 'receipt', 'cap_check',
  ])
  const phase = PHASES.find(item => item === row.phase)
  if (row.simulated !== true || !phase || row.cap_mao !== '10'
      || (row.reserved_total_mao !== '8' && row.reserved_total_mao !== '10')) return invalid()
  const basis = { contract_version: row.contract_version, currency: row.currency, amount_unit: row.amount_unit }
  const { quote, receipt } = decodeMockMoneyStateV2({ ...basis, quote: row.quote, receipt: row.receipt })
  const { receipt: aReceipt } = decodeMockMoneyStateV2({ ...basis, quote: null, receipt: row.a_receipt })
  if (!aReceipt || aReceipt.status !== 'UNKNOWN_TIMEOUT' || aReceipt.virtual_reserved_mao !== 8n
      || (phase === 'quoted') !== (quote !== null)
      || (quote && (quote.gift_id !== 'paper-two' || quote.quantity !== 1n || quote.virtual_amount_mao !== 2n))
      || (receipt && receipt.execution_id === aReceipt.execution_id)) return invalid()

  const expected = phase === 'pending' ? 'PENDING' : phase === 'unknown' ? 'UNKNOWN_TIMEOUT'
    : phase === 'failed' ? 'FAILED' : phase === 'confirmed' || phase === 'cap_denied' ? 'CONFIRMED'
      : null
  if (expected === null ? receipt !== null
    : (!receipt || receipt.status !== expected
      || receipt.virtual_reserved_mao !== (phase === 'failed' ? 0n : 2n))) return invalid()
  const total = BigInt(row.reserved_total_mao)
  if (total !== aReceipt.virtual_reserved_mao + (receipt === null ? 0n : receipt.virtual_reserved_mao)) return invalid()
  let capCheck: CapCheck | null = null
  if (phase === 'cap_denied') {
    const check = exact(row.cap_check, ['status', 'reason', 'amount_mao', 'before_mao', 'after_mao'])
    if (check.status !== 'BLOCKED' || check.reason !== 'mock_daily_gift_limit'
        || check.amount_mao !== '1' || check.before_mao !== '10' || check.after_mao !== '10') return invalid()
    capCheck = { amount: BigInt(check.amount_mao), before: BigInt(check.before_mao), after: BigInt(check.after_mao) }
  } else if (row.cap_check !== null) return invalid()
  return { phase, cap: BigInt(row.cap_mao), total, aReceipt, quote, receipt, capCheck }
}

type Ticket = { quote: Quote, deadline: number }

// The server is the authority. The local window is deliberately shorter than
// its 20-second quote TTL and starts before the quote was sent.
const REVIEW_MS = 18_000

export function stageMockMaoQuote(state: MockMaoLabState, began: number, now: number): Ticket | null {
  if (!Number.isFinite(began) || !Number.isFinite(now) || now < began
      || now >= began + REVIEW_MS || state.phase !== 'quoted' || !state.quote) return null
  return { quote: state.quote, deadline: began + REVIEW_MS }
}

export function mockMaoConfirmation(ticket: Ticket, now: number) {
  if (!Number.isFinite(now) || now < ticket.deadline - REVIEW_MS || now >= ticket.deadline) return null
  return decodeMockMoneyConfirmV2({ contract_version: VERSION, quote_revision: ticket.quote.quote_revision })
}
