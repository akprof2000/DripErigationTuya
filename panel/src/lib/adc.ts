const BASE64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';

export type ManualLimits = { min: string; max: string };

export function validManualLimits(min: number, max: number) {
  return min !== max && [min, max].every(value => Number.isInteger(value) && value >= 0 && value <= 4096);
}

export function manualLimitsFromAdc(adc: { min: number; max: number } | undefined, fresh: boolean): ManualLimits {
  if (!fresh || !adc || !validManualLimits(adc.min, adc.max)) return { min: '', max: '' };
  return { min: String(adc.min), max: String(adc.max) };
}

/** DP123: 8 × (тек, мин, макс), uint16 big-endian. */
export function parseAdcRaw(raw: string | undefined) {
  if (typeof raw !== 'string') return [];
  const bytes = new Uint8Array(48);
  if (/^[0-9a-f]{96}$/i.test(raw)) {
    for (let i = 0; i < bytes.length; i++) bytes[i] = parseInt(raw.slice(i * 2, i * 2 + 2), 16);
  } else if (/^[A-Za-z0-9+/]{64}$/.test(raw)) {
    for (let i = 0, j = 0; i < raw.length; i += 4, j += 3) {
      const a = BASE64.indexOf(raw[i]);
      const b = BASE64.indexOf(raw[i + 1]);
      const c = BASE64.indexOf(raw[i + 2]);
      const d = BASE64.indexOf(raw[i + 3]);
      bytes[j] = (a << 2) | (b >> 4);
      bytes[j + 1] = ((b & 0x0f) << 4) | (c >> 2);
      bytes[j + 2] = ((c & 0x03) << 6) | d;
    }
  } else {
    return [];
  }

  const read = (at: number) => (bytes[at] << 8) | bytes[at + 1];
  return Array.from({ length: 8 }, (_, index) => {
    const at = index * 6;
    return { cur: read(at), min: read(at + 2), max: read(at + 4) };
  });
}
