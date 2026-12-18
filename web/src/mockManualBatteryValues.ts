export type ManualBatteryNote = { battery: null, recorded_at: null }
  | { battery: number, recorded_at: string }

const TIMESTAMP = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$/

export function parseManualBatteryInput(value: string): number | null {
  if (!/^[0-9]{1,16}$/.test(value)) return null
  const number = Number(value)
  return Number.isSafeInteger(number) ? number : null
}

export function readManualBatteryNote(value: unknown): ManualBatteryNote {
  if (value === null || typeof value !== 'object' || Array.isArray(value)
      || Object.keys(value).length !== 2 || !Object.hasOwn(value, 'battery')
      || !Object.hasOwn(value, 'recorded_at')) throw new Error('invalid_manual_battery_note')
  const { battery, recorded_at } = value as Record<string, unknown>
  if (battery === null && recorded_at === null) return { battery, recorded_at }
  if (typeof battery !== 'number' || !Number.isSafeInteger(battery) || battery < 0 || Object.is(battery, -0)
      || typeof recorded_at !== 'string' || !TIMESTAMP.test(recorded_at)) {
    throw new Error('invalid_manual_battery_note')
  }
  const date = new Date(recorded_at)
  if (!Number.isFinite(date.getTime()) || date.toISOString() !== recorded_at) {
    throw new Error('invalid_manual_battery_note')
  }
  return { battery, recorded_at }
}
