export type WizardState = {
  op: string;
  step?: 'wet' | 'dry' | 'finish' | 'done';
  ch?: number;
  ok?: boolean;
  err?: string;
  wet?: number;
  dry?: number;
  min?: number;
  max?: number;
  found?: number;
  req?: number;
  seq?: number;
};

export type WizardCommand = {
  op: 'calib' | 'search' | 'manual';
  ch?: number;
  step?: 'start' | 'next' | 'finish' | 'cancel';
  from?: WizardState['step'];
  min?: number;
  max?: number;
};

export type WizardStatus = { waiting: boolean; error?: string; state?: WizardState };

type Pending = { req: number; cmd: WizardCommand; previousRaw: string | undefined };
type Publish = (command: string) => boolean | void | Promise<boolean | void>;
const RESPONSE_TIMEOUT_MS = 15_000;
let requestId = Math.floor(Math.random() * 0xffffffff);

function publishCommand(publish: Publish, command: string, onFailure = () => {}) {
  try {
    void Promise.resolve(publish(command)).then(result => {
      if (result === false) onFailure();
    }, onFailure);
  } catch {
    onFailure();
  }
}

function matchesChannel(state: WizardState, cmd: WizardCommand) {
  return state.op === cmd.op && (state.ch === cmd.ch || (state.ch === undefined && !!state.err));
}

function parseState(raw: string | undefined): WizardState | undefined {
  try {
    const state = raw && JSON.parse(raw);
    return state && typeof state.op === 'string' ? state : undefined;
  } catch {
    return undefined;
  }
}

function matchesReply(state: WizardState, raw: string | undefined, request: Pending) {
  if (state.req !== undefined || state.seq !== undefined) return state.req === request.req;

  // Старые прошивки не возвращают req. Принимаем изменение только на ожидаемом канале и шаге.
  const { cmd } = request;
  if (raw === request.previousRaw || !matchesChannel(state, cmd)) return false;
  if (state.err) return state.step === 'done' || state.step === cmd.from;
  if (cmd.step === 'start') return state.step === 'wet';
  if (cmd.step === 'next' && cmd.from === 'wet') return state.step === 'dry';
  if (cmd.step === 'next' && cmd.op === 'calib') return state.step === 'finish';
  if (cmd.op === 'manual' && (state.min !== cmd.min || state.max !== cmd.max)) return false;
  return state.step === 'done';
}

function nextRequestId() {
  // Уникальное значение DP нужно даже для двух подряд команд next.
  requestId = (requestId % 0xffffffff) + 1;
  return requestId;
}

/** Обмен DP 121/122 в пределах одного открытого мастера. */
export function createWizardExchange(onChange: (status: WizardStatus) => void) {
  let status: WizardStatus = { waiting: false };
  let pending: Pending | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let active: WizardCommand | undefined;

  const update = (change: Partial<WizardStatus>) => {
    status = { ...status, ...change };
    onChange(status);
  };

  const stopTimer = () => {
    if (timer !== undefined) clearTimeout(timer);
    timer = undefined;
  };

  return {
    send(cmd: WizardCommand, previousRaw: string | undefined, publish: Publish) {
      if (timer !== undefined) return;
      const request = { req: nextRequestId(), cmd, previousRaw };
      pending = request;
      const fail = (error: string) => {
        if (pending !== request || timer === undefined) return;
        stopTimer();
        update({ waiting: false, error });
      };
      timer = setTimeout(() => fail('timeout'), RESPONSE_TIMEOUT_MS);
      update({ waiting: true, error: undefined });
      publishCommand(publish, JSON.stringify({ ...cmd, req: request.req }), () => fail('send'));
    },

    receive(raw: string | undefined) {
      const reply = parseState(raw);
      if (!pending || !reply || !matchesReply(reply, raw, pending)) return;
      const { cmd } = pending;
      stopTimer();
      pending = undefined;
      if (!matchesChannel(reply, cmd)) {
        active = undefined;
        update({ waiting: false, state: undefined, error: reply.err ?? 'bad_step' });
        return;
      }
      active = reply.step && reply.step !== 'done' ? cmd : undefined;
      update({ waiting: false, state: reply, error: undefined });
    },

    editManual() {
      const { state, waiting } = status;
      if (!waiting && state?.op === 'manual' && state.step === 'done' && state.ok && !state.err)
        update({ state: undefined });
    },

    close(publish: Publish) {
      const cmd = pending?.cmd.step === 'start' ? pending.cmd : active;
      const cancelling = pending?.cmd.step === 'cancel';
      pending = undefined;
      active = undefined;
      stopTimer();
      if (cmd && !cancelling) {
        publishCommand(publish, JSON.stringify({ op: cmd.op, ch: cmd.ch, step: 'cancel', req: nextRequestId() }));
      }
    },
  };
}
