import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { decodeMockMoneyStateV2, decodeMockMoneyConfirmV2, formatMockMao } from '../src/mockMoneyWireV2.ts'

const fixtures = JSON.parse(readFileSync(
  new URL('../../tests/fixtures/mock-money-wire-v2.json', import.meta.url), 'utf8',
))

for (const example of fixtures.state_cases) {
  test('shared state: ' + example.name, () => {
    const intake = () => decodeMockMoneyStateV2(example.input)
    if (!example.accept) {
      assert.throws(intake, /Invalid mock/)
      return
    }
    const state = intake()
    if (state.quote !== null) {
      assert.equal(typeof state.quote.quantity, 'bigint')
      assert.equal(typeof state.quote.virtual_amount_mao, 'bigint')
      assert.equal(formatMockMao(state.quote.virtual_amount_mao), example.labels.quote)
    } else {
      assert.equal(example.labels.quote, null)
    }
    if (state.receipt !== null) {
      assert.equal(typeof state.receipt.virtual_reserved_mao, 'bigint')
      assert.equal(formatMockMao(state.receipt.virtual_reserved_mao), example.labels.receipt)
    } else {
      assert.equal(example.labels.receipt, null)
    }
    const canonical = JSON.parse(JSON.stringify(state, (_, v) => typeof v === 'bigint' ? v.toString() : v))
    assert.deepEqual(canonical, example.input)
  })
}

for (const example of fixtures.confirm_cases) {
  test('shared confirmation: ' + example.name, () => {
    const lookups: string[] = []
    function intake() {
      const parsed = decodeMockMoneyConfirmV2(example.input)
      // Test-only tripwire, not an actual quote or confirmation lookup.
      lookups.push(parsed.quote_revision)
      return parsed
    }
    if (example.revision === null) {
      assert.throws(intake, /Invalid mock/)
      assert.deepEqual(lookups, [])
      return
    }
    assert.deepEqual(intake(), example.input)
    assert.deepEqual(lookups, [example.revision])
  })
}

test('formatter refuses untyped, negative or overflowed data instead of showing zero', () => {
  for (const invalid of [undefined, null, 0, '0', -1n, 9223372036854775808n]) {
    assert.throws(() => formatMockMao(invalid as bigint), /Invalid mock/)
  }
  assert.equal(formatMockMao(0n), '0 模拟毛（不扣款）')
})
