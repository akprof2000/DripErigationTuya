// Мастер: калибровка датчика (calib), поиск датчика (search), ручной ввод мин/макс (manual).
// Протокол: команда JSON в DP wizard, ответ JSON в DP wizard_state (docs/dp.md).
import React, { useEffect, useState } from 'react';
import { View, Text, useQuery, navigateBack } from '@ray-js/ray';
import { NavBar, Button, Field } from '@ray-js/smart-ui';
import { useActions, useProps } from '@ray-js/panel-sdk';
import { t, parseAdcRaw, parseSysInfo } from '@/lib/dp';
import { ManualLimits, manualLimitsFromAdc, validManualLimits } from '@/lib/adc';
import { useLiveTelemetry } from '@/lib/hooks';
import { telemetrySampleTime } from '@/lib/telemetry';
import { createWizardExchange, WizardCommand, WizardState, WizardStatus } from '@/lib/wizard';
import styles from '@/components/common.module.less';
import page from '../home/index.module.less';

const STEPS = ['wet', 'dry', 'finish'] as const;

export default function WizardPage() {
  const query = useQuery<{ op?: string; ch?: string }>();
  const op = query.op === 'search' || query.op === 'manual' ? query.op : 'calib';
  const ch = Number(query.ch) || 1;
  return <WizardSession key={`${op}:${ch}`} op={op} ch={ch} />;
}

function WizardSession({ op, ch }: { op: WizardCommand['op']; ch: number }) {
  const actions = useActions();
  const raw = useProps(p => p.wizard_state as string | undefined);
  const sys = parseSysInfo(useProps(p => p.sys_info as string));
  const live = useLiveTelemetry(sys);
  const adc = parseAdcRaw(useProps(p => p.adc_raw as string))[ch - 1];
  const [{ waiting, error, state }, setStatus] = useState<WizardStatus>({ waiting: false });
  const [exchange] = useState(() => createWizardExchange(setStatus));
  const [draft, setDraft] = useState<ManualLimits>();
  const limits = draft ?? manualLimitsFromAdc(adc, live && telemetrySampleTime(sys) !== undefined);
  const { min, max } = limits;

  const changeLimit = (field: keyof ManualLimits, value: string) => {
    setDraft(current => ({ ...(current ?? limits), [field]: value }));
  };

  const publish = (value: string) => actions.wizard.set(value);
  const send = (cmd: WizardCommand) => exchange.send(cmd, raw, publish);
  const channel = op === 'search' ? undefined : ch;
  const start = () => send({ op, ch: channel, step: 'start' });

  useEffect(() => {
    if (op !== 'manual') start();
    return () => exchange.close(publish);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => exchange.receive(raw), [exchange, raw]);

  const step = state?.err === 'bad_step' ? undefined : state?.step;
  const done = step === 'done' && (op !== 'manual' || (state?.ok === true && !state.err));
  const title = op === 'search' ? t('wz_search_title') : t('wz_calib_title', ch);
  const minValue = Number(min);
  const maxValue = Number(max);
  const hasLimits = min.trim() !== '' && max.trim() !== '';
  const validLimits = hasLimits && validManualLimits(minValue, maxValue);
  const canRestart = !waiting && (!!error || state?.err === 'bad_step');

  const errorText = (err: string) => {
    const key = `wz_err_${err}`;
    const text = t(key);
    return text && text !== key ? text : t('wz_err_other', err);
  };

  const resultText = (state: WizardState) => {
    if (state.ok && !state.err) {
      if (op === 'calib') return t('wz_ok_calib', state.min ?? 0, state.max ?? 0);
      if (op === 'manual') return t('wz_ok_manual', state.min ?? 0, state.max ?? 0);
      return t('wz_ok_search', state.found ?? 0);
    }
    return errorText(state.err ?? '?');
  };

  return (
    <View className={page.page}>
      <NavBar title={title} leftArrow onClickLeft={() => navigateBack()} />
      <View className={page.body}>
        <View className={styles.section}>
          {op !== 'manual' && (
            <View className={styles.steps}>
              {STEPS.slice(0, op === 'search' ? 2 : 3).map((s, i) => (
                <View
                  key={s}
                  className={`${styles.stepBar} ${
                    step === 'done' || STEPS.indexOf(step as never) >= i ? styles.stepDone : ''
                  }`}
                />
              ))}
            </View>
          )}

          {op === 'manual' && !done && (
            <View>
              <Field
                label={t('adc_wet')}
                type="number"
                value={min}
                disabled={waiting}
                onChange={(e: any) => changeLimit('min', String(e.detail))}
              />
              <Field
                label={t('adc_dry')}
                type="number"
                value={max}
                disabled={waiting}
                onChange={(e: any) => changeLimit('max', String(e.detail))}
              />
              {live && adc && (
                <Text className={styles.muted}>
                  {t('wz_adc_periodic')} {adc.cur}
                </Text>
              )}
              {hasLimits && !validLimits && (
                <Text className={styles.muted}>{t('wz_err_range')}</Text>
              )}
            </View>
          )}

          {step && step !== 'done' && op !== 'manual' && (
            <View>
              <Text className={`${styles.big} ${styles.center}`}>{t(`wz_${op}_${step}`)}</Text>
              <Text className={`${styles.muted} ${styles.center}`}>
                {t(`wz_${op}_${step}_hint`)}
              </Text>
              {op === 'calib' && live && adc && (
                <Text className={`${styles.muted} ${styles.center}`}>
                  {t('wz_adc_periodic')} {adc.cur}
                </Text>
              )}
              {state?.wet !== undefined && (
                <Text className={`${styles.muted} ${styles.center}`}>
                  {t('adc_wet')} {state.wet}
                  {state.dry !== undefined ? ` · ${t('adc_dry')} ${state.dry}` : ''}
                </Text>
              )}
            </View>
          )}

          {state && done && (
            <Text className={`${styles.big} ${styles.center}`}>{resultText(state)}</Text>
          )}
          {waiting && <Text className={`${styles.muted} ${styles.center}`}>{t('wz_waiting')}</Text>}
          {!waiting && (error || (!done && state?.err)) && (
            <Text className={styles.muted}>{errorText(error ?? state?.err ?? '?')}</Text>
          )}
        </View>

        <View className={styles.buttons}>
          {done ? (
            <>
              {op === 'manual' && (
                <Button block type="primary" onClick={exchange.editManual}>
                  {t('wz_edit_manual')}
                </Button>
              )}
              <Button block plain={op === 'manual'} type="primary" onClick={() => navigateBack()}>
                {t('close')}
              </Button>
            </>
          ) : op === 'manual' ? (
            <Button
              block
              type="primary"
              disabled={waiting || !validLimits}
              onClick={() => {
                setDraft(limits);
                send({ op: 'manual', ch, min: minValue, max: maxValue });
              }}
            >
              {t('save')}
            </Button>
          ) : (
            <>
              <Button
                block
                plain
                disabled={waiting}
                onClick={() => send({ op, ch: channel, step: 'cancel' })}
              >
                {t('btn_cancel')}
              </Button>
              <Button
                block
                type="primary"
                disabled={waiting || (!step && !canRestart)}
                onClick={() =>
                  canRestart
                    ? start()
                    : send({ op, ch: channel, from: step, step: step === 'finish' ? 'finish' : 'next' })
                }
              >
                {canRestart ? t('wz_restart') : t(step === 'finish' ? 'finish' : 'next')}
              </Button>
            </>
          )}
        </View>
      </View>
    </View>
  );
}
