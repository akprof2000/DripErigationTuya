// Экран грядки: влажность и состояние клапана, режим, порог, имя, калибровка датчика.
import React, { useEffect, useState } from 'react';
import { View, Text, Input, ScrollView, useQuery, navigateTo, navigateBack } from '@ray-js/ray';
import { NavBar, Slider, Cell, CellGroup, Dialog } from '@ray-js/smart-ui';
import { useActions, useDevice, useProps } from '@ray-js/panel-sdk';
import { Ch, MODES, t, bedName, parseAdcRaw, parseSysInfo } from '@/lib/dp';
import { useChannel, useBedNames, useLiveTelemetry, usePlants } from '@/lib/hooks';
import { loadDailyFromLog, loadHourlyFromLog, loadValveDay, dayOf } from '@/lib/cloud';
import Chart from '@/components/Chart';
import ValveChart from '@/components/ValveChart';
import PeriodNav from '@/components/PeriodNav';
import chartStyles from '@/components/chart.module.less';
import styles from '@/components/common.module.less';
import page from '../home/index.module.less';

export default function ChannelPage() {
  const query = useQuery<{ ch?: string }>();
  const ch = Math.min(8, Math.max(1, Number(query.ch) || 1)) as Ch;
  const sys = parseSysInfo(useProps(p => p.sys_info as string));
  const live = useLiveTelemetry(sys);
  const { humidity, valve, mode: reported, border } = useChannel(ch, live, sys);
  // режим подсвечивается сразу по нажатию; подтверждение от платы приходит через облако за 1–3 с
  const [pendingMode, setPendingMode] = useState<string | null>(null);
  useEffect(() => setPendingMode(null), [reported]);
  useEffect(() => {
    if (!pendingMode) return undefined;
    const timer = setTimeout(() => setPendingMode(null), 10000); // плата не ответила — показать её режим
    return () => clearTimeout(timer);
  }, [pendingMode]);
  const mode = pendingMode ?? reported;
  const actions = useActions();
  const devId = useDevice(d => d.devInfo?.devId);
  const adc = parseAdcRaw(useProps(p => p.adc_raw as string))[ch - 1];
  const { names, rename } = useBedNames();
  const name = bedName(names, ch);
  const [draft, setDraft] = useState(border);
  // график: по часам за выбранный день (0 — сегодня, 1 — вчера, … MAX_BACK; день из календаря) или по дням за неделю/месяц
  const [dayBack, setDayBack] = useState(0);
  const [range, setRange] = useState<'day' | 'week' | 'month'>('day');
  const week = range !== 'day';
  const span = range === 'month' ? 30 : range === 'week' ? 7 : 1;
  const [hourly, setHourly] = useState<(number | null)[]>([]);
  const [daily, setDaily] = useState<{ day: string; value: number }[]>([]);
  const [loading, setLoading] = useState(false);
  const [valveDay, setValveDay] = useState<{ intervals: [number, number][]; end: number } | null>(
    null
  );

  useEffect(() => setDraft(border), [border]);
  useEffect(() => {
    if (!devId) return;
    setLoading(true);
    const done = () => setLoading(false);
    if (week)
      loadDailyFromLog(devId, 130 + ch, span, 'avg', 0, dayBack)
        .then(setDaily)
        .then(done, done);
    else
      Promise.all([
        loadHourlyFromLog(devId, 130 + ch, dayOf(dayBack)).then(setHourly),
        loadValveDay(devId, 140 + ch, dayOf(dayBack)).then(setValveDay),
      ]).then(done, done);
  }, [devId, ch, dayBack, range]);

  const [editing, setEditing] = useState(false);
  const [nameDraft, setNameDraft] = useState('');
  const [borderDraft, setBorderDraft] = useState(border);
  const { plants, reload, add, remove } = usePlants();
  const askName = () => {
    setNameDraft(names[ch - 1] ?? '');
    setBorderDraft(border);
    reload();
    setEditing(true);
  };
  const search = nameDraft.trim().toLowerCase();
  const known = plants.find(p => p.name.toLowerCase() === search);
  // комбобокс: поле имени заодно фильтр справочника; выбранное растение показывает весь список
  const matches =
    known || !search ? plants : plants.filter(p => p.name.toLowerCase().includes(search));

  return (
    <View className={page.page}>
      <NavBar title={name} leftArrow onClickLeft={() => navigateBack()} />
      <View className={page.body}>
        <View className={styles.section}>
          <Text className={styles.huge}>{humidity === undefined ? '—' : `${humidity}%`}</Text>
          <Text className={`${styles.center} ${styles.muted}`}>
            {live ? t(`vs_${valve ?? 'init'}`) : t('telemetry_unavailable')}
          </Text>
        </View>

        <View className={styles.section}>
          <Text className={styles.sectionTitle}>{t('humidity_chart')}</Text>
          <View
            className={`${styles.segment} ${chartStyles.segGap}`}
            style={{ gridTemplateColumns: 'repeat(3, 1fr)' }}
          >
            {(['day', 'week', 'month'] as const).map(r => (
              <Text
                key={r}
                className={`${styles.segItem} ${range === r ? styles.segActive : ''}`}
                onClick={() => setRange(r)}
              >
                {t(`by_${r}`)}
              </Text>
            ))}
          </View>
          <PeriodNav back={dayBack} span={span} onChange={setDayBack} />
          {loading && <Text className={styles.muted}>{t('loading')}</Text>}
          {!loading && week && daily.length > 0 && (
            <Chart
              points={daily.map(d => ({
                label: `${d.day.slice(6)}.${d.day.slice(4, 6)}`,
                value: Math.round(d.value),
              }))}
              max={100}
              unit="%"
              threshold={border}
              showValues={range === 'week'}
              labelEvery={range === 'month' ? 5 : 1}
              line={range === 'month'}
            />
          )}
          {!loading && !week && hourly.some(v => v !== null) && (
            <Chart
              points={hourly.map((v, h) => ({
                label: `${h}`,
                value: v === null ? null : Math.round(v),
              }))}
              max={100}
              unit="%"
              threshold={border}
              labelEvery={4}
              line
            />
          )}
          {!loading &&
            ((week && daily.length === 0) || (!week && !hourly.some(v => v !== null))) && (
              <Text className={styles.muted}>{t('no_data')}</Text>
            )}
          {!loading && !week && valveDay && (dayBack > 0 || live) && (
            <View className={chartStyles.valveBlock}>
              <Text className={styles.sectionTitle}>{t('valve_chart')}</Text>
              <ValveChart intervals={valveDay.intervals} end={valveDay.end} />
            </View>
          )}
        </View>

        <View className={styles.section}>
          <Text className={styles.sectionTitle}>{t('mode')}</Text>
          <View className={styles.segment}>
            {MODES.map(m => (
              <Text
                key={m}
                className={`${styles.segItem} ${m === mode ? styles.segActive : ''}`}
                onClick={() => {
                  setPendingMode(m);
                  actions[`mode_${ch}`].set(m);
                }}
              >
                {t(`mode_${m}`)}
              </Text>
            ))}
          </View>
        </View>

        <View className={styles.section}>
          <View className={styles.row}>
            <Text className={styles.sectionTitle}>{t('threshold')}</Text>
            <Text>{draft}%</Text>
          </View>
          <Slider
            value={draft}
            min={0}
            max={100}
            step={1}
            onChange={v => setDraft(v)}
            onAfterChange={v => actions[`border_${ch}`].set(v)}
          />
        </View>

        <CellGroup inset title=" ">
          <Cell title={t('rename')} value={name} isLink onClick={askName} />
          <Cell
            title={t('calibration')}
            label={
              live && adc
                ? `${t('wz_adc_periodic')} ${adc.cur} · ${t('adc_wet')} ${adc.min} · ${t('adc_dry')} ${
                    adc.max
                  }`
                : ''
            }
            isLink
            onClick={() => navigateTo({ url: `/pages/wizard/index?op=calib&ch=${ch}` })}
          />
          <Cell
            title={t('manual_calib')}
            isLink
            onClick={() => navigateTo({ url: `/pages/wizard/index?op=manual&ch=${ch}` })}
          />
        </CellGroup>
      </View>
      <Dialog
        show={editing}
        title={t('rename')}
        useSlot
        showCancelButton
        cancelButtonText={t('btn_cancel')}
        confirmButtonText={t('btn_save')}
        onConfirm={() => {
          rename(ch, nameDraft);
          // растение из справочника или своё — порог грядки ставится вместе с именем
          if (borderDraft !== border) actions[`border_${ch}`].set(borderDraft);
          setEditing(false);
        }}
        onCancel={() => setEditing(false)}
        onClose={() => setEditing(false)}
      >
        <Input
          className={styles.plantInput}
          value={nameDraft}
          placeholder={t('plant_search')}
          maxLength={30}
          // текст приходит на каждую букву — список фильтруется сразу
          onInput={(e: any) => setNameDraft(String(e?.value ?? e?.detail?.value ?? ''))}
        />
        {plants.length > 0 && (
          <ScrollView scrollY className={styles.plantList}>
            {matches.map(p => (
              <View
                key={p.name}
                className={`${styles.plantRow} ${known === p ? styles.segActive : ''}`}
                onClick={() => {
                  setNameDraft(p.name);
                  setBorderDraft(p.border);
                }}
              >
                <Text>{p.name}</Text>
                <Text className={styles.muted}>{p.border}%</Text>
              </View>
            ))}
            {matches.length === 0 && <Text className={styles.muted}>{t('plant_none')}</Text>}
          </ScrollView>
        )}
        <View className={styles.row}>
          <Text>{t('threshold')}</Text>
          <Text>{borderDraft}%</Text>
        </View>
        <Slider value={borderDraft} min={0} max={100} step={1} onChange={v => setBorderDraft(v)} />
        {nameDraft.trim() !== '' && (!known || known.border !== borderDraft) && (
          <Text className={styles.link} onClick={() => add(nameDraft, borderDraft)}>
            {t('plant_add')}
          </Text>
        )}
        {known && (
          <Text className={styles.link} onClick={() => remove(known.name)}>
            {t('plant_del')}
          </Text>
        )}
      </Dialog>
    </View>
  );
}
