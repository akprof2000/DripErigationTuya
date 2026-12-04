import type { Ch, SysInfo } from './dp';

export const MAX_SAMPLE_AGE_MS = 150_000;
export const MAX_CLOCK_LEAD_MS = 10_000;

export function telemetrySampleTime(sys: SysInfo) {
  // Старые прошивки передают время контроллера t, но ещё не передают время замера.
  return sys.sampled_at === undefined && sys.soil_mask === undefined ? sys.t : sys.sampled_at;
}

export function isTelemetryLive(sys: SysInfo, online: boolean | undefined, now: number): boolean {
  if (online === false) return false;
  const sampledAt = telemetrySampleTime(sys);
  if (sampledAt === undefined) return sys.soil_mask === undefined;
  if (typeof sampledAt !== 'number' || !Number.isSafeInteger(sampledAt) || sampledAt <= 0)
    return false;
  const age = now - sampledAt * 1000;
  return age >= -MAX_CLOCK_LEAD_MS && age <= MAX_SAMPLE_AGE_MS;
}

export function soilHumidity(
  ch: Ch,
  humidity: number | undefined,
  sys: SysInfo,
  live: boolean
): number | undefined {
  if (!live || !Number.isFinite(humidity)) return undefined;
  const mask = sys.soil_mask;
  if (mask === undefined) return sys.sampled_at === undefined ? humidity : undefined;
  if (!Number.isInteger(mask) || mask < 0 || mask > 255) return undefined;
  const channelBit = Math.floor(mask / 2 ** (ch - 1)) % 2;
  return channelBit === 1 ? humidity : undefined;
}
