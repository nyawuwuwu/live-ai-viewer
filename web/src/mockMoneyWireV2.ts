// Pure contract probe only; deliberately not imported by the application.
const contractV2 = 'mock-demo-cny-mao-v2'
const decimal = /^(?:0|[1-9][0-9]{0,18})$/u
const opaque = /^[A-Za-z0-9_-]{1,96}$/u
const maxInt64 = '9223372036854775807'

type AmountBasis = { currency: 'CNY'; amount_unit: 'CNY_MAO' }
type Quote = AmountBasis & {
  quote_revision: string
  gift_id: string
  quantity: bigint
  virtual_amount_mao: bigint
}
type Receipt = AmountBasis & {
  execution_id: string
  status: 'PENDING' | 'CONFIRMED' | 'FAILED' | 'UNKNOWN_TIMEOUT'
  virtual_reserved_mao: bigint
}
type MockMoneyStateV2 = AmountBasis & {
  contract_version: typeof contractV2
  quote: Quote | null
  receipt: Receipt | null
}
type MockMoneyConfirmV2 = { contract_version: typeof contractV2; quote_revision: string }

function invalid(): never {
  throw new Error('Invalid mock CNY mao v2 wire data')
}

function record(value: unknown, fields: readonly string[]): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return invalid()
  const keys = Object.keys(value)
  if (keys.length !== fields.length || keys.some((key) => !fields.includes(key))) return invalid()
  return value as Record<string, unknown>
}

function basis(row: Record<string, unknown>): AmountBasis {
  if (row.currency !== 'CNY' || row.amount_unit !== 'CNY_MAO') return invalid()
  return { currency: 'CNY', amount_unit: 'CNY_MAO' }
}

function token(value: unknown): string {
  if (typeof value !== 'string' || !opaque.test(value)) return invalid()
  return value
}

function int64(value: unknown, positive = false): bigint {
  if (typeof value !== 'string' || !decimal.test(value)
      || (value.length === maxInt64.length && value > maxInt64)
      || (positive && value === '0')) return invalid()
  return BigInt(value)
}

function quote(value: unknown): Quote | null {
  if (value === null) return null
  const row = record(value, [
    'currency', 'amount_unit', 'quote_revision', 'gift_id', 'quantity', 'virtual_amount_mao',
  ])
  return {
    ...basis(row),
    quote_revision: token(row.quote_revision),
    gift_id: token(row.gift_id),
    quantity: int64(row.quantity, true),
    virtual_amount_mao: int64(row.virtual_amount_mao, true),
  }
}

function receipt(value: unknown): Receipt | null {
  if (value === null) return null
  const row = record(value, ['currency', 'amount_unit', 'execution_id', 'status', 'virtual_reserved_mao'])
  const status = row.status
  if (status !== 'PENDING' && status !== 'CONFIRMED' && status !== 'FAILED'
      && status !== 'UNKNOWN_TIMEOUT') return invalid()
  const reserved = int64(row.virtual_reserved_mao)
  if (status === 'FAILED' && reserved !== 0n) return invalid()
  return {
    ...basis(row),
    execution_id: token(row.execution_id),
    status,
    virtual_reserved_mao: reserved,
  }
}

export function decodeMockMoneyStateV2(value: unknown): MockMoneyStateV2 {
  const row = record(value, ['contract_version', 'currency', 'amount_unit', 'quote', 'receipt'])
  if (row.contract_version !== contractV2) return invalid()
  return { contract_version: contractV2, ...basis(row), quote: quote(row.quote), receipt: receipt(row.receipt) }
}

export function decodeMockMoneyConfirmV2(value: unknown): MockMoneyConfirmV2 {
  const row = record(value, ['contract_version', 'quote_revision'])
  if (row.contract_version !== contractV2) return invalid()
  return { contract_version: contractV2, quote_revision: token(row.quote_revision) }
}

export function formatMockMao(value: bigint): string {
  if (typeof value !== 'bigint' || value < 0n || value > BigInt(maxInt64)) return invalid()
  return value.toString() + ' 模拟毛（不扣款）'
}
