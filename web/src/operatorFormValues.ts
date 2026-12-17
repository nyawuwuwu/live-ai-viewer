export function integerValue(raw: string, label: string, min = 0, max = Number.MAX_SAFE_INTEGER): number {
  const value = Number(raw);
  if (!/^\d+$/.test(raw) || !Number.isSafeInteger(value) || value < min || value > max) {
    throw new Error(`${label}必须是 ${min} 至 ${max} 之间的整数。`);
  }
  return value;
}

export function decimalValue(raw: string, label: string, min = 0, max = Infinity, strictMin = false): number {
  const value = Number(raw);
  if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(raw) || !Number.isFinite(value) || value < min
      || (strictMin && value === min) || value > max) {
    const lower = strictMin ? `大于 ${min}` : `不小于 ${min}`;
    throw new Error(`${label}必须是${lower}${Number.isFinite(max) ? `且不大于 ${max}` : ''}的数字。`);
  }
  return value;
}

export function exactUnits(value: number): string {
  return Number.isSafeInteger(value) ? String(value) : '超出浏览器可精确显示的范围';
}

export function utf8Length(value: string): number {
  return new TextEncoder().encode(value).byteLength;
}
