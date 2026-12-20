// Parse only complete strings from visible, unambiguous wallet fields. No network or storage.
const MAX = 2147483647n;

export function parseBatteryBalance(raw) {
  if (typeof raw !== 'string' || raw.length > 80) return null;
  const s = raw.trim();
  const m = /^(?:(?:电池余额|账号余额|可用电池|我的电池|余额|电池)\s*[:：]?\s*)?((?:\d{1,3}(?:,\d{3})+|\d+))(?:\.(\d+))?\s*(万)?\s*(?:电池)?$/u.exec(s);
  if (!m) return null;
  const places = m[3] ? 4 : 0;
  const frac = m[2] ?? '';
  if (/[1-9]/u.test(frac.slice(places))) return null;
  const digits = m[1].replaceAll(',', '') + frac.slice(0, places).padEnd(places, '0');
  const n = BigInt(digits);
  return n <= MAX ? Number(n) : null;
}

export function walletValue(texts) {
  if (!Array.isArray(texts) || texts.length === 0 || texts.length > 12) return null;
  const values = new Set(texts.map(parseBatteryBalance));
  return values.size === 1 && !values.has(null) ? values.values().next().value : null;
}
