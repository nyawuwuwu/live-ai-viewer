// Only integration-template writes use this one slot. It outlives the Integrations
// panel across navigation, but not a new document or a different browser tab.
let copying = false
const listeners = new Set<() => void>()

export function integrationCopyPending(): boolean {
  return copying
}

export function subscribeIntegrationCopy(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function startIntegrationCopy(write: () => Promise<boolean>): Promise<boolean> | undefined {
  if (copying) return
  copying = true
  return (async () => {
    try {
      listeners.forEach(listener => listener())
      return await write()
    } finally {
      // A timeout would not prevent the old native write from completing late.
      copying = false
      listeners.forEach(listener => listener())
    }
  })()
}
