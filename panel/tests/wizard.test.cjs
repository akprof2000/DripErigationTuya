const assert = require('node:assert/strict');
const test = require('node:test');
const { manualLimitsFromAdc, parseAdcRaw } = require('../src/lib/adc.ts');
const { createWizardExchange } = require('../src/lib/wizard.ts');

test('DP123 decodes channels 6–8 from the firmware base64 and SDK hex formats', () => {
  const raw = Buffer.alloc(48);
  const last = [
    { cur: 1648, min: 1000, max: 3980 },
    { cur: 2222, min: 1200, max: 4096 },
    { cur: 4029, min: 1494, max: 4074 },
  ];
  last.forEach(({ cur, min, max }, index) => {
    const offset = (index + 5) * 6;
    raw.writeUInt16BE(cur, offset);
    raw.writeUInt16BE(min, offset + 2);
    raw.writeUInt16BE(max, offset + 4);
  });

  for (const encoding of ['base64', 'hex']) {
    const readings = parseAdcRaw(raw.toString(encoding));
    assert.equal(readings.length, 8);
    assert.deepEqual(readings.slice(5), last);
  }
  assert.deepEqual(parseAdcRaw(raw.subarray(0, 42).toString('base64')), []);
  assert.deepEqual(parseAdcRaw('Z'.repeat(96)), []);
});

test('manual calibration of bed 7 waits for its own confirmation after bed 6', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const previous = JSON.stringify({
    op: 'manual', ch: 6, step: 'done', ok: true, min: 1000, max: 3980, req: 101, seq: 7,
  });
  const command = { op: 'manual', ch: 7, min: 1200, max: 4096 };
  const sent = [];
  const publish = async text => {
    sent.push(JSON.parse(text));
    return true;
  };
  let status = { waiting: false };
  const exchange = createWizardExchange(next => { status = next; });

  exchange.receive(previous);
  assert.equal(status.state, undefined);
  exchange.send(command, previous, publish);
  exchange.receive(previous);
  assert.equal(status.waiting, true);
  assert.equal(status.state, undefined);
  const { req: firstReq, ...sentCommand } = sent[0];
  assert.deepEqual(sentCommand, command);

  t.mock.timers.tick(14_999);
  assert.equal(status.waiting, true);
  t.mock.timers.tick(1);
  assert.equal(status.waiting, false);
  assert.equal(status.error, 'timeout');
  assert.equal(sent.length, 1);

  exchange.send(command, previous, publish);
  assert.notEqual(sent[1].req, firstReq);
  const result = { ...command, step: 'done', ok: true, req: firstReq, seq: 8 };
  exchange.receive(JSON.stringify(result));
  assert.equal(status.waiting, true);
  assert.equal(status.state, undefined);
  result.req = sent[1].req;
  result.seq += 1;
  exchange.receive(JSON.stringify(result));
  assert.deepEqual(status, { waiting: false, error: undefined, state: result });
  t.mock.timers.tick(15_000);
  assert.equal(status.error, undefined);
});

test('bed 5 preloads its own valid bounds from a fresh DP123 sample', () => {
  const raw = Buffer.alloc(48);
  raw.writeUInt16BE(1105, 26);
  raw.writeUInt16BE(2085, 28);
  raw.writeUInt16BE(895, 44);
  raw.writeUInt16BE(3240, 46);
  const readings = parseAdcRaw(raw.toString('base64'));
  assert.deepEqual(manualLimitsFromAdc(readings[4], true), { min: '1105', max: '2085' });
  assert.deepEqual(manualLimitsFromAdc(readings[7], true), { min: '895', max: '3240' });
  const empty = { min: '', max: '' };
  assert.deepEqual(manualLimitsFromAdc(readings[4], false), empty);
  assert.deepEqual(manualLimitsFromAdc({ min: 4097, max: 2085 }, true), empty);
  assert.deepEqual(manualLimitsFromAdc({ min: 1105, max: 1105 }, true), empty);
});

test('bed 5 ignores a delayed bed 8 save and can edit its own result locally', () => {
  const sent = [];
  const publish = async text => {
    sent.push(JSON.parse(text));
    return true;
  };
  const oldPage = createWizardExchange(() => {});
  oldPage.send({ op: 'manual', ch: 8, min: 895, max: 3240 }, undefined, publish);
  oldPage.close(publish);
  const oldResult = JSON.stringify({ ...sent[0], step: 'done', ok: true, seq: 1 });

  let status = { waiting: false };
  const newPage = createWizardExchange(next => { status = next; });
  newPage.receive(oldResult);
  assert.deepEqual(status, { waiting: false });
  const command = { op: 'manual', ch: 5, min: 1105, max: 2120 };
  newPage.send(command, oldResult, publish);
  newPage.receive(oldResult);
  assert.equal(status.waiting, true);
  const result = JSON.stringify({ ...sent[1], step: 'done', ok: true, seq: 2 });
  newPage.receive(result);
  assert.equal(status.state.ch, 5);
  newPage.editManual();
  newPage.receive(result);
  assert.deepEqual(status, { waiting: false, state: undefined, error: undefined });
  newPage.close(publish);

  let reopened = { waiting: false };
  createWizardExchange(next => { reopened = next; }).receive(result);
  assert.deepEqual(reopened, { waiting: false });
  assert.equal(sent.length, 2);
});

test('SDK success values keep the wizard waiting for DP122', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const command = { op: 'manual', ch: 5, min: 1105, max: 2120 };
  const deliveries = [() => undefined, () => true, async () => undefined, async () => true];
  for (const deliver of deliveries) {
    let status;
    const sent = [];
    const exchange = createWizardExchange(next => { status = next; });
    const publish = text => {
      sent.push(JSON.parse(text));
      return deliver();
    };
    exchange.send(command, undefined, publish);
    await Promise.resolve();
    assert.equal(status.waiting, true);
    assert.equal(status.state, undefined);
    exchange.send(command, undefined, publish);
    assert.equal(sent.length, 1);

    t.mock.timers.tick(15_000);
    assert.equal(status.waiting, false);
    assert.equal(status.error, 'timeout');
    const result = { ...sent[0], step: 'done', ok: true, seq: 3 };
    exchange.receive(JSON.stringify(result));
    assert.deepEqual(status, { waiting: false, state: result, error: undefined });
  }
});

test('SDK false and exceptions report send errors', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const errors = [
    () => false,
    () => { throw new Error('SDK not ready'); },
    async () => false,
    async () => { throw new Error('SDK not ready'); },
  ];
  for (const publish of errors) {
    let status;
    const exchange = createWizardExchange(next => { status = next; });
    exchange.send({ op: 'manual', ch: 5, min: 1105, max: 2120 }, undefined, publish);
    await Promise.resolve();
    assert.deepEqual(status, { waiting: false, error: 'send' });
  }
});

test('a synchronous and repeated DP122 reply confirms the command just once', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const statuses = [];
  const exchange = createWizardExchange(next => statuses.push(next));
  let reply;
  exchange.send({ op: 'manual', ch: 5, min: 1105, max: 2120 }, undefined, text => {
    reply = JSON.stringify({ ...JSON.parse(text), step: 'done', ok: true, seq: 1 });
    exchange.receive(reply);
    exchange.receive(reply);
    return undefined;
  });
  exchange.receive(reply);
  t.mock.timers.tick(15_000);
  assert.deepEqual(statuses, [
    { waiting: true, error: undefined },
    { waiting: false, error: undefined, state: JSON.parse(reply) },
  ]);
});

test('calibration start with void SDK waits for wet, then closing sends cancel once', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const cases = [
    () => undefined,
    () => false,
    () => { throw new Error('SDK not ready'); },
    async () => undefined,
    async () => { throw new Error('SDK not ready'); },
  ];
  for (const deliver of cases) {
    let status;
    let start;
    const exchange = createWizardExchange(next => { status = next; });
    exchange.send({ op: 'calib', ch: 1, step: 'start' }, undefined, text => {
      start = JSON.parse(text);
    });
    assert.equal(status.waiting, true);
    t.mock.timers.tick(506);
    exchange.receive(JSON.stringify({ op: 'calib', ch: 1, step: 'wet', req: start.req, seq: 1 }));
    assert.equal(status.waiting, false);
    assert.equal(status.state.step, 'wet');

    const cancelled = [];
    const cancel = text => {
      cancelled.push(JSON.parse(text));
      return deliver();
    };
    exchange.close(cancel);
    exchange.close(cancel);
    assert.equal(cancelled.length, 1);
    const { req, ...cmd } = cancelled[0];
    assert.ok(Number.isInteger(req));
    assert.deepEqual(cmd, { op: 'calib', ch: 1, step: 'cancel' });
  }
});
