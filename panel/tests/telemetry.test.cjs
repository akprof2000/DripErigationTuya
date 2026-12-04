const assert = require('node:assert/strict');
const test = require('node:test');
const { isTelemetryLive, soilHumidity, telemetrySampleTime } = require('../src/lib/telemetry.ts');

const sampledAt = 1_800_000_000;
const now = sampledAt * 1000;

test('accepts legacy telemetry but suppresses unavailable and out-of-date readings', () => {
  assert.equal(isTelemetryLive({}, true, now), true);
  assert.equal(isTelemetryLive({}, false, now), false);
  assert.equal(isTelemetryLive({ soil_mask: 255 }, true, now), false);
  assert.equal(isTelemetryLive({ sampled_at: null, soil_mask: 255 }, true, now), false);
  assert.equal(isTelemetryLive({ sampled_at: 0 }, true, now), false);
  assert.equal(isTelemetryLive({ sampled_at: String(sampledAt) }, true, now), false);
  assert.equal(isTelemetryLive({ sampled_at: sampledAt, soil_mask: 0 }, true, now), true);
  assert.equal(isTelemetryLive({ sampled_at: sampledAt }, false, now), false);
  assert.equal(isTelemetryLive({ sampled_at: sampledAt }, true, now + 150_000), true);
  assert.equal(isTelemetryLive({ sampled_at: sampledAt }, true, now + 150_001), false);
  assert.equal(isTelemetryLive({ sampled_at: sampledAt }, true, now - 10_000), true);
  assert.equal(isTelemetryLive({ sampled_at: sampledAt }, true, now - 10_001), false);
});

test('distinguishes measured zero from absent or invalid soil readings', () => {
  const partialReport = { sampled_at: sampledAt, soil_mask: 129 };
  assert.equal(soilHumidity(1, 0, {}, true), 0);
  assert.equal(soilHumidity(1, undefined, {}, true), undefined);
  assert.equal(soilHumidity(1, 48, { sampled_at: sampledAt }, true), undefined);
  assert.equal(soilHumidity(1, 0, partialReport, true), 0);
  assert.equal(soilHumidity(8, 48, partialReport, true), 48);
  assert.equal(soilHumidity(2, 48, partialReport, true), undefined);
  assert.equal(soilHumidity(1, 48, { sampled_at: sampledAt, soil_mask: 0 }, true), undefined);
  assert.equal(soilHumidity(1, 48, { sampled_at: sampledAt, soil_mask: 257 }, true), undefined);
  assert.equal(soilHumidity(1, 48, partialReport, false), undefined);
});

test('a retained sys_info report expires on both current and legacy firmware', () => {
  const legacy = { t: sampledAt };
  const modern = { t: sampledAt + 90, sampled_at: sampledAt, soil_mask: 255 };
  for (const report of [legacy, modern]) {
    assert.equal(telemetrySampleTime(report), sampledAt);
    assert.equal(isTelemetryLive(report, true, now + 150_000), true);
    assert.equal(isTelemetryLive(report, true, now + 150_001), false);
  }
  assert.equal(isTelemetryLive({ t: sampledAt, soil_mask: 255 }, true, now), false);
  assert.equal(isTelemetryLive({ t: sampledAt, sampled_at: null }, true, now), false);
});
