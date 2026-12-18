export const OFFICIAL_READ_ONLY_COMMAND = 'live-ai-viewer run --room-id YOUR_AUTHORIZED_ROOM_ID --confirm-authorized'

function ownObject(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : null
}

// The current owner API can attest local mock scope only. An Agent lease,
// live-looking preview, or an unexpected platform field never attests B站 access.
export function hasLocalMockRoom(value: unknown): boolean {
  const status = ownObject(value)
  if (!status || !Object.hasOwn(status, 'platform') || status.platform !== 'mock'
      || !Object.hasOwn(status, 'room_id') || typeof status.room_id !== 'string' || !status.room_id
      || !Object.hasOwn(status, 'room')) return false
  const room = ownObject(status.room)
  return room !== null && Object.hasOwn(room, 'platform') && room.platform === 'mock'
    && Object.hasOwn(room, 'room_id') && room.room_id === status.room_id
}
