export async function copyText(
  text: string,
  fallback: HTMLTextAreaElement | HTMLInputElement | null,
  canUseFallback?: () => boolean,
): Promise<boolean> {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch { /* user may choose manual copy when native permission is unavailable */ }
  if (!fallback || fallback.value !== text || canUseFallback?.() === false) return false
  fallback.focus()
  fallback.select()
  try {
    return document.execCommand('copy')
  } catch {
    return false
  }
}
