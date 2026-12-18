import assert from 'node:assert/strict'
import test from 'node:test'

import { parseManualBatteryInput, readManualBatteryNote } from '../src/mockManualBatteryValues.ts'

const stamp = '2026-12-18T08:15:05.015Z'

test('keeps zero distinct from an empty or invalid human entry, without rounding', () => {
  assert.equal(parseManualBatteryInput('0'), 0)
  assert.equal(parseManualBatteryInput('0000042'), 42)
  assert.equal(parseManualBatteryInput('9007199254740991'), Number.MAX_SAFE_INTEGER)
  for (const value of ['', '9007199254740992', '00000000000000000', '-0', '0.0', '1e2', ' 1', '3\n', '１', '十']) {
    assert.equal(parseManualBatteryInput(value), null)
  }
})

test('allows only a paired server timestamp and strict own battery value', () => {
  assert.deepEqual(readManualBatteryNote({ battery: null, recorded_at: null }), { battery: null, recorded_at: null })
  assert.deepEqual(readManualBatteryNote({ battery: 0, recorded_at: stamp }), { battery: 0, recorded_at: stamp })
  for (const value of [
    null, [], { battery: 0 }, { battery: 0, recorded_at: null }, { battery: -1, recorded_at: stamp },
    { battery: -0, recorded_at: stamp }, { battery: Infinity, recorded_at: stamp },
    { battery: true, recorded_at: stamp }, { battery: '0', recorded_at: stamp },
    { battery: 1.25, recorded_at: stamp }, { battery: 9007199254740992, recorded_at: stamp },
    { battery: null, recorded_at: stamp }, { battery: 0, recorded_at: '2026-02-31T08:15:05.015Z' },
    { battery: 0, recorded_at: stamp, uid: 'synthetic' },
  ]) assert.throws(() => readManualBatteryNote(value), /invalid_manual_battery_note/)
})


test('does not decode official or budget payloads as a manual note', () => {
  for (const value of [
    { balance: 0, recorded_at: stamp }, { battery: 0, recorded_at: stamp, official: false },
    { battery: 0, recorded_at: stamp, cap_mao: '10' },
    { battery: 0, recorded_at: stamp, quote_revision: 'test' },
    { battery: 0, recorded_at: '2026-12-18T08:15:05.015+00:00' },
    { battery: 0, recorded_at: '2026-12-18T08:15:05Z' },
    { battery: 0, recorded_at: '2026-12-18T08:15:05.015Z\n' },
  ]) assert.throws(() => readManualBatteryNote(value), /invalid_manual_battery_note/)
})
