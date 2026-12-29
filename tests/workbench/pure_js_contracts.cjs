'use strict';

// Pure Node ESM contract suite for frontend/workbench/app/*.js algorithms and domain logic.
// Zero DOM, zero React, zero esbuild, zero vm.createContext.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const APP_DIR = path.resolve(__dirname, '../../frontend/workbench/app');
const loadModule = rel => import(pathToFileURL(path.join(APP_DIR, rel)).href);

const ref = n => n.toString(16).padStart(48, '0');
const clone = value => JSON.parse(JSON.stringify(value));
const at = hour => '2026-10-12T' + String(hour).padStart(2, '0') + ':00:00';
const refs = values => Array.from(values).sort();
const expected = values => values.map(ref).sort();
const edgesOf = value => Array.from(value.adjacency.values()).flat().sort((a, b) => a.order - b.order).map(item => item.edge);
const routePath = d => d.split(' M')[0];

function horizontalSteps(d) {
  const r = routePath(d);
  const start = /^M([^,]+),/.exec(r);
  const values = [Number(start[1])];
  for (const match of r.matchAll(/ H(-?[\d.]+)/g)) values.push(Number(match[1]));
  return values;
}

async function runFormatAndPickerContracts() {
  const F = (await loadModule('WorkbenchFormat.js')).default;
  const picker = await loadModule('WorkbenchDatePickerModel.js');
  const invalid = action => assert.throws(action, err => err.name === 'TypeError');

  // Empty values across formatters
  for (const empty of [null, undefined, '']) {
    for (const fn of [F.date, F.dateTime, F.instant, F.number, F.integerText, F.percent, F.hours]) {
      assert.equal(fn(empty), '未知');
    }
    assert.deepEqual({ ...F.dateTimeWithTitle(empty) }, { text: '未知', title: '未知' });
    assert.deepEqual({ ...F.hoursWithTitle(empty) }, { text: '未知', title: '未知' });
    assert.deepEqual({ ...F.hoursWithTitle(empty, { unit: false }) }, { text: '未知', title: '未知' });
  }

  // Dates, leap years, microsecond precision, and range formatting
  assert.equal(F.date('2024-02-29'), '2024-02-29');
  assert.equal(F.date('2024-02-29T23:59:59.123456'), '2024-02-29');
  assert.equal(F.dateTime('2000-02-29T08:03', { seconds: true }), '2000-02-29 08:03:00');
  assert.equal(F.dateTime('1900-01-01 00:00'), '1900-01-01 00:00');
  assert.equal(F.dateTime('2026-09-12T08:03:00.123456', { fractions: true }), '2026-09-12 08:03:00.123456');
  assert.equal(F.dateTime('2026-09-12T08:03:09.000001', { seconds: true, fractions: true }), '2026-09-12 08:03:09.000001');
  assert.equal(F.dateTime('2026-09-12T08:03:09', { seconds: true, fractions: true }), '2026-09-12 08:03:09');
  assert.deepEqual({ ...F.dateTimeWithTitle('2026-09-12T08:03:09.123456') }, { text: '2026-09-12 08:03', title: '2026-09-12 08:03:09.123456' });
  assert.deepEqual({ ...F.dateTimeWithTitle('2026-09-12T08:03:09.000000') }, { text: '2026-09-12 08:03', title: '2026-09-12 08:03:09' });
  assert.deepEqual({ ...F.dateTimeWithTitle('2026-09-12T08:03') }, { text: '2026-09-12 08:03', title: '2026-09-12 08:03:00' });
  assert.equal(F.compactRange('2026-09-12T08:00:00', '2026-09-12T10:30:00'), '09-12 08:00 至 10:30');
  assert.equal(F.compactRange('2026-09-12T08:00:00.100000', '2026-09-12T08:00:00.900000'), '09-12 08:00:00.100000 至 08:00:00.900000');
  assert.equal(F.compactRange(null, '2026-09-12T10:30:00'), '未知 至 2026-09-12 10:30');
  assert.deepEqual(
    { ...F.rangeWithTitle('2026-12-31T23:30:00', '2027-01-01T01:15:00') },
    { text: '2026-12-31 23:30 至 2027-01-01 01:15', title: '2026-12-31 23:30:00 至 2027-01-01 01:15:00' }
  );
  assert.deepEqual(
    { ...F.rangeParts('2026-09-12T08:00:00.125000', '2026-09-12T10:30:00.625000') },
    {
      startExact: '2026-09-12 08:00:00.125000',
      endExact: '2026-09-12 10:30:00.625000',
      startText: '2026-09-12 08:00',
      endText: '2026-09-12 10:30',
      text: '09-12 08:00 至 10:30',
      title: '2026-09-12 08:00:00.125000 至 2026-09-12 10:30:00.625000',
    }
  );
  // 36-second short op (same minute, different seconds) shows :ss and strips microseconds
  assert.deepEqual(
    { ...F.rangeParts('2026-09-12T08:00:10.125000', '2026-09-12T08:00:46.625000') },
    {
      startExact: '2026-09-12 08:00:10.125000',
      endExact: '2026-09-12 08:00:46.625000',
      startText: '2026-09-12 08:00:10',
      endText: '2026-09-12 08:00:46',
      text: '09-12 08:00:10 至 08:00:46',
      title: '2026-09-12 08:00:10.125000 至 2026-09-12 08:00:46.625000',
    }
  );
  // Same second, different microseconds preserves sub-second precision
  assert.deepEqual(
    { ...F.rangeParts('2026-09-12T08:00:00.100000', '2026-09-12T08:00:00.900000') },
    {
      startExact: '2026-09-12 08:00:00.100000',
      endExact: '2026-09-12 08:00:00.900000',
      startText: '2026-09-12 08:00:00.100000',
      endText: '2026-09-12 08:00:00.900000',
      text: '09-12 08:00:00.100000 至 08:00:00.900000',
      title: '2026-09-12 08:00:00.100000 至 2026-09-12 08:00:00.900000',
    }
  );
  // Point event (start === end) renders once without expanding microseconds into display text
  assert.deepEqual(
    { ...F.rangeParts('2026-09-12T08:00:00.125000', '2026-09-12T08:00:00.125000') },
    {
      startExact: '2026-09-12 08:00:00.125000',
      endExact: '2026-09-12 08:00:00.125000',
      startText: '2026-09-12 08:00',
      endText: '2026-09-12 08:00',
      text: '09-12 08:00',
      title: '2026-09-12 08:00:00.125000',
    }
  );
  assert.equal(F.dateTime('2026-09-12T08:03:00', { seconds: 'auto' }), '2026-09-12 08:03');
  assert.equal(F.dateTime('2026-09-12T08:03:36', { seconds: 'auto' }), '2026-09-12 08:03:36');

  // Instant always renders in Beijing time regardless of process TZ
  const originalTz = process.env.TZ;
  try {
    const beijing = '2026-09-12 08:03:09';
    for (const tz of ['Asia/Shanghai', 'UTC', 'America/New_York']) {
      process.env.TZ = tz;
      assert.equal(F.dateTime('2026-09-12T08:03:09.123456'), '2026-09-12 08:03');
      assert.equal(F.instant('2026-09-12T00:03:09.123456Z', { seconds: true }), beijing);
      assert.equal(F.instant('2026-09-12T08:03:09+08:00', { seconds: true }), beijing);
      assert.equal(F.instant('2026-09-11T20:03:09-04:00', { seconds: true }), beijing);
      assert.equal(F.instant('2026-09-11T16:03:09Z'), '2026-09-12 00:03');
    }
  } finally {
    if (originalTz === undefined) delete process.env.TZ;
    else process.env.TZ = originalTz;
  }

  // DatePicker microsecond model & rollover
  const precise = '2026-09-12T08:03:09.123456';
  assert.equal(picker.factoryTime('2026-09-12 08:03'), '2026-09-12T08:03:00');
  assert.equal(picker.factoryTime('2026-09-12 08:03:09.8'), '2026-09-12T08:03:09.800000');
  assert.equal(picker.factoryTime(precise), precise);
  assert.equal(picker.factoryTime('2026-09-12T08:03:09.000000'), '2026-09-12T08:03:09');
  assert.equal(picker.nextInstant(precise), '2026-09-12T08:03:09.123457');
  assert.equal(picker.nextInstant('2026-09-12T08:03:09'), '2026-09-12T08:03:09.000001');
  assert.equal(picker.nextInstant('2026-09-12T08:03:09.999999'), '2026-09-12T08:03:10');
  assert.equal(picker.nextInstant('2026-12-31T23:59:59.999999'), '2027-01-01T00:00:00');
  assert.equal(picker.nextInstant('2028-02-28T23:59:59.999999'), '2028-02-29T00:00:00');
  invalid(() => picker.factoryTime('2026-09-12T08:03:09.1234567'));
  // Microsecond roundtrip fidelity (.000000 / .000001 / .360000 / .500000) & rangeParts precision invariants
  for (const [raw, formatted, canonical] of [
    ['2026-09-12T08:03:09.000000', '2026-09-12 08:03:09', '2026-09-12T08:03:09'],
    ['2026-09-12T08:03:09.000001', '2026-09-12 08:03:09.000001', '2026-09-12T08:03:09.000001'],
    ['2026-09-12T08:03:09.360000', '2026-09-12 08:03:09.360000', '2026-09-12T08:03:09.360000'],
    ['2026-09-12T08:03:09.500000', '2026-09-12 08:03:09.500000', '2026-09-12T08:03:09.500000'],
  ]) {
    const shown = F.dateTime(raw, { seconds: true, fractions: true });
    assert.equal(shown, formatted);
    assert.equal(picker.factoryTime(raw), canonical);
    assert.equal(picker.factoryTime(shown), canonical);
    const pUnits = picker.precision({ type: 'factory-local', value: shown });
    const rebuilt = '2026-09-12T' + picker.timeValue(picker.readTime(shown, pUnits), pUnits);
    assert.deepEqual(picker.validate({ type: 'factory-local' }, rebuilt), { valid: true, value: canonical, message: '' });
  }
  {
    const subSec = F.rangeParts('2026-09-12T08:03:09.000001', '2026-09-12T08:03:09.500000');
    assert.equal(subSec.startText, '2026-09-12 08:03:09.000001');
    assert.equal(subSec.endText, '2026-09-12 08:03:09.500000');
    assert.equal(subSec.text, '09-12 08:03:09.000001 至 08:03:09.500000');
    assert.equal(subSec.title, '2026-09-12 08:03:09.000001 至 2026-09-12 08:03:09.500000');

    const sameMin = F.rangeParts('2026-09-12T08:03:09.360000', '2026-09-12T08:03:45.000000');
    assert.equal(sameMin.startText, '2026-09-12 08:03:09');
    assert.equal(sameMin.endText, '2026-09-12 08:03:45');
    assert.equal(sameMin.text, '09-12 08:03:09 至 08:03:45');
    assert.equal(sameMin.title, '2026-09-12 08:03:09.360000 至 2026-09-12 08:03:45');

    const crossMin = F.rangeParts('2026-09-12T08:03:09.360000', '2026-09-12T08:04:09.500000');
    assert.equal(crossMin.startText, '2026-09-12 08:03');
    assert.equal(crossMin.endText, '2026-09-12 08:04');
    assert.equal(crossMin.text, '09-12 08:03 至 08:04');
    assert.equal(crossMin.title, '2026-09-12 08:03:09.360000 至 2026-09-12 08:04:09.500000');

    const reversed = F.rangeParts('2026-09-12T08:03:09.500000', '2026-09-12T08:03:09.360000');
    assert.equal(reversed.text, '09-12 08:03:09.500000 至 08:03:09.360000');
    assert.equal(reversed.title, '2026-09-12 08:03:09.500000 至 2026-09-12 08:03:09.360000');

    // Non-zero sub-second deltas & minute threshold (PlanDetailsUI / ActualGanttModel shared directionalDelta contract)
    const formatPlanDelta = (deltaMs) => {
      const minutes = Math.abs(deltaMs) >= 60000;
      return F.directionalDelta(deltaMs / (minutes ? 60000 : 1000), {
        trim: true,
        positive: '延后',
        negative: '提前',
        unit: minutes ? ' 分钟' : ' 秒',
      });
    };
    assert.equal(formatPlanDelta(0.001), '延后不到 0.01 秒');
    assert.equal(formatPlanDelta(3.637), '延后不到 0.01 秒');
    assert.equal(formatPlanDelta(-3.637), '提前不到 0.01 秒');
    assert.equal(formatPlanDelta(6), '延后 0.01 秒');
    assert.equal(formatPlanDelta(370), '延后 0.37 秒');
    assert.equal(formatPlanDelta(59990), '延后 59.99 秒');
    assert.equal(formatPlanDelta(60000), '延后 1 分钟');
    assert.equal(formatPlanDelta(-90000), '提前 1.5 分钟');
  }
  const units = picker.precision({ type: 'factory-local', value: ' ' + precise + ' ' });
  const clock = picker.readTime(' ' + precise + ' ', units);
  assert.equal(picker.validate({ type: 'factory-local' }, '2026-09-13T' + picker.timeValue(clock, units)).value, '2026-09-13T08:03:09.123456');
  assert.equal(picker.validate({ type: 'factory-local', max: precise }, '2026-09-12T08:03:09.123457').valid, false);
  assert.equal(picker.validate({ type: 'factory-local' }, '2026-02-29T08:00:00').valid, false);
  const nativeUnits = picker.precision({ type: 'datetime-local', value: '2026-09-12T08:03:09.123' });
  assert.equal(picker.timeValue(picker.readTime('2026-09-12T08:03:09.123', nativeUnits), nativeUnits), '08:03:09.123');
  // Picker model contracts: valueAttribute precision, min seed, month rollover clamping, and min/max selectable bounds
  assert.equal(picker.precision({ type: 'time', value: '', valueAttribute: '08:00:30' }).seconds, true);
  assert.equal(picker.precision({ type: 'time', value: '', valueAttribute: '' }).seconds, false);
  assert.equal(picker.seed({ value: '', min: '2026-10-15T08:00' }), '2026-10-15');
  assert.equal(picker.seed({ value: '', min: '2026-11' }), '2026-11-01');
  assert.equal(picker.moveMonth('2026-01-31', 1), '2026-02-28');
  assert.equal(picker.moveMonth('2024-01-31', 1), '2024-02-29');
  const boundedFactory = { type: 'factory-local', min: '2026-10-12T08:00:00', max: '2026-10-14T18:00:00' };
  assert.equal(picker.daySelectable(boundedFactory, '2026-10-11'), false);
  assert.equal(picker.daySelectable(boundedFactory, '2026-10-12'), true);
  assert.equal(picker.daySelectable(boundedFactory, '2026-10-15'), false);
  assert.equal(picker.monthSelectable(boundedFactory, '2026-10'), true);
  assert.equal(picker.monthSelectable(boundedFactory, '2026-11'), false);

  // Strict invalid date / datetime / instant rejection
  for (const bad of ['2026-02-29', '1900-02-29', '2026-04-31', '2026-00-01', '2026-13-01', '2026-01-00', '0000-01-01', '2026-9-12', '2026/09/12', ' 2026-09-12', '2026-09-12 ', 0, false, {}, []]) {
    invalid(() => F.date(bad));
  }
  for (const bad of ['2026-09-12', '2026-09-12T24:00', '2026-09-12T08:60', '2026-09-12T08:00:60', '2026-09-12T08:00:00Z', '2026-09-12T08:00:00+08:00', '2026-09-12T08:00:00.1234567', '2026-09-12T08:00.1']) {
    invalid(() => F.dateTime(bad));
    invalid(() => F.dateTimeWithTitle(bad));
  }
  for (const bad of ['2026-09-12T08:00:00', '2026-02-29T08:00:00Z', '2026-09-12T24:00:00Z', '2026-09-12T08:00:00+24:00', '2026-09-12T08:00:00+08:60', '2026-09-12 08:00:00Z', '2026-09-12T08:00Z', 0]) {
    invalid(() => F.instant(bad));
  }
  invalid(() => F.dateTime('2026-09-12T08:03:09.123456\n', { fractions: true }));
  invalid(() => F.dateTime('2026-09-12T08:03:09', { fractions: 1 }));
  invalid(() => F.dateTime('2026-09-12T08:00', { seconds: 1 }));

  // Numbers, arbitrary-precision integerText, hours, percent, efficiency, resourceLabel
  assert.equal(F.number(123456.25), '123,456.3');
  assert.equal(F.number(-0), '0.0');
  assert.equal(F.number(-0.04), '0.0');
  assert.equal(F.number(-0.06), '-0.1');
  assert.equal(F.number(12.5, { digits: 3, trim: true }), '12.5');
  assert.equal(F.number(2, { digits: 3, trim: true }), '2');
  assert.equal(F.number(-0, { exact: true }), '0');
  assert.deepEqual([null, 0, 0.4, -0.4, 0.5].map(F.signedMinutes), [
    '未知',
    '0 分钟',
    '+0.4 分钟',
    '-0.4 分钟',
    '+0.5 分钟',
  ]);
  assert.equal(F.integerText('0'), '0');
  assert.equal(F.integerText('9007199254740993'), '9,007,199,254,740,993');
  assert.equal(F.integerText('123456789012345678901234567890'), '123,456,789,012,345,678,901,234,567,890');
  for (const bad of ['01', '+1', '-1', '1.0', '1e10', ' 123', '123 ', 123, true, [], {}]) invalid(() => F.integerText(bad));
  assert.equal(F.hours(3.25), '3.3 小时');
  assert.equal(F.hours(-0), '0.0 小时');
  assert.equal(F.hours(0.0004, { digits: 3, trim: true, magnitude: true }), '不到 0.001 小时');
  assert.equal(F.hours(0, { digits: 3, trim: true, magnitude: true }), '0 小时');
  assert.deepEqual({ ...F.hoursWithTitle(1 / 3) }, { text: '0.333 小时', title: String(1 / 3) + ' 小时' });
  assert.deepEqual({ ...F.hoursWithTitle(0.0004, { unit: false }) }, { text: '不到 0.001', title: '0.0004' });
  assert.deepEqual({ ...F.hoursWithTitle(-0.0004, { unit: false }) }, { text: '-不到 0.001', title: '-0.0004' });
  assert.equal(F.percent(-0), '0.0%');
  assert.equal(F.percent(-0.0004), '0.0%');
  assert.equal(F.percent(0.5, { digits: 2, trim: true }), '50%');
  assert.deepEqual([0.0001, 0.8025, 0.8, 1, 2].map(F.efficiency), ['0.01%', '80.25%', '80%', '100%', '200%']);
  for (let bp = 1; bp <= 20000; bp += 37) {
    assert.equal(F.efficiency(bp / 10000), String(bp / 100) + '%');
  }
  assert.equal(F.resourceLabel('M1', 'M10 加工中心'), 'M1 · M10 加工中心');
  assert.equal(F.resourceLabel('M1', 'M1 加工中心'), 'M1 · 加工中心');
  assert.equal(F.resourceLabel('M1', 'M1·车床'), 'M1 · 车床');
  assert.equal(F.resourceLabel('M1', 'M1'), 'M1');
  assert.equal(F.resourceLabel('', '三坐标'), '三坐标');
  assert.equal(F.resourceLabel(null, undefined), '未知');
  assert.equal(F.reportRevisionValue('effective_processing_hours', null, { hoursApplicable: true }), '未知');
  assert.equal(F.reportRevisionValue('effective_processing_hours', null, { hoursApplicable: false }), '不适用');
  assert.equal(F.reportRevisionValue('completed_quantity', null, { hoursApplicable: false }), '未知');
  assert.equal(F.currentReportValue(''), '未填写');
  assert.equal(F.currentReportValue(null), '未填写');
  assert.equal(F.currentReportValue('张三'), '张三');
  const singleHistory = [{ revision_ref: ref(1), temporary_cover: false }];
  const multiHistory = [
    { revision_ref: ref(1), temporary_cover: true },
    { revision_ref: ref(2), temporary_cover: false },
    { revision_ref: ref(3), temporary_cover: false },
  ];
  assert.deepEqual(F.reportHistorySummary(singleHistory), {
    first: singleHistory[0],
    latest: singleHistory[0],
    correctionCount: 0,
  });
  assert.deepEqual(F.reportHistorySummary(multiHistory), {
    first: multiHistory[0],
    latest: multiHistory[2],
    correctionCount: 2,
  });
  assert.deepEqual(F.reportTemporaryCoverTransition(singleHistory, 0, { applicable: false }), {
    before: '不适用',
    after: '不适用',
    text: '不适用',
    changed: false,
  });
  assert.deepEqual(F.reportTemporaryCoverTransition(multiHistory, 0, { applicable: true }), {
    before: '新增，无原值',
    after: '是',
    text: '是',
    changed: false,
  });
  assert.deepEqual(F.reportTemporaryCoverTransition(multiHistory, 1, { applicable: true }), {
    before: '是',
    after: '否',
    text: '是 → 否',
    changed: true,
  });
  assert.deepEqual(F.reportTemporaryCoverTransition(multiHistory, 2, { applicable: true }), {
    before: '否',
    after: '否',
    text: '否 → 否',
    changed: false,
  });
  for (const bad of ['12', false, NaN, Infinity, -Infinity, {}, []]) invalid(() => F.number(bad));
  for (const bad of [-1, 21, 1.5, '2', null]) {
    invalid(() => F.number(1, { digits: bad }));
    invalid(() => F.percent(0.5, bad));
  }
  assert(Object.isFrozen(F));
}

async function runGuardsContracts() {
  const listeners = {};
  globalThis.window = {
    addEventListener: (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); },
    removeEventListener: (name, fn) => { listeners[name] = (listeners[name] || []).filter(item => item !== fn); },
    setTimeout,
  };
  const G = await loadModule('WorkbenchGuards.js');
  const settled = promise => Promise.race([
    promise.then(value => ({ settled: true, value })),
    new Promise(resolve => setTimeout(() => resolve({ settled: false }), 20)),
  ]);

  const prompts = [];
  const unsubscribe = G.subscribe(prompt => prompts.push(prompt));
  const offA = G.register({ owner: 'A', dirty: true, message: 'A 未保存' });
  const leaveA = G.confirmLeave();
  assert.deepEqual(G.getPrompt().messages, ['A 未保存']);
  G.resolvePrompt(G.getPrompt().id, true);
  assert.equal(await leaveA, true);
  assert.equal(G.getPrompt(), null);
  offA();

  // Disappearing protected entry auto-closes open prompt
  const offB = G.register({ owner: 'B', dirty: true, message: 'B 未保存' });
  const leaveB = G.confirmLeave({ owner: 'B' });
  assert.deepEqual(G.getPrompt().messages, ['B 未保存']);
  offB();
  assert.deepEqual(await settled(leaveB), { settled: true, value: true });
  assert.equal(G.getPrompt(), null);
  assert.equal(prompts.at(-1), null);

  // Clean entry never prompts; beforeunload attaches once and detaches when all clean
  const offD = G.register({ owner: 'D', dirty: false, message: 'D' });
  assert.equal(await G.confirmLeave(), true);
  assert.equal(G.hasDirty(), false);
  offD();

  const offE = G.register({ owner: 'E', dirty: true, message: 'E' });
  const offF = G.register({ owner: 'F', dirty: true, message: 'F' });
  assert.equal((listeners.beforeunload || []).length, 1);
  G.clearOwner('E');
  assert.equal(G.hasDirty(), true);
  offE();
  offF();
  assert.equal((listeners.beforeunload || []).length, 0);
  unsubscribe();
  assert.equal(G.hasDirty(), false);
}

async function runTermsExecutorPreflightAndRouteDraftContracts() {
  const T = (await loadModule('WorkbenchTerms.js')).default;
  const E = (await loadModule('ArrangementExecutor.js')).default;
  const Preflight = await loadModule('PreflightContract.js');
  const Kit = await loadModule('shared/contract/kit.js');
  const Draft = await loadModule('ProcessRouteDraft.js');

  assert(Object.isFrozen(T) && Object.isFrozen(T.actions) && Object.isFrozen(T.outcomes) && Object.isFrozen(T.retention_reasons));
  assert.deepEqual(Object.keys(T.retention_reasons).map(r => T.is_retained({ retention_reason: r })), [false, true, true, true, true, true, true]);
  assert.equal(T.condition_value('dispatch_mode', 'sgs'), '智能派工');
  assert.equal(T.condition_value('dispatch_rule', 'atc:k=4.0'), '综合判断更紧急的先做（交期视野 4.0）');
  assert.equal(T.condition_value('dispatch_rule', 'unknown_rule'), '未识别');
  assert.equal(T.condition_value('sort_strategy', 'unknown'), '未识别');
  assert.equal(T.condition_value('freeze_window_enabled', 'yes'), '是');
  assert.equal(T.condition_value('freeze_window_enabled', 'no'), '否');
  assert.equal(T.condition_value('part_no', 'yes'), 'yes');
  assert.equal(T.condition_value('part_no', 'no'), 'no');
  assert.equal(T.condition_value('due_date', '9999-12-31'), '未指定交期');
  assert.equal(T.condition_value('due_date', '2026-10-15'), '2026-10-15');
  assert.equal(T.condition_value('algo_mode', null), '未记录');
  assert.equal(T.condition_value('status', 'archived'), '未识别');
  assert.equal(T.condition_value('objective', 'min_tardiness'), '超期更轻');
  assert.equal(T.condition_value('objective', 'new_objective'), '其他优化目标');
  assert.equal(T.run_status('new_state'), undefined);
  assert.equal(T.trial_draft_status('saved'), undefined);
  assert.deepEqual(['valid', 'warning', 'blocked'].map(T.trial_constraint_status), ['通过', '有提示', '有冲突，不能采用']);
  assert.equal(T.material_strategy('strict', false), '未启用（齐套检查已关闭）');
  assert.equal(T.plan_version(3), '正式 v3');
  assert.equal(T.outcomes.done('导入'), '导入已完成。');
  assert.equal(T.outcomes.done('导入', '请到批次管理查看'), '导入已完成。请到批次管理查看。');

  // ArrangementExecutor invariants
  assert.deepEqual([E.isExternal('external'), E.isExternal('internal')], [true, false]);
  assert.deepEqual([E.supplierName('外协商甲'), E.supplierName(null)], ['外协商甲', '未指定外协供应商']);
  assert.deepEqual([E.supplierText('外协商甲'), E.supplierText(null)], ['外协供应商：外协商甲', '未指定外协供应商']);
  assert.deepEqual([E.slot('external', '未选设备'), E.slot('internal', '一号车床')], ['不适用', '一号车床']);
  assert.deepEqual([E.supplierSlot('internal', null), E.supplierSlot('external', null)], ['不适用', '未指定外协供应商']);
  assert.deepEqual(
    [E.summary('external', '外协商甲', '不适用 / 不适用'), E.summary('internal', null, '一号车床 / 张三')],
    ['外协供应商：外协商甲', '一号车床 / 张三']
  );
  assert.deepEqual(
    [E.searchWords('external', { supplier: '外协商甲' }), E.searchWords('internal', { supplier: null, machine: 'M1', operator: 'O1' })].map(w => Array.from(w)),
    [['外协商甲'], ['M1', 'O1']]
  );

  // PreflightContract rejects removed material_strategy='split' and emits structured hold_window field errors
  const validDraft = { ...Preflight.initialState(undefined).value, batch_refs: ['a'.repeat(48)], start_date: '2026-10-08', end_date: '2026-10-14', material_strategy: 'stage' };
  const admittedValid = Preflight.admitDraft(validDraft);
  assert.equal(admittedValid.error, null);
  assert.deepEqual(admittedValid.input, validDraft);
  assert.deepEqual(Preflight.initialState(validDraft).value, validDraft);
  const removedSplit = Object.freeze({ ...validDraft, material_strategy: 'split' });
  assert.throws(() => Preflight.initialState(removedSplit), /请核对已选批次/);
  assert.match(Preflight.admitDraft(removedSplit).error.message, /请核对已选批次/);
  const halfHold = Preflight.admitDraft({ ...validDraft, hold_window: { start: '2026-10-09T08:00', end: '' } });
  assert.equal(halfHold.input, null);
  assert.deepEqual(halfHold.error.fields, [{ path: 'hold_window', message: halfHold.holdProblem }]);

  // PreflightContract unified task buckets & status labels align with backend counts
  {
    const blockedEligible = { status: 'eligible', blocked: true, issues: [{ code: 'locked_calendar_conflict' }] };
    const readyEligible = { status: 'eligible', blocked: false, issues: [] };
    const blockedAuto = { status: 'auto_assign_required', blocked: true, issues: [{ code: 'machine_missing' }] };
    const dataGapBlocked = { status: 'blocked', blocked: true, issues: [{ code: 'operation_blocked' }] };
    assert.equal(Preflight.matchesDetailFilter(blockedEligible, 'eligible'), false);
    assert.equal(Preflight.matchesDetailFilter(blockedEligible, 'blocked'), true);
    assert.equal(Preflight.taskStatusLabel(blockedEligible), '资料有效 · 排产受阻');
    assert.equal(Preflight.matchesDetailFilter(readyEligible, 'eligible'), true);
    assert.equal(Preflight.matchesDetailFilter(blockedAuto, 'auto_assign_required'), false);
    assert.equal(Preflight.matchesDetailFilter(blockedAuto, 'missing_resource'), true);
    assert.equal(Preflight.matchesDetailFilter(dataGapBlocked, 'data_gap'), true);
    assert.equal(Preflight.taskStatusLabel(dataGapBlocked), '缺资料或超范围');

    // RR01: active held auto-assign row (backend strips missing-resource issues) shifts into eligible and shows 资料有效
    const heldAuto = {
      status: 'auto_assign_required',
      blocked: false,
      held: { basis: 'batch_pinned', start: '2026-09-09T08:00:00', end: '2026-09-09T09:00:00' },
      issues: [],
    };
    assert.equal(Preflight.matchesDetailFilter(heldAuto, 'eligible'), true);
    assert.equal(Preflight.matchesDetailFilter(heldAuto, 'auto_assign_required'), false);
    assert.equal(Preflight.matchesDetailFilter(heldAuto, 'missing_resource'), false);
    assert.equal(Preflight.isMissingResourceTask(heldAuto), false);
    assert.equal(Preflight.taskStatusLabel(heldAuto), '资料有效');

    const heldBlocked = { ...heldAuto, blocked: true, issues: [{ code: 'machine_missing', message: '缺设备' }] };
    assert.equal(Preflight.matchesDetailFilter(heldBlocked, 'blocked'), true);
    assert.equal(Preflight.matchesDetailFilter(heldBlocked, 'eligible'), false);
    assert.equal(Preflight.matchesDetailFilter(heldBlocked, 'missing_resource'), true);
    assert.equal(Preflight.isMissingResourceTask(heldBlocked), true);
    assert.equal(Preflight.taskStatusLabel(heldBlocked), '待自动分配 · 排产受阻');
  }

  // TrialContract changeoverMachine & dual-sided task/original resource code+label contract
  {
    const TC = (await loadModule('TrialContract.js')).default;
    assert.equal(TC.changeoverMachine({ machine_ref: null, machine_code: null, machine_label: null }), '不占设备人员');
    assert.equal(TC.changeoverMachine({ machine_ref: ref(1), machine_code: 'M1', machine_label: '车床' }), 'M1 · 车床');
    assert.equal(TC.changeoverMachine({ machine_ref: ref(1), machine_code: 'M1', machine_label: 'M10 车床' }), 'M1 · M10 车床');

    const trialTask = {
      machine_ref: ref(2),
      machine_code: 'M2',
      machine_label: '车床',
      operator_ref: ref(12),
      operator_code: 'O2',
      operator_label: '王工',
      original: {
        machine_ref: ref(1),
        machine_code: 'M1',
        machine_label: '车床',
        operator_ref: ref(11),
        operator_code: 'O1',
        operator_label: 'O10 班组张工',
      },
    };
    assert.equal(TC.sideResource(trialTask, 'machine'), 'M2 · 车床');
    assert.equal(TC.sideResource(trialTask, 'operator'), 'O2 · 王工');
    assert.equal(TC.sideResource(trialTask.original, 'machine'), 'M1 · 车床');
    assert.equal(TC.sideResource(trialTask.original, 'operator'), 'O1 · O10 班组张工');

    const unoccupied = {
      machine_ref: null,
      machine_code: null,
      machine_label: null,
      operator_ref: null,
      operator_code: null,
      operator_label: null,
      original: {
        machine_ref: null,
        machine_code: null,
        machine_label: null,
        operator_ref: ref(13),
        operator_code: 'O3',
        operator_label: null,
      },
    };
    assert.equal(TC.sideResource(unoccupied, 'machine'), '不占设备人员');
    assert.equal(TC.sideResource(unoccupied, 'operator'), '不占设备人员');
    assert.equal(TC.sideResource(unoccupied.original, 'machine'), '不占设备人员');
    assert.equal(TC.sideResource(unoccupied.original, 'operator'), 'O3 · ' + T.name_missing);
    assert.equal(TC.resourceLabel(ref(1), 'M1', 'M10 车床'), 'M1 · M10 车床');
    assert.equal(TC.resourceLabel(ref(1), 'M4', null), 'M4 · 名称未填写');
    assert.equal(TC.resourceLabel(ref(1), null, null), '名称未填写');
    assert.equal(TC.resourceLabel(null, null, null), '不占设备人员');
  }

  // BatchContract.opTypeLabel unified op-type display (null op_type, deduped code, alias)
  {
    const B = (await loadModule('BatchContract.js')).default;
    assert.equal(B.opTypeLabel({ label: '自定义工种', resources: { op_type: null } }), '自定义工种');
    assert.equal(
      B.opTypeLabel({ label: '车削', resources: { op_type: { business_code: 'OT1', label: '车削' } } }),
      'OT1 · 车削',
    );
    assert.equal(
      B.opTypeLabel({ label: 'OT1 · 车削', resources: { op_type: { business_code: 'OT1', label: '车削' } } }),
      'OT1 · 车削',
    );
    assert.equal(
      B.opTypeLabel({ label: '精车', resources: { op_type: { business_code: 'OT1', label: '车削' } } }),
      '精车（OT1 · 车削）',
    );
  }

  // BatchContract exact-share display helpers (approxLabel / approxAmount / approxTitle)
  {
    const mod = await loadModule('BatchContract.js');
    const B = mod.default;
    assert.equal(mod.approxLabel, B.approxLabel);
    assert.equal(mod.approxAmount, B.approxAmount);
    assert.equal(mod.approxTitle, B.approxTitle);

    assert.equal(B.approxLabel('1/3'), '1/3');
    assert.equal(B.approxLabel('1234567/1234567'), '1234567/1234567');
    assert.equal(B.approxLabel('12345678/1234567'), '精确约值');

    assert.equal(B.approxAmount(10, null), '10');
    assert.equal(B.approxAmount(0.5, undefined), '0.5');
    assert.equal(B.approxAmount(0.333333, '1/3'), '≈ 0.333333');
    assert.equal(B.approxAmount(0, '3/10000000'), '<0.000001');

    assert.equal(B.approxTitle(null), undefined);
    assert.equal(B.approxTitle(undefined), undefined);
    assert.equal(B.approxTitle('1/3'), '拆批精确份额：1/3（未手工改写时系统按精确份额计算齐套与撤拆）');
    assert.equal(
      B.approxTitle('12345678/1234567'),
      '拆批精确份额：精确约值（未手工改写时系统按精确份额计算齐套与撤拆）',
    );
  }

  // BatchContract exact-cell equality & keyed arrival three-way merge
  {
    const mod = await loadModule('BatchContract.js');
    const B = mod.default;
    const { sameExactCell, sameArrival, sameArrivals, mergeTextScalar, mergeExactScalar, mergeArrivalsByKey } = mod;
    assert.equal(sameExactCell, B.sameExactCell);
    assert.equal(sameArrival, B.sameArrival);
    assert.equal(sameArrivals, B.sameArrivals);
    assert.equal(mergeTextScalar, B.mergeTextScalar);
    assert.equal(mergeExactScalar, B.mergeExactScalar);
    assert.equal(mergeArrivalsByKey, B.mergeArrivalsByKey);

    assert.equal(sameExactCell('0.333333', '1/3', '0.333333', null), false);
    assert.equal(sameExactCell('0.333333', '1/3', 0.333333, '1/3'), true);
    assert.equal(sameExactCell('0.333333', '1/3', '0.333333', '2/3'), false);
    assert.equal(sameExactCell('1.50', null, '1.5', undefined), true);
    assert.equal(sameExactCell('1.5', null, '2', null), false);

    assert.equal(
      sameArrival(
        { arrival_date: ' 2026-10-10 ', quantity: '0.333333', quantity_fraction: '1/3' },
        { arrival_date: '2026-10-10', quantity: '0.333333', quantity_fraction: '1/3' },
      ),
      true,
    );
    assert.equal(
      sameArrival(
        { arrival_date: '2026-10-10', quantity: '0.333333', quantity_fraction: '1/3' },
        { arrival_date: '2026-10-10', quantity: '0.333333', quantity_fraction: null },
      ),
      false,
    );

    const arrivalKey = (n) => ref(100) + n.toString(16).padStart(16, '0');
    const k1 = arrivalKey(1);
    const k2 = arrivalKey(2);
    assert.equal(k1.length, 64);
    assert.equal(
      sameArrivals(
        [
          { arrival_key: k1, arrival_date: '2026-10-10', quantity: '0.333333', quantity_fraction: '1/3' },
          { arrival_key: k2, arrival_date: '2026-10-12', quantity: '2', quantity_fraction: null },
        ],
        [
          { arrival_key: k2, arrival_date: '2026-10-12', quantity: '2.0', quantity_fraction: null },
          { arrival_key: k1, arrival_date: '2026-10-10', quantity: '0.333333', quantity_fraction: '1/3' },
        ],
      ),
      true,
    );
    // Delete keyed arrival and re-add an identical unkeyed arrival (arrival_key = null) must be detected as changed
    assert.equal(
      sameArrivals(
        [{ arrival_key: null, arrival_date: '2026-10-10', quantity: '2', quantity_fraction: null }],
        [{ arrival_key: k1, arrival_date: '2026-10-10', quantity: '2', quantity_fraction: null }],
      ),
      false,
    );

    const scalarConflicts = [];
    assert.equal(mergeTextScalar('2026-10-11', '2026-10-10', '2026-10-10', scalarConflicts, '日期'), '2026-10-11');
    assert.deepEqual(scalarConflicts, []);
    assert.equal(mergeTextScalar('2026-10-11', '2026-10-10', '2026-10-12', scalarConflicts, '日期'), '2026-10-12');
    assert.deepEqual(scalarConflicts, ['日期']);

    const exactConflicts = [];
    assert.deepEqual(
      mergeExactScalar('0.333333', null, '0.333333', '1/3', '0.333333', '1/3', exactConflicts, '数量'),
      { value: '0.333333', fraction: null },
    );
    assert.deepEqual(exactConflicts, []);
    assert.deepEqual(
      mergeExactScalar('0.5', null, '0.333333', '1/3', '0.666667', '2/3', exactConflicts, '数量'),
      { value: '0.666667', fraction: '2/3' },
    );
    assert.deepEqual(exactConflicts, ['数量']);

    // Keyed three-way merge: orthogonal date + qty edit combines cleanly; same-cell conflict recorded; local new kept
    const k3 = arrivalKey(3);
    const k4 = arrivalKey(4);
    const k5 = arrivalKey(5);
    const k6 = arrivalKey(6);
    const prev = [
      { arrival_key: k1, arrival_date: '2026-10-10', quantity: '0.333333', quantity_fraction: '1/3' },
      { arrival_key: k2, arrival_date: '2026-10-11', quantity: '5', quantity_fraction: null },
      { arrival_key: k3, arrival_date: '2026-10-12', quantity: '3', quantity_fraction: null },
      { arrival_key: k4, arrival_date: '2026-10-13', quantity: '4', quantity_fraction: null },
    ];
    const localNew = { arrival_key: null, local_id: 'loc-1', arrival_date: '2026-10-20', quantity: '1.5', quantity_fraction: null };
    const local = [
      // k1: local changes date only
      { arrival_key: k1, arrival_date: '2026-10-15', quantity: '0.333333', quantity_fraction: '1/3' },
      // k2: local changes quantity (conflicts with remote qty change)
      { arrival_key: k2, arrival_date: '2026-10-11', quantity: '6', quantity_fraction: null },
      // k3: local removed, but remote modified -> restored with conflict
      // k4: local modified, remote deleted -> conflict recorded
      { arrival_key: k4, arrival_date: '2026-10-14', quantity: '4', quantity_fraction: null },
      localNew,
    ];
    const fresh = [
      // k1: remote changes quantity only -> merges orthogonally with local date change
      { arrival_key: k1, arrival_date: '2026-10-10', quantity: '0.666667', quantity_fraction: '2/3' },
      // k2: remote changes quantity to different value -> conflict
      { arrival_key: k2, arrival_date: '2026-10-11', quantity: '7', quantity_fraction: null },
      // k3: remote modified while local deleted -> restore fresh + conflict
      { arrival_key: k3, arrival_date: '2026-10-12', quantity: '3.5', quantity_fraction: null },
      // k5: remote newly added -> kept
      { arrival_key: k5, arrival_date: '2026-10-18', quantity: '2', quantity_fraction: null },
    ];
    const mergeConflicts = [];
    const merged = mergeArrivalsByKey(local, prev, fresh, '钢板', mergeConflicts);
    assert.deepEqual(merged, [
      { arrival_key: k1, arrival_date: '2026-10-15', quantity: '0.666667', quantity_fraction: '2/3' },
      { arrival_key: k2, arrival_date: '2026-10-11', quantity: '7', quantity_fraction: null },
      { arrival_key: k3, arrival_date: '2026-10-12', quantity: '3.5', quantity_fraction: null },
      { arrival_key: k5, arrival_date: '2026-10-18', quantity: '2', quantity_fraction: null },
      localNew,
    ]);
    assert.deepEqual(mergeConflicts, [
      '钢板 分批到料数量（2026-10-11）',
      '钢板 分批到料（2026-10-12）在最新资料中已有改动，已取消移除',
      '钢板 分批到料（2026-10-13）已被删除',
    ]);
    // Unrelated unused key sanity: remote deleted & local untouched produces no conflict
    const cleanConflicts = [];
    assert.deepEqual(
      mergeArrivalsByKey(
        [{ arrival_key: k6, arrival_date: '2026-10-19', quantity: '1', quantity_fraction: null }],
        [{ arrival_key: k6, arrival_date: '2026-10-19', quantity: '1', quantity_fraction: null }],
        [],
        '钢板',
        cleanConflicts,
      ),
      [],
    );
    assert.deepEqual(cleanConflicts, []);

    // Two-round mergeArrivalsByKey preserving local unkeyed arrival (arrival_key = null):
    // sameArrivals(merged, fresh) must be false both when lengths differ and when lengths match,
    // and becomes true once the local unkeyed row is removed and remaining keyed items match fresh.
    const round0 = [{ arrival_key: k1, arrival_date: '2026-10-10', quantity: '2', quantity_fraction: null }];
    const draftNew = {
      arrival_key: null,
      local_id: 'local-2',
      arrival_date: '2026-10-25',
      quantity: '1',
      quantity_fraction: null,
    };
    const fresh1 = [
      { arrival_key: k1, arrival_date: '2026-10-10', quantity: '2', quantity_fraction: null },
      { arrival_key: k2, arrival_date: '2026-10-12', quantity: '0.333333', quantity_fraction: '1/3' },
    ];
    const r1Conflicts = [];
    const merged1 = mergeArrivalsByKey([round0[0], draftNew], round0, fresh1, '钢板', r1Conflicts);
    assert.deepEqual(r1Conflicts, []);
    assert.equal(sameArrivals(merged1, fresh1), false);

    const fresh2 = [
      { arrival_key: k1, arrival_date: '2026-10-10', quantity: '3', quantity_fraction: null },
      { arrival_key: k2, arrival_date: '2026-10-12', quantity: '0.333333', quantity_fraction: '1/3' },
    ];
    const r2Conflicts = [];
    const merged2 = mergeArrivalsByKey(merged1, fresh1, fresh2, '钢板', r2Conflicts);
    assert.deepEqual(r2Conflicts, []);
    assert.equal(sameArrivals(merged2, fresh2), false);
    const withoutNew = merged2.filter((item) => item.arrival_key !== null);
    assert.equal(sameArrivals(withoutNew, fresh2), true);
    assert.equal(sameArrivals([...withoutNew].reverse(), fresh2), true);

    // Same-length case: local deletes untouched k2 while keeping unkeyed draftNew across round 2
    const sameLenConflicts = [];
    const mergedSameLen = mergeArrivalsByKey(
      merged1.filter((item) => item.arrival_key !== k2),
      fresh1,
      fresh2,
      '钢板',
      sameLenConflicts,
    );
    assert.deepEqual(sameLenConflicts, []);
    assert.equal(mergedSameLen.length, fresh2.length);
    assert.equal(sameArrivals(mergedSameLen, fresh2), false);
  }

  // WorkbenchErrorCopy preserves Chinese business codes while folding raw technical text & field entries
  {
    const { errorText, errorPresentation } = await loadModule('WorkbenchErrorCopy.js');
    for (const kept of [
      '批次 BATCH_01 不存在',
      '批次 batch_01 已结案',
      '设备 CNC_01 已停用',
      '零件 PART.01 未维护',
      '零件 part.01 未维护',
      '规格 100/A 不匹配',
    ]) {
      assert.equal(errorText(Kit.failure(kept)), kept);
    }
    for (const blocked of [
      'invalid_input',
      'file_too_large',
      'batch.not_found',
      'BATCH_01',
      '失败 0123456789abcdef0123456789abcdef',
      '请求异常 TypeError 发生',
      '接口返回 HTTP 500',
      '失败 {"code": "bad"}',
    ]) {
      assert.equal(errorText(Kit.failure(blocked)), '操作未完成，请核对后重试。');
    }
    const nativeErr = new TypeError('批次 BATCH_01 失败');
    assert.equal(errorText(nativeErr), '操作未完成，请核对后重试。');
    assert.deepEqual(errorPresentation(nativeErr), {
      messages: ['操作未完成，请核对后重试。'],
      entries: { 原始错误信息: '批次 BATCH_01 失败', 错误类型: 'TypeError' },
    });
    assert.deepEqual(
      errorPresentation(
        Kit.failure('批次 BATCH_01 不存在', { code: 'not_found', status: 404, requestRef: 'req-1' }),
        {
          fields: [
            { message: '批次 BATCH_01 不存在' },
            { message: '零件 part.01 未维护' },
            { message: 'invalid_input' },
          ],
        },
      ),
      {
        messages: ['批次 BATCH_01 不存在', '零件 part.01 未维护'],
        entries: {
          错误编号: 'not_found',
          状态码: 404,
          结果编号: 'req-1',
          '填写项说明 3': 'invalid_input',
        },
      },
    );
    assert.deepEqual(
      errorPresentation(Kit.failure('invalid_input', { code: 'invalid_input' }), {
        hideMessage: true,
        fields: [{ message: 'HTTP 500' }],
      }),
      {
        messages: ['操作未完成，请核对后重试。'],
        entries: { 原始错误信息: 'invalid_input', 错误编号: 'invalid_input', '填写项说明 1': 'HTTP 500' },
      },
    );
  }

  // ProcessRouteDraft & kit Python-3.8 whitespace boundary checks
  assert.equal(Draft.serialize([{ seq: '10', op_type_name: '\u0085车削\u0085' }]), '10: "\u0085车削\u0085"');
  assert.equal(Draft.serialize([{ seq: '\u0085', op_type_name: '\u0085' }]), '');
  assert.equal(Draft.serialize([{ seq: '10\u00a0', op_type_name: '5轴铣' }]), '10: 5轴铣');
  assert.equal(Kit.isBlankPySpace('\u200b'), false);
  assert.equal(Kit.trimPySpace('\u200b10\u200b'), '\u200b10\u200b');
  assert.equal(Kit.hasSurroundingPySpace('\u200b10\u200b'), false);
  assert.equal(Kit.hasSurroundingPySpace('10 20'), false);
}

async function runGanttAlgorithmContracts() {
  const G = await loadModule('GanttGraph.js');
  const PlanGanttModel = await loadModule('PlanGanttModel.js');
  const SegmentLaneModel = await loadModule('SegmentLaneModel.js');
  const RunCandidateModel = await loadModule('RunCandidateModel.js');
  const RunBaselineModel = await loadModule('RunBaselineModel.js');
  const GanttPresentation = await loadModule('GanttPresentation.js');
  const PointGanttModel = await loadModule('PointGanttModel.js');
  const PointContract = await loadModule('PointContract.js');
  const ActualGanttModel = await loadModule('ActualGanttModel.js');
  const TrialGanttModel = await loadModule('TrialGanttModel.js');

  // Build canonical graph with a single-batch linear route (including a zero-duration point op) and sibling batches
  const specs = [
    [1, 'B1', 8, 9, 'route-start'], [2, 'B1', 9, 10, 'mid-before'], [3, 'B1', 10, 10, 'mid-point'],
    [4, 'B1', 10, 11, 'mid-after'], [5, 'B3', 9, 11, 'other-route'], [6, 'B1', 11, 12, 'route-end'],
    [7, 'B2', 7, 8, 'other-batch'],
  ];
  const tasks = specs.map(([id, batch_id, start, end, process_label]) => ({
    task_ref: ref(id), operation_ref: ref(id + 20), plan_ref: ref(100), batch_id,
    start: at(start), end: at(end), process_label, sequence: id * 10,
    machine_ref: ref(id === 7 ? 202 : 200), operator_ref: null, supplier_ref: null, occupied_segments: [],
    ...(start === end ? { event_kind: 'point', duration_seconds: 0, occupies_resources: false } : {}),
  }));
  const edge = (from, to, edge_type = 'process') => ({ from_task_ref: ref(from), to_task_ref: ref(to), edge_type });
  const predecessors = new Map([[2, [1]], [3, [2]], [4, [3]], [6, [4]]]);
  const graph = {
    state: 'available', reason: null, scope: 'full_plan',
    nodes: tasks.map((task, idx) => ({ ...task, predecessor_operation_refs: (predecessors.get(idx + 1) || []).map(id => ref(id + 20)) })),
    critical_task_refs: [7, 1, 2, 3, 4, 6].map(ref),
    critical_edges: [edge(7, 1, 'machine'), ...[[1, 2], [2, 3], [3, 4], [4, 6]].map(p => edge(...p))],
  };
  const candidateTasks = tasks.map(({ task_ref: row_ref, ...rest }) => ({ ...rest, row_ref }));

  // Large graph scale + missing predecessor accounting + tie breaking
  const largeGraph = {
    ...graph,
    nodes: Array.from({ length: 10001 }, (_, idx) => idx === 0 ? graph.nodes[0] : ({
      ...graph.nodes[0], task_ref: ref(idx + 1000), operation_ref: ref(idx + 20000), batch_id: 'B-LARGE-' + idx, predecessor_operation_refs: [],
    })),
    critical_task_refs: [], critical_edges: [],
  };
  assert.equal(G.create(largeGraph).nodes.size, 10001);

  const missingGraph = clone(graph);
  missingGraph.nodes[2].predecessor_operation_refs = [ref(999)];
  const missingIndex = G.create(missingGraph);
  assert.equal(missingIndex.missingPredecessors.get(ref(3)), 1);
  assert.deepEqual(refs(G.route(missingIndex, ref(3)).previous.get(ref(3)).map(n => n.task_ref)), []);

  const tieGraph = G.create({
    state: 'available', reason: null, scope: 'full_plan',
    nodes: [
      { task_ref: ref(93), operation_ref: ref(193), batch_id: 'B-TIE', sequence: 30, process_label: '三十序', start: at(9), end: at(10), predecessor_operation_refs: [ref(192)] },
      { task_ref: ref(92), operation_ref: ref(192), batch_id: 'B-TIE', sequence: 10, process_label: '十序', start: at(8), end: at(9), predecessor_operation_refs: [ref(190)] },
      { task_ref: ref(91), operation_ref: ref(191), batch_id: 'B-TIE', sequence: 2, process_label: '二序最前', start: at(7), end: at(8), predecessor_operation_refs: [] },
    ],
    critical_task_refs: [], critical_edges: [],
  });
  assert.equal(tieGraph.missingPredecessors.get(ref(92)), 1);
  assert.deepEqual(clone(G.route(tieGraph, ref(91)).nodes.map(n => n.task_ref)), [ref(91), ref(92), ref(93)]);

  // Route membership, caching, reverse schedule topological ordering, and edge deduplication
  const index = G.create(graph);
  const active = G.selection(index, { targetRef: ref(3) });
  const fullRoute = G.route(index, ref(3));
  const sameBatch = G.selection(index, { targetRef: ref(4) });
  const sameBatchRoute = G.route(index, ref(1));
  assert.strictEqual(sameBatch.highlighted, active.highlighted);
  assert.strictEqual(sameBatch.adjacency, active.adjacency);
  assert.strictEqual(sameBatchRoute.nodes, fullRoute.nodes);
  assert.deepEqual(clone(fullRoute.nodes.map(n => n.task_ref)), [ref(1), ref(2), ref(3), ref(4), ref(6)]);
  assert.deepEqual(refs(fullRoute.previous.get(ref(6)).map(n => n.task_ref)), expected([4]));

  const reversedSchedule = clone(graph);
  Object.assign(reversedSchedule.nodes.find(n => n.task_ref === ref(2)), { start: at(11), end: at(12) });
  Object.assign(reversedSchedule.nodes.find(n => n.task_ref === ref(4)), { start: at(7), end: at(8) });
  assert.deepEqual(clone(G.route(G.create(reversedSchedule), ref(3)).nodes.map(n => n.task_ref)), [ref(1), ref(2), ref(3), ref(4), ref(6)]);

  assert.deepEqual(refs(active.highlighted), expected([1, 2, 3, 4, 6]));
  const activeEdges = edgesOf(active);
  assert.equal(activeEdges.length, 4);
  assert(activeEdges.every(e => e.kind === 'related'));
  assert.deepEqual(refs(G.selection(index, { targetRef: ref(1) }).highlighted), expected([1, 2, 3, 4, 6]));
  assert.deepEqual(refs(G.selection(index, { targetRef: ref(7) }).highlighted), expected([7]));

  // Global chain takes precedence over a retained selection, then restores its batch.
  const idle = G.selection(index);
  assert.equal(edgesOf(idle).length, 0);
  assert.equal(G.isMuted(idle, ref(5), false), false);
  const chain = G.selection(index, { enabled: true, targetRef: ref(5) });
  assert.equal(chain.target.task_ref, ref(5));
  assert.deepEqual(edgesOf(chain), graph.critical_edges.map(edge => ({ ...edge, kind: 'critical' })));
  assert.equal(G.isMuted(chain, ref(3), false), false);
  assert.equal(G.isMuted(chain, ref(5), false), true);
  assert.equal(G.isMuted(chain, ref(5), true), false);
  const restored = G.selection(index, { targetRef: chain.target.task_ref });
  assert.deepEqual(refs(restored.highlighted), expected([5]));
  assert.equal(G.isMuted(restored, ref(7), false), true);
  assert.deepEqual(refs(restored.critical), expected([7, 1, 2, 3, 4, 6]));
  const emptyChain = G.selection(tieGraph, { enabled: true, targetRef: ref(92) });
  assert.equal(G.isMuted(emptyChain, ref(93), false), false);
  assert.equal(edgesOf(emptyChain).length, 0);

  // N05: nodes_complete three-state selection contract (false -> idle/idle, true & omitted -> related/critical)
  for (const [nodesComplete, expectedNormal, expectedChain] of [
    [false, 'idle', 'idle'],
    [true, 'related', 'critical'],
    [undefined, 'related', 'critical'],
  ]) {
    const triGraph = clone(graph);
    if (nodesComplete === undefined) delete triGraph.nodes_complete;
    else triGraph.nodes_complete = nodesComplete;
    const triIndex = G.create(triGraph);
    const normalSel = G.selection(triIndex, { targetRef: ref(3) });
    const chainSel = G.selection(triIndex, { enabled: true, targetRef: ref(3) });
    assert.equal(normalSel.mode, expectedNormal);
    assert.equal(chainSel.mode, expectedChain);
    if (nodesComplete === false) {
      assert.equal(normalSel.target, null);
      assert.equal(normalSel.highlighted, null);
      assert.equal(edgesOf(normalSel).length, 0);
      assert.equal(chainSel.target, null);
      assert.equal(chainSel.highlighted, null);
      assert.equal(edgesOf(chainSel).length, 0);
    } else {
      assert.equal(normalSel.target.task_ref, ref(3));
      assert.deepEqual(refs(normalSel.highlighted), expected([1, 2, 3, 4, 6]));
      assert.equal(chainSel.target.task_ref, ref(3));
      assert.deepEqual(edgesOf(chainSel), graph.critical_edges.map(item => ({ ...item, kind: 'critical' })));
    }
  }

  // Overlapping process & resource edges collapse to one visible connection without mutating source
  const resourceGraph = {
    ...graph,
    critical_edges: graph.critical_edges.map(item => (item.from_task_ref === ref(1) && item.to_task_ref === ref(2) ? { ...item, edge_type: 'machine' } : item)),
  };
  const resourceIndex = G.create(resourceGraph);
  const pair = value => edgesOf(value).filter(item => item.from_task_ref === ref(1) && item.to_task_ref === ref(2));
  assert.equal(pair(G.selection(resourceIndex, { enabled: true }))[0].edge_type, 'machine');
  const highlightedPair = pair(G.selection(resourceIndex, { targetRef: ref(3) }));
  assert.equal(highlightedPair.length, 1);
  assert.equal(highlightedPair[0].edge_type, 'process');
  assert.equal(resourceGraph.critical_edges.find(item => item.from_task_ref === ref(1)).edge_type, 'machine');

  // Plan & Candidate layout + indexed paths (zero full-map re-scans) + filtering + baseline isolation
  const occupancy = {
    resource_ref: ref(200), kind: 'machine', has_overlap: false, conflict_segments: [],
    task_refs: tasks.filter(t => t.machine_ref === ref(200)).map(t => t.task_ref),
    utilization: 0.75, available_occupied_hours: 3, available_hours: 4,
  };
  const data = {
    tasks, gantt_graph: graph, resources: [{ ref: ref(200), label: 'Machine' }, { ref: ref(202), label: 'Other machine' }],
    scope: { range_start: null, range_end: null }, plan_span: { start: at(7), end: at(12) }, task_span: { start: at(7), end: at(12) },
    time_scope: { range_start: at(7), range_end: at(12) },
    projections: { calendar: { resources: [] }, occupancy: { resources: [occupancy] }, baseline: { state: 'unavailable', items: [] }, delivery_risks: { items: [] } },
  };
  const candidateData = {
    gantt_graph: { ...graph, scope: 'full_candidate' }, task_span: data.task_span, unplanned_operations: [],
    time_scope: { range_start: null, range_end: null, time_basis: 'factory_local' },
    tasks: candidateTasks.map(task => ({
      ...task, batch_ref: ref(task.batch_id === 'B1' ? 300 : task.batch_id === 'B2' ? 301 : 302), batch_label: task.batch_id,
      machine: data.resources.find(r => r.ref === task.machine_ref), operator: null,
      occupied_machine_refs: task.start === task.end ? [] : [task.machine_ref], occupied_operator_refs: [], occupied_segments: [], data_gaps: [],
    })),
  };
  const preparePlan = (value, baselineItems = null) => {
    const taskFacts = PlanGanttModel.prepareTasks(value);
    return PlanGanttModel.combinePrepared(taskFacts, PlanGanttModel.prepareBaseline(value, taskFacts, baselineItems), PlanGanttModel.prepareOccupancy(value, null));
  };
  const planLayout = (value, mode, query = '', changedOnly = false, baseline = false, width = 1000) => {
    const facts = preparePlan(value);
    const grouped = PlanGanttModel.groupPrepared(facts, mode);
    const baselineGrouped = baseline ? PlanGanttModel.groupBaseline(facts, mode) : null;
    return PlanGanttModel.layoutPrepared(PlanGanttModel.selectPrepared(grouped, query, changedOnly, baseline, facts, baselineGrouped), width);
  };
  const candidateLayout = (value, mode, query, width = 1000, operationRefs = null) => {
    const facts = RunCandidateModel.prepare(value);
    const cand = RunCandidateModel.selectPrepared(RunCandidateModel.groupPrepared(facts, mode, null), query, operationRefs);
    return RunBaselineModel.layoutPrepared(RunBaselineModel.selectPrepared(cand, RunBaselineModel.groupPrepared(RunBaselineModel.prepare(null), mode, null, facts.range), query, operationRefs, false), width);
  };

  assert.equal(PlanGanttModel.tone({ risk: 'on_time' }), 'primary');
  assert.equal(PlanGanttModel.tone({ risk: 'overdue' }), 'critical');

  const width = 1000;
  for (const isCandidate of [false, true]) {
    const layout = query => isCandidate ? candidateLayout(candidateData, 'machine', query, width) : planLayout(data, 'machine', query, false, false, width);
    const model = layout('');
    const options = { candidate: isCandidate };
    const viewport = { left: 0, top: 0, width, height: model.height };
    if (!isCandidate) assert.strictEqual(model.rows.find(r => r.id === ref(200)).occupancy, occupancy);
    const positions = G.locations(model, options);
    const locationIndex = G.locationIndex(positions);
    const rendered = G.paths(active, model, width, viewport, { locationIndex });
    let positionScans = 0, criticalScans = 0, edgeScans = 0;
    const posIt = positions[Symbol.iterator], critIt = active.critical[Symbol.iterator], adjIt = active.adjacency[Symbol.iterator];
    positions[Symbol.iterator] = function () { positionScans++; return posIt.call(this); };
    active.critical[Symbol.iterator] = function () { criticalScans++; return critIt.call(this); };
    active.adjacency[Symbol.iterator] = function () { edgeScans++; return adjIt.call(this); };
    G.paths(active, model, width, { ...viewport, top: 56, height: 56 }, { locationIndex });
    delete positions[Symbol.iterator]; delete active.critical[Symbol.iterator]; delete active.adjacency[Symbol.iterator];
    assert.deepEqual([positionScans, criticalScans, edgeScans], [0, 0, 0]);
    assert.equal(rendered.paths.length, 4);
    assert.equal(rendered.relatedVisible, 5);
    assert.equal(rendered.criticalVisible, 6);
    assert.equal(positions.get(ref(3)).in.start, positions.get(ref(3)).in.end);
    assert(rendered.paths.every(item => !/NaN|Infinity|undefined/.test(item.d)));

    const filtered = layout('mid-');
    const filteredPoints = G.locations(filtered, options);
    const filteredPaths = G.paths(active, filtered, width, { ...viewport, height: filtered.height }, { locationIndex: G.locationIndex(filteredPoints) });
    assert.equal(filteredPaths.relatedVisible, 3);
    assert.equal(filteredPaths.paths.length, 2);
    const pointRow = model.rows.find(r => r.items.some(item => item.task[isCandidate ? 'row_ref' : 'task_ref'] === ref(3)));
    const clipped = G.paths(active, model, width, { ...viewport, top: pointRow.top, height: pointRow.height }, { locationIndex });
    assert.equal(clipped.relatedVisible, 1);
    assert.equal(clipped.paths.length, 0);
  }

  // Baseline rows keep frozen segment labels and never overwrite current coordinates
  {
    const frozen = { [ref(200)]: '冻结时的车床', [ref(202)]: '冻结时的旧车床', [ref(203)]: '冻结时的操作员' };
    const seg = (s, e, m, role) => ({ start: at(s), end: at(e), role, machine: { ref: m, label: frozen[m] }, operator: { ref: ref(203), label: frozen[ref(203)] } });
    const splitItems = [{ operation_ref: tasks[3].operation_ref, change: 'moved', before: { ...tasks[3], start: at(7), end: at(9), machine_ref: ref(202), occupied_segments: [seg(7, 8, ref(202), 'actual'), seg(8, 9, ref(200), 'planned')] } }];
    const splitModel = planLayout({ ...data, projections: { ...data.projections, baseline: { state: 'available', items: splitItems, items_complete: true } } }, 'machine', '', false, true, width);
    const beforeRows = splitModel.rows.filter(r => r.before);
    assert.equal(beforeRows.length, 2);
    assert(beforeRows.every(r => r.occupancy === null));
    assert.deepEqual(
      clone(Object.fromEntries(beforeRows.map(r => [r.id, r.items.map(item => [item.segIndex, PlanGanttModel.barLabel(item, 'machine'), PlanGanttModel.barLabel(item, 'operator')])]))),
      { [ref(202)]: [[0, frozen[ref(202)], frozen[ref(203)]]], [ref(200)]: [[1, frozen[ref(200)], frozen[ref(203)]]] }
    );
    const cur = G.locations(splitModel).get(ref(4));
    assert.equal(cur.in.start, PointGanttModel.instant(at(10)));
    assert.equal(cur.boxes.length, 1);
  }

  // Multi-segment critical edges (from_segment / to_segment), focus filtering, and whole-bar fallback
  {
    const M1 = ref(210), M2 = ref(211), O1 = ref(212), O2 = ref(213);
    const names = { [M1]: 'M1', [M2]: 'M2', [O1]: 'O1', [O2]: 'O2' };
    const resObj = v => ({ ref: v, label: names[v] });
    const seg = (s, e, m, o, role = 'planned') => ({ start: at(s), end: at(e), role, machine: resObj(m), operator: resObj(o) });
    const op = (id, s, e, m, segs = [], { batch = `B-SEG-${id}`, batchRef = ref(400 + id), sequence = 10 } = {}) => ({
      ...candidateData.tasks[0], row_ref: ref(id), operation_ref: ref(id + 20),
      batch_id: batch, batch_ref: batchRef, batch_label: batch, sequence,
      start: at(s), end: at(e), machine_ref: m, machine: resObj(m),
      occupied_machine_refs: segs.length ? [...new Set(segs.map(x => x.machine.ref))] : [m], occupied_segments: segs,
    });
    const beforeOp = op(31, 6, 7, M2), midOp = op(32, 8, 12, M1, [seg(8, 10, M1, O1, 'actual'), seg(10, 12, M2, O2, 'planned')]), afterOp = op(33, 13, 14, M2), m1Next = op(34, 10, 11, M1);
    const segSplit = { ...candidateData, gantt_graph: null, task_span: { start: at(6), end: at(14) }, tasks: [beforeOp, midOp, afterOp, m1Next] };
    assert.deepEqual(SegmentLaneModel.bars(RunCandidateModel.prepare(segSplit).items[1], 'machine', null).map(b => [b.segIndex, b.entry, b.exit]), [[0, true, false], [1, false, true]]);
    const makeChain = (ids, cEdges, preds = {}, rows = segSplit.tasks) => G.selection(G.create({
      state: 'available', reason: null, scope: 'full_candidate',
      nodes: rows.map(({ row_ref, ...t }) => ({ ...t, task_ref: row_ref, predecessor_operation_refs: preds[row_ref] || [] })),
      critical_task_refs: ids.map(ref), critical_edges: cEdges,
    }), { enabled: true });
    const m2Chain = makeChain([31, 32, 33], [
      { from_task_ref: ref(31), to_task_ref: ref(32), edge_type: 'machine', to_segment: 1 },
      { from_task_ref: ref(32), to_task_ref: ref(33), edge_type: 'machine', from_segment: 1 },
    ]);
    const m1Chain = makeChain([32, 34], [{ from_task_ref: ref(32), to_task_ref: ref(34), edge_type: 'machine', from_segment: 0 }]);
    const drawnSeg = (chain, value, mode, focus = null) => {
      const facts = RunCandidateModel.prepare(value);
      const shown = RunCandidateModel.selectPrepared(RunCandidateModel.groupPrepared(facts, mode, focus), '', null);
      const model = RunBaselineModel.layoutPrepared(RunBaselineModel.selectPrepared(shown, RunBaselineModel.groupPrepared(RunBaselineModel.prepare(null), mode, null, facts.range), '', null, false), width);
      const points = G.locations(model, { candidate: true });
      return { model, points, ...G.paths(chain, model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(points) }) };
    };
    const m2All = drawnSeg(m2Chain, segSplit, 'machine');
    assert.equal(m2All.paths.length, 2);
    assert.equal(drawnSeg(m1Chain, segSplit, 'machine', { kind: 'machine', ref: M1 }).paths.length, 1);
    assert.equal(drawnSeg(m2Chain, segSplit, 'machine', { kind: 'machine', ref: M1 }).paths.length, 0);
    assert.equal(drawnSeg(m2Chain, segSplit, 'machine', { kind: 'machine', ref: M2 }).paths.length, 2);
    assert.equal(drawnSeg(m1Chain, segSplit, 'machine', { kind: 'machine', ref: M2 }).paths.length, 0);
    const m2Batch = drawnSeg(m2Chain, segSplit, 'batch');
    assert.equal(m2Batch.paths.length, 2);
    const m2BatchIn = m2Batch.paths.find(p => p.from_task_ref === ref(31) && p.to_task_ref === ref(32));
    assert.ok(m2BatchIn);
    const expectedX08 =
      ((PointGanttModel.instant(at(8)) - m2Batch.model.start) / (m2Batch.model.end - m2Batch.model.start)) * width;
    const expectedX10In =
      ((PointGanttModel.instant(at(10)) - m2Batch.model.start) / (m2Batch.model.end - m2Batch.model.start)) * width;
    const m2BatchInXs = horizontalSteps(m2BatchIn.d);
    assert(Math.abs(m2BatchInXs.at(-1) - expectedX10In) < 1e-9);
    assert(Math.abs(m2BatchInXs.at(-1) - expectedX08) > 1);

    // G01: batch-view segment-tagged critical edge starts at segment 0 end (10:00), not whole-bar end (12:00);
    // barLocations stores per-segment clipped span for midpoint centering while preserving whole-bar envelope on segIndex=null
    const m1Batch = drawnSeg(m1Chain, segSplit, 'batch');
    assert.equal(m1Batch.paths.length, 1);
    const expectedX10 =
      ((PointGanttModel.instant(at(10)) - m1Batch.model.start) / (m1Batch.model.end - m1Batch.model.start)) * width;
    const expectedX12 =
      ((PointGanttModel.instant(at(12)) - m1Batch.model.start) / (m1Batch.model.end - m1Batch.model.start)) * width;
    const m1BatchXs = horizontalSteps(m1Batch.paths[0].d);
    assert(Math.abs(m1BatchXs[0] - expectedX10) < 1e-9);
    assert(Math.abs(m1BatchXs[0] - expectedX12) > 1);
    assert(m1BatchXs.every((v, i) => i === 0 || v >= m1BatchXs[i - 1]));
    const midSeg0Loc = m1Batch.model.barLocations.get(SegmentLaneModel.barKey(ref(32), 0));
    const midSeg1Loc = m1Batch.model.barLocations.get(SegmentLaneModel.barKey(ref(32), 1));
    const midWholeLoc = m1Batch.model.barLocations.get(SegmentLaneModel.barKey(ref(32), null));
    assert.deepEqual(
      [midSeg0Loc.item.start, midSeg0Loc.item.end],
      [PointGanttModel.instant(at(8)), PointGanttModel.instant(at(10))],
    );
    assert.deepEqual(
      [midSeg1Loc.item.start, midSeg1Loc.item.end],
      [PointGanttModel.instant(at(10)), PointGanttModel.instant(at(12))],
    );
    assert.deepEqual(
      [midWholeLoc.item.start, midWholeLoc.item.end],
      [PointGanttModel.instant(at(8)), PointGanttModel.instant(at(12))],
    );

    // Window clipping omits segment-tagged critical edges whose segment falls outside the range (no batch whole-bar fallback)
    const toPlanTask = ({ row_ref, ...t }) => ({ ...t, task_ref: row_ref });
    const clippedPlanData = {
      ...data, tasks: segSplit.tasks.map(toPlanTask),
      resources: [{ ref: M1, label: 'M1' }, { ref: M2, label: 'M2' }],
      plan_span: { start: at(6), end: at(14) },
      scope: { range_start: at(10), range_end: at(14) },
      time_scope: { range_start: at(10), range_end: at(14) },
      projections: { ...data.projections, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] } },
    };
    const processRows = [
      midOp,
      op(33, 13, 14, M1, [], { batch: midOp.batch_id, batchRef: midOp.batch_ref, sequence: 20 }),
    ];
    const processPlanData = { ...clippedPlanData, tasks: processRows.map(toPlanTask) };
    const untaggedChain = makeChain(
      [32, 33],
      [{ from_task_ref: ref(32), to_task_ref: ref(33), edge_type: 'process' }],
      { [ref(33)]: [midOp.operation_ref] },
      processRows,
    );
    for (const mode of ['batch', 'machine']) {
      const clipped = planLayout(clippedPlanData, mode, '', false, false, width);
      const pts = G.locations(clipped);
      const vp = { left: 0, top: 0, width, height: clipped.height };
      const idx = { locationIndex: G.locationIndex(pts) };
      assert.equal(G.paths(m2Chain, clipped, width, vp, idx).paths.length, 1);
      assert.equal(G.paths(m1Chain, clipped, width, vp, idx).paths.length, 0);
      const processLayout = planLayout(processPlanData, mode, '', false, false, width);
      const processPts = G.locations(processLayout);
      const processVp = { left: 0, top: 0, width, height: processLayout.height };
      assert.equal(G.paths(untaggedChain, processLayout, width, processVp, { locationIndex: G.locationIndex(processPts) }).paths.length, 1);
    }
  }

  // Explicit window clipping, envelope span, merged baseline print geometry, and focused batch lane packing
  {
    const instant = PointGanttModel.instant, L = SegmentLaneModel, M1 = ref(200), M2 = ref(202), O1 = ref(232);
    const mach = v => ({ ref: v, label: v === M1 ? 'Machine' : 'Other machine' });
    const seg = (s, e, m, role) => ({ start: at(s), end: at(e), role, machine: mach(m), operator: { ref: O1, label: 'O1' } });
    const frozenOp = { ...tasks[0], task_ref: ref(240), operation_ref: ref(241), start: at(9), end: at(10), machine_ref: M2, machine_label: 'Other machine', occupied_segments: [seg(7, 8, M1, 'actual'), seg(9, 10, M2, 'planned')] };
    const winData = { ...data, tasks: [frozenOp, tasks[3]], scope: { range_start: at(8), range_end: at(12) }, time_scope: { range_start: at(8), range_end: at(12) }, projections: { ...data.projections, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] } } };
    const winFacts = preparePlan(winData), fact = winFacts.taskIndex.get(ref(240));
    assert.deepEqual([fact.start, fact.end, fact.span.start, fact.span.end], [instant(at(9)), instant(at(10)), instant(at(7)), instant(at(10))]);
    const [whole] = L.bars(fact, 'batch', winFacts.range, null);
    assert.deepEqual([whole.start, whole.end, whole.segIndex, whole.entry, whole.exit], [instant(at(8)), instant(at(10)), null, false, true]);
    const placedLocs = new Map();
    L.place(placedLocs, ref(240), false, { row: { id: 'B1' }, top: 0, item: whole });
    assert.equal(placedLocs.has(L.barKey(ref(240), 0)), false);
    assert.deepEqual(
      [placedLocs.get(L.barKey(ref(240), 1)).item.start, placedLocs.get(L.barKey(ref(240), 1)).item.end],
      [instant(at(9)), instant(at(10))],
    );
    assert.deepEqual(
      [placedLocs.get(L.barKey(ref(240), null)).item.start, placedLocs.get(L.barKey(ref(240), null)).item.end],
      [instant(at(8)), instant(at(10))],
    );
    assert.deepEqual(['batch', 'machine'].map(mode => [0, 1, null].map(i => PlanGanttModel.hasWindowBar(winFacts, { task: frozenOp, before: false, segIndex: i }, mode))), [[false, true, true], [false, true, true]]);
    assert.deepEqual([L.barPicked(0, whole), L.barPicked(1, whole), L.barPicked(null, whole)], [false, true, true]);
    // Dual-end window clipping (07:30-09:30): segment 0 clipped to 07:30-08:00, segment 1 clipped to 09:00-09:30
    const dualStart = instant('2026-10-12T07:30:00');
    const dualEnd = instant('2026-10-12T09:30:00');
    const [dualWhole] = L.bars(fact, 'batch', { start: dualStart, end: dualEnd }, null);
    assert.deepEqual([dualWhole.start, dualWhole.end, dualWhole.entry, dualWhole.exit], [dualStart, dualEnd, true, true]);
    const dualLocs = new Map();
    L.place(dualLocs, ref(240), false, { row: { id: 'B1' }, top: 0, item: dualWhole });
    assert.deepEqual(
      [dualLocs.get(L.barKey(ref(240), 0)).item.start, dualLocs.get(L.barKey(ref(240), 0)).item.end],
      [dualStart, instant(at(8))],
    );
    assert.deepEqual(
      [dualLocs.get(L.barKey(ref(240), 1)).item.start, dualLocs.get(L.barKey(ref(240), 1)).item.end],
      [instant(at(9)), dualEnd],
    );
    // Only first segment visible (07:00-08:30): entry=true, exit=false
    const [firstOnly] = L.bars(fact, 'batch', { start: instant(at(7)), end: instant('2026-10-12T08:30:00') }, null);
    assert.deepEqual([firstOnly.entry, firstOnly.exit], [true, false]);
    assert.deepEqual([L.barPicked(0, firstOnly), L.barPicked(1, firstOnly), L.barPicked(null, firstOnly)], [true, false, true]);
    // Envelope in window with 0 visible segments (gap between split segments): entry/exit false, whole-bar still pickable, no bogus segment locations
    const [gapWhole] = L.bars(fact, 'batch', { start: instant(at(8)), end: instant(at(9)) }, null);
    assert.deepEqual([gapWhole.entry, gapWhole.exit], [false, false]);
    assert.deepEqual([L.barPicked(0, gapWhole), L.barPicked(1, gapWhole), L.barPicked(null, gapWhole)], [false, false, true]);
    const gapLocs = new Map();
    L.place(gapLocs, ref(240), false, { row: { id: 'B1' }, top: 0, item: gapWhole });
    assert.equal(gapLocs.has(L.barKey(ref(240), 0)), false);
    assert.equal(gapLocs.has(L.barKey(ref(240), 1)), false);
    assert.equal(gapLocs.has(L.barKey(ref(240), null)), true);
    // Real external group default collapse records whole-bar key -> 'external' with no barLocations; expanding moves it into barLocations
    const extTask = {
      ...tasks[0],
      task_ref: ref(245),
      operation_ref: ref(246),
      source: 'external',
      machine_ref: null,
      machine_label: null,
      operator_ref: null,
      operator_label: null,
      supplier_label: '外协甲',
      occupied_segments: [],
    };
    const extFacts = preparePlan({ ...data, tasks: [tasks[0], extTask] });
    const extSelected = PlanGanttModel.selectPrepared(PlanGanttModel.groupPrepared(extFacts, 'machine'), '', false, false, extFacts, null);
    const extCollapsed = PlanGanttModel.layoutPrepared(extSelected, width, { collapsed: {} });
    assert.equal(extCollapsed.collapsedBarGroups.get(L.barKey(ref(245), null, false)), 'external');
    assert.equal(extCollapsed.barLocations.has(L.barKey(ref(245), null, false)), false);
    const extExpanded = PlanGanttModel.layoutPrepared(extSelected, width, { collapsed: { external: false } });
    assert.equal(extExpanded.collapsedBarGroups.has(L.barKey(ref(245), null, false)), false);
    assert.equal(extExpanded.barLocations.has(L.barKey(ref(245), null, false)), true);

    // R3-N02: Candidate + baseline external group collapse & expand preserves distinct current vs baseline identities
    const candExtRowRef = ref(247),
      baseExtRowRef = ref(248),
      sharedExtOpRef = ref(249);
    const candInternalTask = candidateData.tasks[0];
    const candExtTask = {
      ...candInternalTask,
      row_ref: candExtRowRef,
      operation_ref: sharedExtOpRef,
      source: 'external',
      start: at(8),
      end: at(10),
      machine_ref: null,
      machine: null,
      operator: null,
      supplier: { ref: ref(250), label: '外协甲' },
      occupied_machine_refs: [],
      occupied_operator_refs: [],
      occupied_segments: [],
      data_gaps: [],
    };
    const baseExtSegment = {
      row_ref: baseExtRowRef,
      operation_ref: sharedExtOpRef,
      source: 'external',
      start: at(7),
      end: at(9),
      machine: null,
      operator: null,
      supplier: { ref: ref(250), label: '外协甲' },
      occupied_segments: [],
    };
    const candExtFacts = RunCandidateModel.prepare({ ...candidateData, tasks: [candInternalTask, candExtTask] });
    const candExtSelected = RunCandidateModel.selectPrepared(
      RunCandidateModel.groupPrepared(candExtFacts, 'machine', null),
      '',
      null,
    );
    const baseExtGrouped = RunBaselineModel.groupPrepared(
      RunBaselineModel.prepare({
        comparisons: [
          {
            operation_ref: sharedExtOpRef,
            batch_ref: candInternalTask.batch_ref,
            batch_label: candInternalTask.batch_label,
            part_label: null,
            sequence: 20,
            process_label: '外协热处理',
            data_gaps: [],
            status: 'matched',
            comparison_available: true,
            delta: { machine_changed: false, operator_changed: false, supplier_changed: false },
            candidate: candExtTask,
            baseline_segment: baseExtSegment,
          },
        ],
      }),
      'machine',
      null,
      candExtFacts.range,
    );
    const candBaseExtSelected = RunBaselineModel.selectPrepared(candExtSelected, baseExtGrouped, '', null, true);
    const candBaseExtCollapsed = RunBaselineModel.layoutPrepared(candBaseExtSelected, width, { collapsed: {} });
    assert.equal(candBaseExtCollapsed.collapsedBarGroups.get(L.barKey(candExtRowRef, null, false)), 'external');
    assert.equal(candBaseExtCollapsed.collapsedBarGroups.get(L.barKey(baseExtRowRef, null, true)), 'external');
    assert.equal(candBaseExtCollapsed.barLocations.has(L.barKey(candExtRowRef, null, false)), false);
    assert.equal(candBaseExtCollapsed.barLocations.has(L.barKey(baseExtRowRef, null, true)), false);
    assert.equal(candBaseExtCollapsed.barLocations.has(L.barKey(candInternalTask.row_ref, null, false)), true);
    const candBaseExtExpanded = RunBaselineModel.layoutPrepared(candBaseExtSelected, width, {
      collapsed: { external: false },
    });
    assert.equal(candBaseExtExpanded.collapsedBarGroups.has(L.barKey(candExtRowRef, null, false)), false);
    assert.equal(candBaseExtExpanded.collapsedBarGroups.has(L.barKey(baseExtRowRef, null, true)), false);
    const candExtLoc = candBaseExtExpanded.barLocations.get(L.barKey(candExtRowRef, null, false));
    const baseExtLoc = candBaseExtExpanded.barLocations.get(L.barKey(baseExtRowRef, null, true));
    assert.equal(candExtLoc.item.task.row_ref, candExtRowRef);
    assert.equal(candExtLoc.item.start, instant(at(8)));
    assert.equal(baseExtLoc.item.segment.row_ref, baseExtRowRef);
    assert.equal(baseExtLoc.item.start, instant(at(7)));
    assert.equal(candBaseExtExpanded.barLocations.has(L.barKey(candInternalTask.row_ref, null, false)), true);

    // Merged baseline envelope preserves out-of-current-span frozen segment at full print width
    const removed = { ...tasks[0], task_ref: ref(270), operation_ref: ref(271), start: at(9), end: at(10), machine_ref: M1, machine_label: 'Machine', occupied_segments: [seg(6, 7, M1, 'actual'), seg(9, 10, M1, 'planned')] };
    const envData = { ...data, tasks: [tasks[3]], projections: { ...data.projections, occupancy: { resources: [] }, baseline: { state: 'available', items_complete: true, items: [{ operation_ref: removed.operation_ref, change: 'removed', changed_fields: [], before: removed, after: null, before_in_scope: true, after_in_scope: false }] } } };
    const envModel = planLayout(envData, 'machine', '', false, true, 640);
    const bRow = envModel.rows.find(r => r.before);
    const printed = GanttPresentation.layoutPrintLane(bRow, bRow.items, envModel, 640, () => '1', 170);
    const hourPx = 640 / 6;
    assert.equal(printed.marks.length, 2);
    assert(printed.marks.every((mark, idx) => Math.abs(mark.x - [0, 3 * hourPx][idx]) < 1e-9 && Math.abs(mark.w - hourPx) < 1e-9));
  }

  // ActualGanttModel: consecutive reports, frozen plan vs live report separation, point diamonds, wip_continuation segments
  {
    const instant = PointGanttModel.instant, M1 = ref(220), M2 = ref(221), O1 = ref(230), O2 = ref(231);
    const taskWrap = id => ({ task: { task_ref: ref(id), source: 'internal' } });
    const planBar = (s, e) => ({ key: 'plan', kind: 'plan', start: instant(at(s)), end: instant(at(e)), y: 74, height: 7 });
    const reportBar = (key, s, e, m = null, o = null) => ({ key, kind: 'actual', start: instant(at(s)), end: instant(at(e)), y: 14, height: 38, report: { actual_machine_ref: m, actual_operator_ref: o } });
    const mkRow = (id, top, group, marks) => ({ kind: 'actual', group: { id: group }, top, height: 88, item: taskWrap(id), marks });
    const resv = (s, e, m = M1, o = O1, retention = 'none') => ({ start: at(s), end: at(e), machine_ref: m, operator_ref: o, retention_reason: retention });
    const anchors = (id, entry, exit) => ({ item: taskWrap(id), anchors: { entry, exit } });
    const laneLocs = list => {
      const map = new Map();
      for (const r of list) {
        let byLane = map.get(r.item.task.task_ref);
        if (!byLane) map.set(r.item.task.task_ref, byLane = new Map());
        if (!byLane.has(r.group.id) || r.baseline) byLane.set(r.group.id, r);
      }
      return map;
    };

    // Consecutive reports hold separate entry/exit endpoints; collapsing M1 omits incoming edge cleanly
    const rows = [mkRow(4, 0, M1, [reportBar('r1', 8, 10, M1)]), mkRow(3, 88, M2, [planBar(6, 7)]), mkRow(4, 176, M2, [reportBar('r2', 10, 12, M2)]), mkRow(6, 264, M2, [planBar(13, 14)])];
    const taskIndex = new Map([[ref(3), anchors(3, 'plan', 'plan')], [ref(4), anchors(4, 'r1', 'r2')], [ref(6), anchors(6, 'plan', 'plan')]]);
    const model = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows, taskIndex, laneLocations: laneLocs(rows), height: 352 };
    const pts = ActualGanttModel.graphLocations(model, index);
    assert.equal(pts.get(ref(4)).in.end, instant(at(10)));
    assert.equal(pts.get(ref(4)).out.start, instant(at(10)));
    assert.equal(G.paths(active, model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(pts), actualBars: true }).paths.length, 2);
    const collapsedRows = [mkRow(3, 0, M2, [planBar(6, 7)]), mkRow(4, 88, M2, [reportBar('r2', 10, 12, M2)]), mkRow(6, 176, M2, [planBar(13, 14)])];
    const collapsedModel = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows: collapsedRows, taskIndex, laneLocations: laneLocs(collapsedRows), height: 264 };
    const collapsedPts = ActualGanttModel.graphLocations(collapsedModel, index);
    const collapsedPaths = G.paths(active, collapsedModel, width, { left: 0, top: 0, width, height: collapsedModel.height }, { locationIndex: G.locationIndex(collapsedPts), actualBars: true }).paths;
    assert.deepEqual(collapsedPaths.map(p => [p.from_task_ref, p.to_task_ref]), [[ref(4), ref(6)]]);

    // Post-report planned critical anchor stays on frozen plan bar while related follows live report
    const postPrepared = ActualGanttModel.prepare(
      {
        axis_span: { start: at(8), end: at(16) },
        resources: [
          { ref: M1, business_code: 'M1', label: 'M1' },
          { ref: M2, business_code: 'M2', label: 'M2' },
          { ref: O1, business_code: 'O1', label: 'O1' },
          { ref: O2, business_code: 'O2', label: 'O2' },
        ],
        items: [
          {
            task: { task_ref: ref(51), batch_id: 'B1', sequence: 10, process_label: 'A', source: 'internal', start: at(8), end: at(11), machine_ref: M1, operator_ref: O1, supplier_label: null },
            execution: {
              execution_state: 'complete',
              remaining_quantity: 0,
              reports: [
                { report_ref: 'r2', report_no: 'R2', actual_start: at(10), actual_end: at(12), actual_machine_ref: M2, actual_operator_ref: O2, effective_processing_hours_exact: '2' },
                { report_ref: 'r1', report_no: 'R1', actual_start: at(8), actual_end: at(10), actual_machine_ref: M1, actual_operator_ref: O1, effective_processing_hours_exact: '2' },
              ],
              data_gaps: [],
            },
            deviation: { complete: true, finish_late: true, unclosed: false },
          },
          {
            task: { task_ref: ref(52), batch_id: 'B1', sequence: 20, process_label: 'B', source: 'internal', start: at(11), end: at(13), machine_ref: M1, operator_ref: O1, supplier_label: null },
            execution: { execution_state: 'unreported', remaining_quantity: 0, reports: [], data_gaps: [] },
            deviation: { complete: false, finish_late: false, unclosed: false },
          },
          {
            task: { task_ref: ref(53), batch_id: 'B1', sequence: 30, process_label: 'C', source: 'internal', start: at(13), end: at(15), machine_ref: M1, operator_ref: O1, supplier_label: null },
            execution: { execution_state: 'unreported', remaining_quantity: 0, reports: [], data_gaps: [] },
            deviation: { complete: false, finish_late: false, unclosed: false },
          },
        ],
      },
      at(16),
    );
    assert.deepEqual(postPrepared.taskIndex.get(ref(51)).anchors, { entry: 'r1', exit: 'r2' });
    const postModel = ActualGanttModel.layoutPrepared(
      ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(postPrepared, 'machine'), { query: '', late: 'all', feedback: 'all', onlySelected: false, selected: null }),
      new Set(),
    );
    const postGraph = G.create({
      state: 'available', reason: null, scope: 'full_plan',
      nodes: [
        { task_ref: ref(51), operation_ref: ref(151), batch_id: 'B1', sequence: 10, process_label: 'A', start: at(8), end: at(11), basis_kind: 'planned', reservation: resv(8, 11), predecessor_operation_refs: [] },
        { task_ref: ref(52), operation_ref: ref(152), batch_id: 'B1', sequence: 20, process_label: 'B', start: at(11), end: at(13), basis_kind: 'planned', reservation: resv(11, 13), predecessor_operation_refs: [ref(151)] },
        { task_ref: ref(53), operation_ref: ref(153), batch_id: 'B1', sequence: 30, process_label: 'C', start: at(14), end: at(16), basis_kind: 'group_actual_derived', predecessor_operation_refs: [ref(152)] },
      ],
      critical_task_refs: [ref(51), ref(52), ref(53)],
      critical_edges: [{ from_task_ref: ref(51), to_task_ref: ref(52), edge_type: 'machine' }, { from_task_ref: ref(52), to_task_ref: ref(53), edge_type: 'process' }],
    });
    const postPts = ActualGanttModel.graphLocations(postModel, postGraph);
    assert.equal(postPts.get(ref(51)).out.end, instant(at(12)));
    assert.equal(postPts.get(ref(51)).criticalOut.end, instant(at(11)));
    assert.equal(postPts.get(ref(53)).criticalIn, null);
    const postCritical = G.paths(G.selection(postGraph, { enabled: true }), postModel, width, { left: 0, top: 0, width, height: postModel.height }, { locationIndex: G.locationIndex(postPts) });
    assert.equal(postCritical.paths.length, 1);

    // Zero-duration point diamond anchors + wip_continuation history + tail segment anchoring
    const wipRows = [mkRow(61, 0, M1, [planBar(13, 17), reportBar('r-am', 8, 12, M1, O1)]), mkRow(62, 88, M1, [planBar(12, 13)])];
    const wipModel = { mode: 'machine', start: instant(at(8)), end: instant(at(18)), rows: wipRows, taskIndex: new Map([[ref(61), anchors(61, 'r-am', 'r-am')], [ref(62), anchors(62, 'plan', 'plan')]]), laneLocations: laneLocs(wipRows), height: 176 };
    const wipNodes = [
      { task_ref: ref(61), operation_ref: ref(161), batch_id: 'B1', sequence: 10, process_label: '续占', start: at(13), end: at(17), basis_kind: 'planned', reservation: resv(13, 17, M1, O1, 'wip_continuation'), predecessor_operation_refs: [], segments: [{ start: at(8), end: at(12), machine_ref: M1, machine_label: 'M1', operator_ref: O1, operator_label: 'O1', report_ref: 'r-am' }] },
      { task_ref: ref(62), operation_ref: ref(162), batch_id: 'B2', sequence: 10, process_label: '插单', start: at(12), end: at(13), basis_kind: 'planned', reservation: resv(12, 13), predecessor_operation_refs: [] },
    ];
    const wipGraph = G.create({
      state: 'available', reason: null, scope: 'full_plan',
      nodes: wipNodes,
      critical_task_refs: [ref(61), ref(62)],
      critical_edges: [{ from_task_ref: ref(61), to_task_ref: ref(62), edge_type: 'machine', from_segment: 0 }, { from_task_ref: ref(62), to_task_ref: ref(61), edge_type: 'machine', to_segment: 1 }],
    });
    const wipPts = ActualGanttModel.graphLocations(wipModel, wipGraph);
    const wipActive = G.selection(wipGraph, { enabled: true });
    const wipLocIdx = { locationIndex: G.locationIndex(wipPts), actualBars: true };
    const wipFull = G.paths(wipActive, wipModel, width, { left: 0, top: 0, width, height: wipModel.height }, wipLocIdx);
    assert.equal(wipFull.paths.length, 2);
    const wipLeft = G.paths(wipActive, wipModel, width, { left: 0, top: 0, width: 480, height: wipModel.height }, wipLocIdx);
    assert.deepEqual(wipLeft.paths.map(p => [p.from_task_ref, p.to_task_ref, p.from_segment]), [[ref(61), ref(62), 0]]);
    const wipRight = G.paths(wipActive, wipModel, width, { left: 420, top: 0, width: 580, height: wipModel.height }, wipLocIdx);
    assert.deepEqual(wipRight.paths.map(p => [p.from_task_ref, p.to_task_ref, p.to_segment]), [[ref(62), ref(61), 1]]);

    // R1-A03: cross-version disjoint old/new names never leak current directory labels into planned search/describe,
    // and same-name different-code resources stay distinguishable by business_code across prepare/filter/describe/print
    const M3 = ref(222), M4 = ref(223), O3 = ref(232), O4 = ref(233);
    const crossVersionResources = [
      { ref: M1, business_code: 'M1', label: '立式加工中心' },
      { ref: O1, business_code: 'O1', label: '李师傅' },
      { ref: M3, business_code: 'MC-01', label: '精加工车床' },
      { ref: M4, business_code: 'MC-02', label: '精加工车床' },
      { ref: O3, business_code: 'OP-01', label: '陈工' },
      { ref: O4, business_code: 'OP-02', label: '陈工' },
    ];
    const frozenNameItem = {
      task: {
        task_ref: ref(69),
        batch_id: 'B-FROZEN',
        sequence: 10,
        process_label: '粗车',
        source: 'internal',
        quantity: 10,
        batch_quantity: 10,
        start: at(8),
        end: at(10),
        machine_ref: M1,
        machine_label: '旧版普通车床',
        operator_ref: O1,
        operator_label: '王师傅',
        supplier_label: null,
      },
      execution: {
        execution_state: 'in_progress',
        known_completed_quantity: 4,
        confirmed_finish: null,
        remaining_quantity: 6,
        reports: [],
        data_gaps: [],
      },
      deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: true },
    };
    const sameNameItemA = {
      task: {
        task_ref: ref(70),
        batch_id: 'B-SAME-A',
        sequence: 20,
        process_label: '精车',
        source: 'internal',
        quantity: 5,
        batch_quantity: 5,
        start: at(8),
        end: at(10),
        machine_ref: M3,
        machine_label: '精加工车床',
        operator_ref: O3,
        operator_label: '陈工',
        supplier_label: null,
      },
      execution: {
        execution_state: 'complete',
        known_completed_quantity: 5,
        confirmed_finish: at(10),
        remaining_quantity: 0,
        reports: [
          {
            report_ref: 'r-same-a',
            report_no: 'R-SAME-A',
            actual_start: at(8),
            actual_end: at(10),
            actual_machine_ref: M1,
            actual_operator_ref: O1,
            completed_quantity: 5,
            effective_processing_hours: 2,
            effective_processing_hours_exact: '2',
            remark: null,
          },
        ],
        data_gaps: [],
      },
      deviation: { complete: true, finish_deviation_minutes: 0, finish_late: false, unclosed: false },
    };
    const sameNameItemB = {
      task: {
        task_ref: ref(71),
        batch_id: 'B-SAME-B',
        sequence: 30,
        process_label: '精车',
        source: 'internal',
        quantity: 5,
        batch_quantity: 5,
        start: at(10),
        end: at(12),
        machine_ref: M4,
        machine_label: '精加工车床',
        operator_ref: O4,
        operator_label: '陈工',
        supplier_label: null,
      },
      execution: {
        execution_state: 'unreported',
        known_completed_quantity: 0,
        confirmed_finish: null,
        remaining_quantity: 5,
        reports: [],
        data_gaps: [],
      },
      deviation: { complete: false, finish_deviation_minutes: null, finish_late: false, unclosed: false },
    };
    const crossPrepared = ActualGanttModel.prepare(
      {
        axis_span: { start: at(8), end: at(12) },
        resources: crossVersionResources,
        items: [frozenNameItem, sameNameItemA, sameNameItemB],
      },
      at(12),
    );
    const filterByQuery = query =>
      ActualGanttModel.filter(crossPrepared, {
        query,
        late: 'all',
        feedback: 'all',
        onlySelected: false,
        selected: null,
      }).map(f => f.item.task.task_ref);
    // Disjoint renamed resource: frozen planned name & business_code match; new live directory name does NOT match planned-only item
    assert.deepEqual(filterByQuery('旧版普通车床'), [ref(69)]);
    assert.deepEqual(filterByQuery('m1 · 旧版普通车床'), [ref(69)]);
    assert.deepEqual(filterByQuery('王师傅'), [ref(69)]);
    // Live renamed name only matches sameNameItemA via its actual report on M1/O1, never frozenNameItem
    assert.deepEqual(filterByQuery('立式加工中心'), [ref(70)]);
    assert.deepEqual(filterByQuery('李师傅'), [ref(70)]);
    // Same-name different-code resources distinguish by business_code
    assert.deepEqual(filterByQuery('mc-01'), [ref(70)]);
    assert.deepEqual(filterByQuery('mc-02'), [ref(71)]);
    assert.deepEqual(filterByQuery('op-01 · 陈工'), [ref(70)]);
    assert.deepEqual(filterByQuery('op-02 · 陈工'), [ref(71)]);
    const frozenDescription = ActualGanttModel.describe(frozenNameItem, crossPrepared.labels, null);
    assert.equal(frozenDescription.includes('计划资源：M1 · 旧版普通车床 / O1 · 王师傅'), true);
    assert.equal(frozenDescription.includes('整道实际完工：尚未确认整道完工'), true);
    assert.equal(frozenDescription.some(line => line.includes('立式加工中心') || line.includes('李师傅')), false);
    const sameADescWithReport = ActualGanttModel.describe(
      sameNameItemA,
      crossPrepared.labels,
      sameNameItemA.execution.reports[0],
    );
    assert.equal(sameADescWithReport.includes('计划资源：MC-01 · 精加工车床 / OP-01 · 陈工'), true);
    assert.equal(sameADescWithReport.includes('实际资源：M1 · 立式加工中心 / O1 · 李师傅'), true);
    const sameBDesc = ActualGanttModel.describe(sameNameItemB, crossPrepared.labels, null);
    assert.equal(sameBDesc.includes('计划资源：MC-02 · 精加工车床 / OP-02 · 陈工'), true);
    const batchPrintModel = ActualGanttModel.layoutPrepared(
      ActualGanttModel.selectPrepared(ActualGanttModel.groupPrepared(crossPrepared, 'batch'), {
        query: '',
        late: 'all',
        feedback: 'all',
        onlySelected: false,
        selected: null,
      }),
      new Set(),
      { printing: true },
    );
    assert.equal(batchPrintModel.locations.get(ref(69)).executor, '计划资源：M1 · 旧版普通车床 / O1 · 王师傅');
    assert.equal(batchPrintModel.locations.get(ref(71)).executor, '计划资源：MC-02 · 精加工车床 / OP-02 · 陈工');
  }

  // Connector routing monotonicity, vertical equal-time handoffs, reversed timing, narrow cross-row gaps, and print bbox
  {
    const connector = ({ gap, fromTop = 0, toTop = 56, fromEnd = 200, candidate = false, point = false }) => {
      const end = fromEnd, next = end + gap, h = 56;
      const fromRef = ref(1), toRef = ref(2);
      const idKey = candidate ? 'row_ref' : 'task_ref';
      const src = { [idKey]: fromRef }, dst = { [idKey]: toRef };
      const sItem = { task: src, start: point ? end : Math.max(0, end - 100), end, entry: true, exit: true };
      const dItem = { task: dst, start: next, end: next + 100, entry: true, exit: true };
      const rows = fromTop === toTop ? [{ top: fromTop, height: h, items: [sItem, dItem] }] : [{ top: fromTop, height: h, point, items: [sItem] }, { top: toTop, height: h, items: [dItem] }];
      const model = { start: 0, end: 500, rows, height: Math.max(fromTop, toTop) + h };
      return G.paths(active, model, 500, { left: 0, top: 0, width: 500, height: model.height }, { locationIndex: G.locationIndex(G.locations(model, { candidate })) }).paths[0];
    };
    const verticalSteps = d => Array.from(routePath(d).matchAll(/ V(-?[\d.]+)/g), m => Number(m[1]));
    for (const isCandidate of [false, true]) {
      for (const gap of [0, 0.25, 8, 30]) {
        for (const [fromTop, toTop] of [[0, 0], [0, 56], [56, 0]]) {
          const path = connector({ gap, fromTop, toTop, candidate: isCandidate });
          const xs = horizontalSteps(path.d);
          assert(xs.every((v, i) => i === 0 || v >= xs[i - 1]));
          if (fromTop === toTop) assert(!routePath(path.d).includes(' V'));
          else if (gap === 0) assert(!routePath(path.d).includes(' H'));
        }
      }
      // Cross-row ultra-narrow horizontal gap enters vertically via midY corridor with full vertical wings; wide gap enters horizontally
      const narrowDown = connector({ gap: 0.25, fromTop: 0, toTop: 56, candidate: isCandidate });
      assert.equal(routePath(narrowDown.d), 'M200,47 V55 H200.25 V63');
      assert(narrowDown.d.endsWith(' M197.75,59 L200.25,63 L202.75,59'));
      const narrowUp = connector({ gap: 0.25, fromTop: 56, toTop: 0, candidate: isCandidate });
      assert.equal(routePath(narrowUp.d), 'M200,63 V55 H200.25 V47');
      assert(narrowUp.d.endsWith(' M197.75,51 L200.25,47 L202.75,51'));
      assert.equal(routePath(connector({ gap: 30, fromTop: 0, toTop: 56, candidate: isCandidate }).d), 'M200,47 H215 V63 H230');

      // Reversed edge (gap < 0) picks upward detour corridor when target row is above, and print bbox always encloses the detour
      const revDown = connector({ gap: -30, fromTop: 0, toTop: 56, candidate: isCandidate });
      assert(horizontalSteps(revDown.d).some((v, i, a) => i > 0 && v < a[i - 1]));
      const revUp = connector({ gap: -30, fromTop: 56, toTop: 0, candidate: isCandidate });
      const revUpDetourY = verticalSteps(revUp.d)[0];
      assert(revUpDetourY < 83 && revUpDetourY === 59);
      assert(revUp.top <= 27 - 2.5 - 1 && revUp.bottom >= 83 + 1);
      const revSame = connector({ gap: -30, fromTop: 0, toTop: 0, candidate: isCandidate });
      assert.equal(verticalSteps(revSame.d)[0], 53);
      assert(revSame.bottom >= 54);
      // Left-edge reversed edge (b < 4) enters target vertically with non-degenerate vertical cap
      const revLeftEdge = connector({ gap: -40, fromEnd: 40, fromTop: 56, toTop: 0, candidate: isCandidate });
      assert.equal(routePath(revLeftEdge.d), 'M40,83 H46 V59 H0 V47');
      assert(revLeftEdge.d.endsWith(' M-2.5,51 L0,47 L2.5,51'));
      assert.equal(routePath(connector({ gap: 0, toTop: 56, candidate: isCandidate, point: true }).d), 'M200,34 V63');
    }

    // Exact bar edge viewport clipping
    const src = { task_ref: ref(1) }, dst = { task_ref: ref(2) };
    const whole = (task, s, e) => ({ task, start: s, end: e, entry: true, exit: true });
    const drawn = (rows, vp) => G.paths(active, { start: 0, end: 500, rows, height: Math.max(...rows.map(r => r.top + r.height)) }, 500, vp, { locationIndex: G.locationIndex(G.locations({ rows })) });
    const stacked = [{ top: 0, height: 56, items: [whole(src, 100, 200)] }, { top: 392, height: 56, items: [whole(dst, 200, 300)] }];
    assert.equal(drawn(stacked, { left: 0, width: 500, top: 0, height: 397 }).paths.length, 0);
    assert.equal(drawn(stacked, { left: 0, width: 500, top: 0, height: 400 }).paths.length, 1);
    const seam = [{ top: 0, height: 56, items: [whole(src, 100, 200), whole(dst, 200, 300)] }];
    assert.equal(drawn(seam, { top: 0, height: 56, left: 200, width: 300 }).paths.length, 0);
    assert.equal(drawn(seam, { top: 0, height: 56, left: 199, width: 301 }).paths.length, 1);
    assert.equal(drawn(seam, { top: 0, height: 56, left: 0, width: 0 }).paths.length, 0);
  }

  // GanttPresentation axis, microsecond ordering, tick steps, and PointContract
  {
    const epoch = PointGanttModel.instant;
    const microStart = epoch('2026-10-12T08:00:00.000001'), microEnd = epoch('2026-10-12T08:00:00.000002');
    assert(microEnd > microStart);
    const crossSec = epoch('2026-10-12T08:00:01') - epoch('2026-10-12T08:00:00.999999');
    assert(crossSec > 0 && crossSec < 0.002);
    const microAxis = GanttPresentation.axis({ start: microStart, end: microEnd, width: 640 });
    assert(microAxis.bands.length > 0 && microAxis.bands.every(b => Number.isFinite(b.x) && Number.isFinite(b.width)));

    const start = Date.parse('2026-10-12T08:00:00Z'), end = Date.parse('2026-10-13T12:00:00Z'), dayMs = 86400000;
    const axis = GanttPresentation.axis({ start, end, width: 840, left: 0, viewport: 840 });
    assert.deepEqual(axis.bands.map(b => b.label), ['10-12 周一', '10-13 周二']);
    assert.equal(axis.bands[1].x, 480);
    assert(axis.ticks.length > 0 && axis.ticks.every(t => /^\d{2}:\d{2}$/.test(t.label)));
    const secTicks = GanttPresentation.axis({ start, end: start + 10000, width: 840 }).ticks;
    assert(secTicks.length > 0 && secTicks.every(t => /^\d{2}:\d{2}:\d{2}$/.test(t.label)));

    const monthAxis = GanttPresentation.axis({ start: Date.parse('2026-09-01T00:00:00Z'), end: Date.parse('2026-12-01T00:00:00Z'), width: 900 });
    assert.equal(monthAxis.bands[0].label, '2026年9月');
    const monthLabels = monthAxis.ticks.filter(t => t.showLabel);
    assert(monthLabels.length > 0 && monthLabels.every(t => /^\d{2}-\d{2}$/.test(t.label)));

    const twoDayStart = Date.parse('2026-09-07T00:00:00Z');
    assert.equal(PlanGanttModel.tickStep(twoDayStart, twoDayStart + 10 * dayMs, 10 * 80), 2 * dayMs);
    assert.equal(PlanGanttModel.tickStep(twoDayStart, twoDayStart + 20 * dayMs, 20 * 56), 7 * dayMs);
    const halfOpenRows = [{ top: 0, height: 40 }, { top: 40, height: 40 }, { top: 80, height: 40 }];
    assert.deepEqual(PlanGanttModel.visibleRows(halfOpenRows, 40, 80).map(r => r.top), [40]);
    assert.deepEqual(PlanGanttModel.visibleRows(halfOpenRows, 0, 40).map(r => r.top), [0]);
    const twoDayAxis = GanttPresentation.axis({ start: twoDayStart, end: twoDayStart + 10 * dayMs, width: 10 * 80 });
    const twoDayLabels = twoDayAxis.ticks.filter(t => t.showLabel);
    assert(twoDayLabels.length > 0 && twoDayLabels.every(t => /^\d{2}:\d{2}$/.test(t.label)));

    assert.equal(GanttPresentation.taskLines({ sequence: 20, process: '车削', batch: 'B1', resource: '张三' }, 'machine', 150).secondary, 'B1 · 张三');
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: false, finish_deviation_minutes: null } }), null);
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: true, finish_deviation_minutes: 0 } }), '按计划完成');
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: true, finish_deviation_minutes: 0.01 } }), '延后 0.01 分钟');
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: true, finish_deviation_minutes: -2.5 } }), '提前 2.5 分钟');
    const laneNames = { machine: 'M1', operator: '张三' };
    assert.deepEqual(['machine', 'operator', 'batch'].map(m => GanttPresentation.laneResource(m, k => laneNames[k])), ['张三', 'M1', 'M1 / 张三']);
    assert.equal(PointContract.isPoint(tasks[2]), true);
    assert.equal(PointContract.isPoint(tasks[0]), false);

    // TrialGanttModel production contracts: A09 point+occupancy coexistence & A10 per-side lane packing + pagination
    {
      const M1 = ref(401), M2 = ref(402), O1 = ref(411), O2 = ref(412), B1 = ref(421);
      const resources = {
        machines: [{ ref: M1, business_code: 'M1', label: '一号车床' }, { ref: M2, business_code: 'M2', label: '二号车床' }],
        operators: [{ ref: O1, business_code: 'O1', label: '张工' }, { ref: O2, business_code: 'O2', label: '李工' }],
      };
      const mkSide = (start, end, m, o, occupancy = [], extra = {}) => ({
        start, end, machine_ref: m, machine_code: m === M1 ? 'M1' : 'M2', machine_label: m === M1 ? '一号车床' : '二号车床',
        operator_ref: o, operator_code: o === O1 ? 'O1' : 'O2', operator_label: o === O1 ? '张工' : '李工',
        supplier_label: null, occupancy, ...extra,
      });
      const pointSpec = { event_kind: 'point', duration_seconds: 0, occupies_resources: false };
      const pointWithActual = {
        task_ref: ref(501), batch_ref: B1, batch_id: 'B1', part_name: '壳体', sequence: 10, process_label: '检验',
        source: 'internal', changed: true, execution_anchor: null,
        ...mkSide('2026-10-12T08:00:00', '2026-10-12T08:00:00', M1, O1, [
          { start: '2026-10-12T08:00:00', end: '2026-10-12T08:30:00', machine_ref: M2, operator_ref: O2, role: 'actual' },
        ], pointSpec),
        original: mkSide('2026-10-12T08:00:00', '2026-10-12T08:00:00', M1, O1, [], pointSpec),
      };
      const pointData = { resources, tasks: [pointWithActual] };
      const pointName = TrialGanttModel.resourceNames(pointData);
      const pointPrepared = TrialGanttModel.prepareTasks(pointData.tasks);
      const curPointBars = pointPrepared.barsByTaskSide.get(TrialGanttModel.trialSideKey(ref(501), 'current'));
      const origPointBars = pointPrepared.barsByTaskSide.get(TrialGanttModel.trialSideKey(ref(501), 'original'));
      assert.deepEqual(curPointBars.map(b => [b.kind, b.segIndex, b.segCount, b.machine_ref]), [['point', null, 0, M1], ['bar', 0, 1, M2]]);
      assert.deepEqual(origPointBars.map(b => [b.kind, b.segIndex, b.isOriginal]), [['point', null, true]]);
      assert.equal(new Set([...curPointBars, ...origPointBars].map(b => b.key)).size, 3);
      const drawable = TrialGanttModel.drawableResourceLanes(pointData.tasks);
      assert.deepEqual(refs(drawable.machine), [M1, M2].sort());
      assert.deepEqual(refs(drawable.operator), [O1, O2].sort());
      const batchPointGroups = TrialGanttModel.buildGroups({ tasks: pointData.tasks, prepared: pointPrepared, mode: 'batch', baseline: true, name: pointName });
      assert.equal(batchPointGroups.allRows.length, 2);
      assert.deepEqual(batchPointGroups.allRows.map(r => r.currentBars.map(b => b.kind)), [['point'], ['bar']]);
      assert.deepEqual(batchPointGroups.allRows.map(r => r.originalBars.length), [1, 0]);

      // A10: overlapping same-side segments split into 2 tracks, touching segments share 1 track, baseline toggle & 30-task/31-row/2-page boundary
      const overlapTask = (id, secondStart, secondEnd, origOcc) => ({
        task_ref: ref(id), batch_ref: B1, batch_id: 'B1', part_name: '壳体', sequence: id, process_label: '车削',
        source: 'internal', changed: true, execution_anchor: null,
        ...mkSide('2026-10-12T08:00:00', secondEnd, M1, O1, [
          { start: '2026-10-12T08:00:00', end: '2026-10-12T10:30:00', machine_ref: M1, operator_ref: O1, role: 'actual' },
          { start: secondStart, end: secondEnd, machine_ref: M1, operator_ref: O1, role: 'planned' },
        ]),
        original: mkSide('2026-10-12T09:00:00', '2026-10-12T11:00:00', M1, O1, origOcc),
      });
      const overlapping = overlapTask(601, '2026-10-12T08:00:00', '2026-10-12T11:00:00', [
        { start: '2026-10-12T09:00:00', end: '2026-10-12T11:00:00', machine_ref: M1, operator_ref: O1, role: 'planned' },
      ]);
      const ovData = { resources, tasks: [overlapping] };
      const ovName = TrialGanttModel.resourceNames(ovData);
      const ovPrepared = TrialGanttModel.prepareTasks(ovData.tasks);
      const ovWithBase = TrialGanttModel.buildGroups({ tasks: ovData.tasks, prepared: ovPrepared, mode: 'machine', baseline: true, name: ovName });
      assert.equal(ovWithBase.allRows.length, 2);
      assert.equal(new Set(ovWithBase.allRows.map(r => r.rowKey)).size, 2);
      assert.deepEqual(ovWithBase.allRows.map(r => [r.currentBars.length, r.originalBars.length, r.ghost]), [[1, 1, false], [1, 0, false]]);
      const ovNoBase = TrialGanttModel.buildGroups({ tasks: ovData.tasks, prepared: ovPrepared, mode: 'machine', baseline: false, name: ovName });
      assert.equal(ovNoBase.allRows.length, 2);
      assert.deepEqual(ovNoBase.allRows.map(r => [r.currentBars.length, r.originalBars.length]), [[1, 0], [1, 0]]);

      const origDouble = {
        ...overlapTask(602, '2026-10-12T10:30:00', '2026-10-12T11:00:00', [
          { start: '2026-10-12T08:00:00', end: '2026-10-12T10:30:00', machine_ref: M1, operator_ref: O1, role: 'actual' },
          { start: '2026-10-12T08:00:00', end: '2026-10-12T11:00:00', machine_ref: M1, operator_ref: O1, role: 'planned' },
        ]),
      };
      const touchPrep = TrialGanttModel.prepareTasks([origDouble]);
      const touchWithBase = TrialGanttModel.buildGroups({ tasks: [origDouble], prepared: touchPrep, mode: 'batch', baseline: true, name: ovName });
      assert.equal(touchWithBase.allRows.length, 2);
      assert.deepEqual(touchWithBase.allRows.map(r => [r.currentBars.length, r.originalBars.length, r.ghost]), [[2, 1, false], [0, 1, true]]);
      const touchNoBase = TrialGanttModel.buildGroups({ tasks: [origDouble], prepared: touchPrep, mode: 'batch', baseline: false, name: ovName });
      assert.equal(touchNoBase.allRows.length, 1);
      assert.equal(touchNoBase.allRows[0].currentBars.length, 2);

      const pageTasks = [
        overlapping,
        ...Array.from({ length: 29 }, (_, idx) => ({
          task_ref: ref(700 + idx), batch_ref: B1, batch_id: 'B1', part_name: '壳体', sequence: 100 + idx, process_label: '铣削',
          source: 'internal', changed: false, execution_anchor: null,
          ...mkSide('2026-10-12T12:00:00', '2026-10-12T13:00:00', M1, O1, [
            { start: '2026-10-12T12:00:00', end: '2026-10-12T13:00:00', machine_ref: M1, operator_ref: O1, role: 'planned' },
          ]),
          original: mkSide('2026-10-12T12:00:00', '2026-10-12T13:00:00', M1, O1, [
            { start: '2026-10-12T12:00:00', end: '2026-10-12T13:00:00', machine_ref: M1, operator_ref: O1, role: 'planned' },
          ]),
        })),
      ];
      const pagePrepared = TrialGanttModel.prepareTasks(pageTasks);
      const pageGrouped = TrialGanttModel.buildGroups({ tasks: pageTasks, prepared: pagePrepared, mode: 'machine', baseline: false, name: ovName });
      const pageDisplay = TrialGanttModel.buildDisplayItems({ ...pageGrouped, mode: 'machine', collapsed: {}, printing: false });
      assert.equal(pageTasks.length, 30);
      assert.equal(pageDisplay.length, 31);
      assert.equal(Math.ceil(pageDisplay.length / TrialGanttModel.PAGE_SIZE), 2);

      // G02: TrialGanttModel.scopeFilter requires the same occupied segment to match both window and machine/operator
      const scopedMultiSeg = {
        task_ref: ref(790),
        batch_ref: B1,
        batch_id: 'B1',
        part_name: '壳体',
        sequence: 20,
        process_label: '精车',
        source: 'internal',
        changed: false,
        execution_anchor: null,
        ...mkSide(at(8), at(12), M1, O1, [
          { start: at(8), end: at(9), machine_ref: M1, operator_ref: O1, role: 'actual' },
          { start: at(10), end: at(12), machine_ref: M2, operator_ref: O2, role: 'planned' },
        ]),
        original: mkSide(at(8), at(12), M1, O1, [
          { start: at(8), end: at(9), machine_ref: M1, operator_ref: O1, role: 'actual' },
          { start: at(10), end: at(12), machine_ref: M2, operator_ref: O2, role: 'planned' },
        ]),
      };
      assert.equal(
        TrialGanttModel.scopeFilter({ range_start: at(10), range_end: at(13), resource_type: 'machine', resource_ref: M1 })(
          scopedMultiSeg,
        ),
        false,
      );
      assert.equal(
        TrialGanttModel.scopeFilter({ range_start: at(10), range_end: at(13), resource_type: 'machine', resource_ref: M2 })(
          scopedMultiSeg,
        ),
        true,
      );
      assert.equal(TrialGanttModel.scopeFilter({ range_start: at(10), range_end: at(13) })(scopedMultiSeg), true);
      assert.equal(
        TrialGanttModel.scopeFilter({ resource_type: 'machine', resource_ref: M1 })(scopedMultiSeg),
        true,
      );
    }
    const segActual = { role: 'actual', start: at(8), end: at(10) };
    const segPlanned = { role: 'planned', start: at(11), end: at(13) };
    assert.equal(SegmentLaneModel.isActual(segActual), true);
    assert.equal(SegmentLaneModel.isActual(segPlanned), false);
    assert.deepEqual(
      [SegmentLaneModel.isActual(segActual), SegmentLaneModel.isPlanned(segActual), SegmentLaneModel.roleLabel(segActual), SegmentLaneModel.segmentOrdinal(0, 2, segActual)],
      [true, false, '报工段', '第 1 / 2 段（报工）：'],
    );
    assert.deepEqual(
      [SegmentLaneModel.isActual(segPlanned), SegmentLaneModel.isPlanned(segPlanned), SegmentLaneModel.roleLabel(segPlanned), SegmentLaneModel.segmentOrdinal(1, 2, segPlanned)],
      [false, true, '续排段', '第 2 / 2 段（续排）：'],
    );
    assert.deepEqual(
      SegmentLaneModel.orderLaneGroups([{ id: 'unbound' }, { id: 'external' }, { id: ref(200) }, { id: 'zero' }, { id: ref(202) }], 'machine').map(g => g.id),
      [ref(200), ref(202), 'external', 'zero', 'unbound'],
    );
    assert.equal(SegmentLaneModel.shouldDefaultCollapseExternal('machine', [ref(200), 'external']), true);
    assert.equal(SegmentLaneModel.shouldDefaultCollapseExternal('machine', ['external']), false);
    assert.equal(SegmentLaneModel.shouldDefaultCollapseExternal('batch', [ref(200), 'external']), false);

    // Board hotkeys & 2D grid keyboard navigation contracts
    const mkKeyEvent = (key, extra = {}) => {
      let prevented = false;
      return {
        key, defaultPrevented: false, ctrlKey: false, metaKey: false, altKey: false,
        target: { closest: () => null },
        preventDefault() { prevented = true; },
        get prevented() { return prevented; },
        ...extra,
      };
    };
    const actions = [];
    const opts = { zoom: 4, maxZoom: 8, onZoom: z => actions.push(['zoom', z]), onFit: () => actions.push(['fit']), onSearch: null, onLocate: () => actions.push(['locate']) };
    const evPlus = mkKeyEvent('+');
    assert.equal(GanttPresentation.handleBoardHotkeys(evPlus, opts), true);
    assert.equal(evPlus.prevented, true);
    const evSlashUnbound = mkKeyEvent('/');
    assert.equal(GanttPresentation.handleBoardHotkeys(evSlashUnbound, opts), false);
    assert.equal(evSlashUnbound.prevented, false);
    const evInput = mkKeyEvent('l', { target: { closest: () => ({}) } });
    assert.equal(GanttPresentation.handleBoardHotkeys(evInput, opts), false);
    const evLocate = mkKeyEvent('L');
    assert.equal(GanttPresentation.handleBoardHotkeys(evLocate, opts), true);
    assert.deepEqual(actions, [['zoom', 8], ['locate']]);
    const gridRows = [
      { id: 'r1', nav: true, items: [{ id: 'a1', start: 0, end: 10 }, { id: 'a2', start: 20, end: 30 }] },
      { id: 'hdr', nav: false, items: [] },
      { id: 'r2', nav: true, items: [{ id: 'b1', start: 2, end: 8 }, { id: 'b2', start: 22, end: 28 }] },
    ];
    assert.equal(GanttPresentation.stepGridKey('ArrowDown', { rows: gridRows, row: gridRows[0], index: 1, isNavigable: r => r.nav, fallbackTime: 0 }).item.id, 'b2');
    assert.equal(GanttPresentation.stepGridKey('ArrowLeft', { rows: gridRows, row: gridRows[0], index: 1, isNavigable: r => r.nav, fallbackTime: 0 }).item.id, 'a1');
    assert.equal(GanttPresentation.stepGridKey('ArrowUp', { rows: gridRows, row: gridRows[0], index: 0, isNavigable: r => r.nav, fallbackTime: 0 }), null);

    // R3-A01: Point 4% padding + withInset=true (2px inset) locate/paint visibility contract
    const padBaseStart = PointGanttModel.instant('2026-10-12T08:00:00');
    const padBaseEnd = PointGanttModel.instant('2026-10-12T17:00:00');
    const padded = PointGanttModel.bounds(padBaseStart, padBaseEnd, true);
    assert.equal(padBaseStart - padded.start, (padBaseEnd - padBaseStart) * 0.04);
    assert.equal(padded.end - padBaseEnd, (padBaseEnd - padBaseStart) * 0.04);
    const dashVp = 1284;
    const dashWidth = dashVp * 2;
    const dashScale = dashWidth / (padded.end - padded.start);
    const dashCurLeft = 48;
    const dashRight = dashCurLeft + dashVp; // 1332
    const insetStart = padded.start + 1331.56 / dashScale;
    const insetEnd = insetStart + 100 / dashScale;
    const insetGeom = GanttPresentation.barGeometry(insetStart, insetEnd, padded.start, dashScale, true);
    assert.ok(insetGeom.rawX <= dashRight && insetGeom.x > dashRight);
    assert.equal(
      GanttPresentation.isBarPaintedInViewport(insetStart, insetEnd, dashCurLeft, dashRight, padded.start, dashScale, true),
      false,
    );
    assert.deepEqual(
      GanttPresentation.visiblePaintedItems([{ start: insetStart, end: insetEnd }], dashCurLeft, dashRight, padded.start, dashScale, true),
      [],
    );
    const scrolledLeft = Math.max(0, Math.min(dashWidth - dashVp, insetGeom.rawX - dashVp / 3));
    assert.equal(
      GanttPresentation.isBarPaintedInViewport(insetStart, insetEnd, scrolledLeft, scrolledLeft + dashVp, padded.start, dashScale, true),
      true,
    );
    assert.equal(
      GanttPresentation.visiblePaintedItems([{ start: insetStart, end: insetEnd }], scrolledLeft, scrolledLeft + dashVp, padded.start, dashScale, true).length,
      1,
    );
    const boundaryPointAt = padded.start + (dashRight + 12) / dashScale;
    assert.equal(
      PointGanttModel.visible([{ start: boundaryPointAt }], padded.start + dashCurLeft / dashScale, padded.start + dashRight / dashScale, dashScale).length,
      0,
    );
    assert.equal(
      PointGanttModel.visible([{ start: boundaryPointAt }], padded.start + scrolledLeft / dashScale, padded.start + (scrolledLeft + dashVp) / dashScale, dashScale).length,
      1,
    );
  }
}

async function runDashboardAndReplayContracts() {
  const Kit = await loadModule('shared/contract/kit.js');
  const DashboardContract = await loadModule('DashboardContract.js');
  const DashboardSession = await loadModule('DashboardSession.js');
  const CommandSession = await loadModule('shared/session/command-session.js');

  const hex48 = ref(0x1a2b3c);
  for (const kind of ['delivery', 'material', 'actual', 'downtime', 'external']) {
    const itemRef = `${kind}-${hex48}`;
    assert.equal(DashboardContract.isDashboardItemRef(itemRef), true);
    assert.equal(DashboardSession.context({ item_ref: itemRef }).selected, itemRef);
    assert.equal(Kit.ref48(itemRef), false);
  }
  assert.equal(Kit.ref48(hex48), true);
  for (const bad of [
    hex48,
    `candidate-${hex48}`,
    `delivery-${'A'.repeat(48)}`,
    `delivery-${'a'.repeat(47)}`,
    `delivery-${'a'.repeat(49)}`,
    null,
    123,
  ]) {
    assert.equal(DashboardContract.isDashboardItemRef(bad), false);
  }
  assert.throws(() => DashboardSession.context({ item_ref: hex48 }), (err) => Kit.isFailure(err));
  await assert.rejects(() => DashboardContract.detail(hex48, {}, undefined, null), (err) => Kit.isFailure(err));
  await assert.rejects(() => DashboardContract.list({}, null, hex48), (err) => Kit.isFailure(err));
  await assert.rejects(
    () => DashboardContract.list({}, null, `delivery-${hex48}`, `delivery-${ref(2)}`),
    (err) => Kit.isFailure(err),
  );
  assert.equal('LANE' in DashboardContract, false);

  for (const removed of ['REPLAY_WINDOW_MS', 'REPLAY_EXPIRED_MESSAGE', 'isReplayExpired', 'replayExpiredFailure']) {
    assert.equal(removed in CommandSession, false);
  }

  const ReactRuntime = (await loadModule('shared/runtime/react.js')).default;
  const savedReact = {
    useRef: ReactRuntime.useRef,
    useState: ReactRuntime.useState,
    useReducer: ReactRuntime.useReducer,
    useEffect: ReactRuntime.useEffect,
    useLayoutEffect: ReactRuntime.useLayoutEffect,
    useMemo: ReactRuntime.useMemo,
    useCallback: ReactRuntime.useCallback,
    useId: ReactRuntime.useId,
    createElement: ReactRuntime.createElement,
    Fragment: ReactRuntime.Fragment,
  };
  const savedWindowCrypto = globalThis.window && globalThis.window.crypto;

  const sameDeps = (prev, next) =>
    Array.isArray(prev) && Array.isArray(next) && prev.length === next.length && prev.every((v, i) => Object.is(v, next[i]));

  function mountHook(renderHook) {
    const slots = [];
    const cleanups = new Map();
    let cursor = 0;
    let idSeq = 0;
    let latest;
    const pendingEffects = [];

    ReactRuntime.useRef = initial => {
      const idx = cursor++;
      if (!(idx in slots)) slots[idx] = { current: initial };
      return slots[idx];
    };
    ReactRuntime.useState = initial => {
      const idx = cursor++;
      if (!(idx in slots)) slots[idx] = typeof initial === 'function' ? initial() : initial;
      const setState = next => {
        const value = typeof next === 'function' ? next(slots[idx]) : next;
        if (!Object.is(slots[idx], value)) {
          slots[idx] = value;
          render();
        }
      };
      return [slots[idx], setState];
    };
    ReactRuntime.useReducer = (reducer, initialArg, init) => {
      const idx = cursor++;
      if (!(idx in slots)) slots[idx] = typeof init === 'function' ? init(initialArg) : initialArg;
      const dispatch = action => {
        const value = reducer(slots[idx], action);
        if (!Object.is(slots[idx], value)) {
          slots[idx] = value;
          render();
        }
      };
      return [slots[idx], dispatch];
    };
    ReactRuntime.useMemo = (factory, deps) => {
      const idx = cursor++;
      const prev = slots[idx];
      if (!prev || !sameDeps(prev.deps, deps)) {
        slots[idx] = { value: factory(), deps };
      }
      return slots[idx].value;
    };
    ReactRuntime.useCallback = (fn, deps) => ReactRuntime.useMemo(() => fn, deps);
    const registerEffect = (effect, deps) => {
      const idx = cursor++;
      const prev = slots[idx];
      if (!prev || !sameDeps(prev.deps, deps)) {
        slots[idx] = { deps };
        pendingEffects.push([idx, effect]);
      }
    };
    ReactRuntime.useEffect = registerEffect;
    ReactRuntime.useLayoutEffect = registerEffect;
    ReactRuntime.useId = () => {
      const idx = cursor++;
      if (!(idx in slots)) slots[idx] = 'hook-id-' + ++idSeq;
      return slots[idx];
    };

    function render() {
      cursor = 0;
      const firstFrame = renderHook();
      latest = firstFrame;
      while (pendingEffects.length) {
        const [idx, effect] = pendingEffects.shift();
        const prevCleanup = cleanups.get(idx);
        if (typeof prevCleanup === 'function') prevCleanup();
        cleanups.set(idx, effect());
      }
      return firstFrame;
    }

    render();
    return {
      current: () => latest,
      rerender: render,
      unmount() {
        for (const cleanup of cleanups.values()) {
          if (typeof cleanup === 'function') cleanup();
        }
        cleanups.clear();
      },
    };
  }

  let mountedHook = null;
  let trialSessionHook = null;
  let exportHook = null;
  let ganttCenterHook = null;
  let trialOwnershipHook = null;
  let runHistoryHook = null;
  const savedLocation = globalThis.location;
  const savedFetch = globalThis.fetch;
  try {
    if (globalThis.window) globalThis.window.crypto = globalThis.crypto;
    // Wave 3C: pure in-memory CommandSession.useCommand sends { request_key, input } with sync re-entry latch,
    // emits rejection only on clean terminal rejections, preserves stale until includeStale: true, and clears cleanly.
    const sentCommands = [];
    let nextCmdResponder = null;
    const mockCommandApi = {
      command: (kind, action, entityRef, payload) => {
        sentCommands.push({ kind, action, entityRef, payload });
        return nextCmdResponder(payload);
      },
    };
    mountedHook = mountHook(() => CommandSession.useCommand(mockCommandApi));
    let resolveInflightCmd = null;
    nextCmdResponder = () =>
      new Promise((resolve, reject) => {
        resolveInflightCmd = { resolve, reject };
      });
    const firstCmdPromise = mountedHook
      .current()
      .submit('part', 'import', null, { preview_ref: ref(1), mode: 'import' });
    assert.equal(mountedHook.current().busy, true);
    assert.equal(mountedHook.current().phase, 'sending');
    // Concurrent submit while sending is synchronously blocked by ref latch
    await mountedHook.current().submit('part', 'import', null, { preview_ref: ref(2) });
    assert.equal(sentCommands.length, 1);
    assert.deepEqual(Object.keys(sentCommands[0].payload).sort(), ['input', 'request_key']);
    assert.equal(sentCommands[0].payload.request_key.startsWith('resource-'), true);
    resolveInflightCmd.reject(
      Kit.failure('页面信息已过期', { code: 'stale_write', status: 409, confirmedUncommitted: true }),
    );
    await firstCmdPromise;
    assert.equal(mountedHook.current().busy, false);
    assert.equal(mountedHook.current().phase, 'rejected');
    assert.equal(mountedHook.current().stale, true);
    assert.equal(mountedHook.current().revoked, true);
    assert.equal(mountedHook.current().rejection.previewRef, ref(1));
    assert.equal(mountedHook.current().clearRejection(), false);
    assert.equal(mountedHook.current().clearRejection({ includeStale: true }), true);
    assert.equal(mountedHook.current().phase, 'idle');

    // Unknown 503 outcome does not produce a terminal rejection; fresh retry generates a new request_key
    nextCmdResponder = async () => {
      throw Kit.failure('操作尚未收到结果', { code: 'service_unavailable', status: 503, confirmedUncommitted: false });
    };
    await mountedHook.current().submit('part', 'import', null, { preview_ref: ref(3) });
    assert.equal(mountedHook.current().phase, 'rejected');
    assert.equal(mountedHook.current().revoked, false);
    assert.equal(mountedHook.current().rejection, null);
    assert.equal(mountedHook.current().stale, false);
    assert.notEqual(sentCommands[1].payload.request_key, sentCommands[0].payload.request_key);
    assert.equal(mountedHook.current().clearRejection(), true);

    nextCmdResponder = async () => ({ ok: true, result: 'committed', receipt_ref: '9'.repeat(32), data: {} });
    await mountedHook.current().submit('part', 'import', null, { preview_ref: ref(4) });
    assert.equal(mountedHook.current().phase, 'done');
    assert.equal(mountedHook.current().error, null);
    assert.equal(mountedHook.current().reset(), true);
    assert.equal(mountedHook.current().phase, 'idle');

    // A11 + N06: TrialAdoptionAPI.sameDraft / previewSaveAndAdopt & TrialAdoptionState.useSession unify draft_revision & red/green checks
    const TrialAdoptionAPI = await loadModule('TrialAdoptionAPI.js');
    const TrialAdoptionState = await loadModule('TrialAdoptionState.js');
    const CalibrationAPI = await loadModule('CalibrationAPI.js');
    const PreviewSession = await loadModule('shared/session/preview-session.js');
    const Transport = await loadModule('shared/network/transport.js');
    const SystemRestoreStatus = await loadModule('SystemRestoreStatus.js');

    const draftOriginal = { draft_ref: ref(1), revision: 3, baseline: { plan_ref: ref(2), version: 2 } };
    const greenDraftPreview = {
      draft_ref: ref(1),
      draft_revision: 3,
      preview_ref: ref(701),
      baseline: { plan_ref: ref(2), version: 2 },
      validation: { can_adopt: true, issues: [] },
    };
    const redDraftPreview = {
      draft_ref: ref(1),
      draft_revision: 3,
      preview_ref: null,
      validation: { can_adopt: false, issues: [{ code: 'trial_conflict', message: '存在冲突' }] },
    };
    assert.equal(TrialAdoptionAPI.sameDraft(draftOriginal, greenDraftPreview), true);
    assert.equal(TrialAdoptionAPI.sameDraft(draftOriginal, { ...greenDraftPreview, draft_revision: 2 }), false);
    assert.equal(
      TrialAdoptionAPI.sameDraft(draftOriginal, {
        ...greenDraftPreview,
        baseline: { ...draftOriginal.baseline, version: 3 },
      }),
      false,
    );
    assert.equal(TrialAdoptionAPI.sameDraft(draftOriginal, redDraftPreview), true);
    assert.equal(TrialAdoptionAPI.sameDraft(draftOriginal, { ...redDraftPreview, draft_revision: 2 }), false);
    assert.equal(TrialAdoptionAPI.sameDraft(draftOriginal, { ...redDraftPreview, draft_ref: ref(99) }), false);
    assert.equal(TrialAdoptionAPI.sameDraft(draftOriginal, { ...greenDraftPreview, draft_ref: ref(99) }), false);

    globalThis.location = { origin: 'http://127.0.0.1' };
    const makeEnvelopeResponse = (data, sourceStamp) => ({
      ok: true,
      status: 200,
      headers: { get: name => (name.toLowerCase() === 'content-type' ? 'application/json; charset=utf-8' : null) },
      json: async () => ({
        ok: true,
        data,
        meta: sourceStamp
          ? { as_of: '2026-10-12T08:00:00', source_stamp: sourceStamp }
          : { as_of: '2026-10-12T08:00:00' },
      }),
    });
    const makeRawJsonResponse = payload => ({
      ok: true,
      status: 200,
      headers: { get: name => (name.toLowerCase() === 'content-type' ? 'application/json; charset=utf-8' : null) },
      json: async () => payload,
    });
    const makeErrorResponse = (status, code, message) => ({
      ok: false,
      status,
      headers: { get: name => (name.toLowerCase() === 'content-type' ? 'application/json; charset=utf-8' : null) },
      json: async () => ({
        ok: false,
        committed: false,
        status,
        error: {
          code,
          message,
          fields: [],
          retryable: status === 503,
          request_ref: '3'.repeat(32),
        },
      }),
    });
    const fetchLog = [];
    let nextFetchData = null;
    let nextFetchResponse = null;
    globalThis.fetch = async (target, init) => {
      fetchLog.push({ target: String(target), init });
      if (nextFetchResponse) {
        const res = nextFetchResponse;
        nextFetchResponse = null;
        return res;
      }
      return makeEnvelopeResponse(nextFetchData);
    };

    nextFetchData = greenDraftPreview;
    const greenOut = await TrialAdoptionAPI.previewSaveAndAdopt(draftOriginal);
    assert.equal(greenOut.draft_revision, 3);

    nextFetchData = redDraftPreview;
    const redOut = await TrialAdoptionAPI.previewSaveAndAdopt(draftOriginal);
    assert.equal(redOut.draft_revision, 3);
    assert.equal(redOut.preview_ref, null);
    assert.equal('baseline' in redOut, false);

    nextFetchData = { ...redDraftPreview, draft_revision: 2 };
    await assert.rejects(() => TrialAdoptionAPI.previewSaveAndAdopt(draftOriginal), err => Kit.isFailure(err));
    nextFetchData = { ...redDraftPreview, draft_ref: ref(99) };
    await assert.rejects(() => TrialAdoptionAPI.previewSaveAndAdopt(draftOriginal), err => Kit.isFailure(err));
    nextFetchData = { ...greenDraftPreview, draft_revision: 2 };
    await assert.rejects(() => TrialAdoptionAPI.previewSaveAndAdopt(draftOriginal), err => Kit.isFailure(err));

    // TrialAdoptionState.useSession uses TrialAdoptionAPI.sameDraft for both red-light (no baseline) & green previews
    let sessionProps = {
      data: {
        draft_ref: ref(1),
        revision: 3,
        status: 'editing',
        name: '草稿甲',
        baseline: { plan_ref: ref(2), version: 2 },
        task_count: 1,
      },
      open: true,
      setOpen: next => {
        sessionProps.open = next;
      },
      read: { loading: false, error: null },
      disabled: false,
      onAdopted: () => {},
      beforeOpen: async () => true,
      onReloadDraft: async () => sessionProps.data,
      onSyncParentDraft: () => false,
    };
    trialSessionHook = mountHook(() => TrialAdoptionState.useSession(sessionProps));
    nextFetchData = redDraftPreview;
    await trialSessionHook.current().inspect();
    assert.equal(trialSessionHook.current().preview !== null, true);
    assert.equal(trialSessionHook.current().preview.draft_revision, 3);
    // Real parent refresh sequence: old draft stays displayed while reading -> read finishes -> new draft published.
    sessionProps = {
      ...sessionProps,
      read: { loading: true, error: null },
    };
    trialSessionHook.rerender();
    assert.equal(trialSessionHook.current().preview !== null, true);
    assert.equal(trialSessionHook.current().preview.draft_revision, 3);
    sessionProps = {
      ...sessionProps,
      data: { ...sessionProps.data, revision: 4 },
      read: { loading: false, error: null },
    };
    assert.equal(trialSessionHook.rerender().preview, null);
    assert.equal(trialSessionHook.current().preview, null);

    nextFetchData = { ...greenDraftPreview, draft_revision: 4 };
    await trialSessionHook.current().inspect();
    assert.equal(trialSessionHook.current().preview !== null, true);
    assert.equal(trialSessionHook.current().preview.draft_revision, 4);
    sessionProps = {
      ...sessionProps,
      read: { loading: true, error: null },
    };
    trialSessionHook.rerender();
    assert.equal(trialSessionHook.current().preview !== null, true);
    assert.equal(trialSessionHook.current().preview.draft_revision, 4);
    sessionProps = {
      ...sessionProps,
      data: { ...sessionProps.data, revision: 5 },
      read: { loading: false, error: null },
    };
    assert.equal(trialSessionHook.rerender().preview, null);
    assert.equal(trialSessionHook.current().preview, null);

    // B3: transport.read enforces slimmed query envelope ({ok, data, meta:{as_of[,source_stamp]}})
    // and rejects legacy top-level/meta keys or malformed source_stamp
    nextFetchResponse = makeEnvelopeResponse({ pong: 1 }, '1,2,3');
    const stampedEnvelope = await Transport.read('/api/workbench/v1/dashboard');
    assert.deepEqual(Object.keys(stampedEnvelope).sort(), ['data', 'meta', 'ok']);
    assert.deepEqual(Object.keys(stampedEnvelope.meta).sort(), ['as_of', 'source_stamp']);
    assert.equal(stampedEnvelope.meta.source_stamp, '1,2,3');

    for (const badPayload of [
      { ok: true, schema_version: 1, data: {}, meta: { as_of: '2026-10-12T08:00:00' } },
      { ok: true, data: {}, warnings: [], meta: { as_of: '2026-10-12T08:00:00' } },
      { ok: true, data: {}, meta: { as_of: '2026-10-12T08:00:00', source: 'production' } },
      { ok: true, data: {}, meta: { as_of: '2026-10-12T08:00:00', source_stamp: '' } },
      { ok: true, data: {}, meta: { as_of: '2026-10-12T08:00:00', source_stamp: '中文戳' } },
      { ok: true, data: {}, meta: { as_of: '2026-10-12T08:00:00', source_stamp: 'a'.repeat(257) } },
    ]) {
      nextFetchResponse = makeRawJsonResponse(badPayload);
      await assert.rejects(
        () => Transport.read('/api/workbench/v1/dashboard'),
        err => Kit.isFailure(err) && err.code === 'invalid_response',
      );
    }

    // B3: SystemRestoreStatus.envelope() & host() accept slimmed maintenance envelope and reject mismatches
    const restoreHostEnvelope = {
      ok: true,
      data: { kind: 'restore_host', host: { state: 'ready', operations_available: true } },
      meta: { result_source: 'external_maintenance_journal' },
    };
    assert.equal(SystemRestoreStatus.envelope(restoreHostEnvelope), restoreHostEnvelope.data);
    assert.equal(SystemRestoreStatus.host(restoreHostEnvelope), restoreHostEnvelope.data.host);
    for (const badRestore of [
      { ...restoreHostEnvelope, ok: false },
      { ...restoreHostEnvelope, meta: { result_source: 'database' } },
      { ok: true, data: restoreHostEnvelope.data },
      { ok: true, data: null, meta: { result_source: 'external_maintenance_journal' } },
    ]) {
      assert.throws(() => SystemRestoreStatus.envelope(badRestore), err => Kit.isFailure(err));
    }
    assert.throws(
      () =>
        SystemRestoreStatus.host({
          ok: true,
          data: { kind: 'file_operation', host: {} },
          meta: { result_source: 'external_maintenance_journal' },
        }),
      err => Kit.isFailure(err),
    );

    // K09 + B3: CalibrationAPI.detail requires as_of + source_stamp, rejects retired unbound_page / unbound_size
    // before network dispatch, and encodes valid excluded_page / excluded_size / sample_ref
    const calStampQuery = { as_of: '2026-10-12T08:00:00', source_stamp: '1,2,3,4,5,6' };
    const fetchCountBeforeCal = fetchLog.length;
    await assert.rejects(
      () => CalibrationAPI.detail(ref(1), { as_of: '2026-10-12T08:00:00' }, undefined, {}),
      err => Kit.isFailure(err),
    );
    await assert.rejects(
      () => CalibrationAPI.detail(ref(1), { source_stamp: '1,2,3,4,5,6' }, undefined, {}),
      err => Kit.isFailure(err),
    );
    await assert.rejects(
      () => CalibrationAPI.detail(ref(1), calStampQuery, undefined, { unbound_page: 1 }),
      err => Kit.isFailure(err),
    );
    await assert.rejects(
      () => CalibrationAPI.detail(ref(1), calStampQuery, undefined, { unbound_size: 20 }),
      err => Kit.isFailure(err),
    );
    assert.equal(fetchLog.length, fetchCountBeforeCal);
    nextFetchData = { suggestion: { suggestion_ref: ref(1) } };
    await CalibrationAPI.detail(ref(1), calStampQuery, undefined, {
      excluded_page: 2,
      excluded_size: 10,
      sample_ref: ref(9),
    });
    assert.equal(fetchLog.length, fetchCountBeforeCal + 1);
    const calUrl = new URL(fetchLog.at(-1).target);
    assert.equal(calUrl.searchParams.get('as_of'), '2026-10-12T08:00:00');
    assert.equal(calUrl.searchParams.get('source_stamp'), '1,2,3,4,5,6');
    assert.equal(calUrl.searchParams.get('excluded_page'), '2');
    assert.equal(calUrl.searchParams.get('excluded_size'), '10');
    assert.equal(calUrl.searchParams.get('sample_ref'), ref(9));
    assert.equal(calUrl.searchParams.has('unbound_page'), false);
    assert.equal(calUrl.searchParams.has('unbound_size'), false);
    assert.deepEqual(
      Array.from(calUrl.searchParams.keys()).sort(),
      ['as_of', 'deviation', 'direction', 'excluded_page', 'excluded_size', 'page', 'sample_ref', 'size', 'sort', 'source_stamp', 'status'],
    );

    // UI-06 + N07: useOneStepExport validates X-Workbench-Row-Count (preserving 0, rejecting missing/empty/invalid before save),
    // ignores late/cancelled arrivals, and releases busy/current before invoking onDone so host callback errors are not swallowed
    const makeExportDownload = (filename, rowCountHeader) => ({
      filename,
      header: name => (name.toLowerCase() === 'x-workbench-row-count' ? rowCountHeader : null),
    });
    exportHook = mountHook(() => PreviewSession.useOneStepExport());
    let savedDownloads = [];
    let doneNotices = [];
    await exportHook.current().start({
      attempt: async () => makeExportDownload('zero.csv', '0'),
      save: dl => {
        savedDownloads.push(dl.filename);
        return dl.filename;
      },
      onDone: notice => doneNotices.push(notice),
    });
    assert.deepEqual(savedDownloads, ['zero.csv']);
    assert.equal(doneNotices.length, 1);
    assert.ok(doneNotices[0].message.includes('zero.csv') && doneNotices[0].message.includes('0 条'));
    assert.equal(exportHook.current().busy, false);
    assert.equal(exportHook.current().error, null);

    await exportHook.current().start({
      attempt: async () => makeExportDownload('three.xlsx', '3'),
      save: dl => {
        savedDownloads.push(dl.filename);
        return dl.filename;
      },
      onDone: notice => doneNotices.push(notice),
    });
    assert.deepEqual(savedDownloads, ['zero.csv', 'three.xlsx']);
    assert.equal(doneNotices.length, 2);
    assert.ok(doneNotices[1].message.includes('three.xlsx') && doneNotices[1].message.includes('3 条'));
    assert.equal(exportHook.current().busy, false);
    assert.equal(exportHook.current().error, null);

    for (const badHeader of [null, '', '-1', '01', 'abc', '9007199254740992']) {
      const beforeSaves = savedDownloads.length;
      const beforeDone = doneNotices.length;
      await exportHook.current().start({
        attempt: async () => makeExportDownload('bad.csv', badHeader),
        save: dl => {
          savedDownloads.push(dl.filename);
          return dl.filename;
        },
        onDone: notice => doneNotices.push(notice),
      });
      assert.equal(savedDownloads.length, beforeSaves);
      assert.equal(doneNotices.length, beforeDone);
      assert.equal(exportHook.current().busy, false);
      assert.equal(Kit.isFailure(exportHook.current().error), true);
    }

    // Late/cancelled download must not save, set error, or invoke onDone (even if header is missing)
    let resolveLateExport = null;
    const beforeLateSaves = savedDownloads.length;
    const beforeLateDone = doneNotices.length;
    const lateExportPromise = exportHook.current().start({
      attempt: () =>
        new Promise(resolve => {
          resolveLateExport = resolve;
        }),
      save: dl => {
        savedDownloads.push(dl.filename);
        return dl.filename;
      },
      onDone: notice => doneNotices.push(notice),
    });
    assert.equal(exportHook.current().busy, true);
    exportHook.current().cancel();
    assert.equal(exportHook.current().busy, false);
    resolveLateExport(makeExportDownload('late.csv', null));
    await lateExportPromise;
    assert.equal(savedDownloads.length, beforeLateSaves);
    assert.equal(doneNotices.length, beforeLateDone);
    assert.equal(exportHook.current().busy, false);
    assert.equal(exportHook.current().error, null);

    // Late/cancelled download with valid row-count header must also never save, set error, or invoke onDone
    let resolveLateValidExport = null;
    const beforeLateValidSaves = savedDownloads.length;
    const beforeLateValidDone = doneNotices.length;
    const lateValidExportPromise = exportHook.current().start({
      attempt: () =>
        new Promise(resolve => {
          resolveLateValidExport = resolve;
        }),
      save: dl => {
        savedDownloads.push(dl.filename);
        return dl.filename;
      },
      onDone: notice => doneNotices.push(notice),
    });
    assert.equal(exportHook.current().busy, true);
    exportHook.current().cancel();
    assert.equal(exportHook.current().busy, false);
    resolveLateValidExport(makeExportDownload('late_valid.csv', '3'));
    await lateValidExportPromise;
    assert.equal(savedDownloads.length, beforeLateValidSaves);
    assert.equal(doneNotices.length, beforeLateValidDone);
    assert.equal(exportHook.current().busy, false);
    assert.equal(exportHook.current().error, null);

    await assert.rejects(
      () =>
        exportHook.current().start({
          attempt: async () => makeExportDownload('out.csv', '3'),
          save: dl => dl.filename,
          onDone: () => {
            throw new Error('host-callback-error');
          },
        }),
      err => err instanceof Error && err.message === 'host-callback-error',
    );
    assert.equal(exportHook.current().busy, false);
    assert.equal(exportHook.current().error, null);

    // N08.2: shared/session/query.js useReadSeq reference handoff, dual instances, and unmount/remount reset
    const QuerySession = await loadModule('shared/session/query.js');
    const seqObjA = { id: 'A' };
    const seqObjB = { id: 'B' };
    let seqPrimary = null;
    let seqSecondary = null;
    const readSeqHook = mountHook(() => ({
      primary: QuerySession.useReadSeq(seqPrimary),
      secondary: QuerySession.useReadSeq(seqSecondary),
    }));
    try {
      assert.deepEqual(readSeqHook.current(), { primary: null, secondary: null });
      seqPrimary = seqObjA;
      seqSecondary = seqObjA;
      readSeqHook.rerender();
      assert.deepEqual(readSeqHook.current(), { primary: 1, secondary: 1 });
      // Same reference does not increment
      readSeqHook.rerender();
      assert.deepEqual(readSeqHook.current(), { primary: 1, secondary: 1 });
      // Null returns null without resetting internal sequence; secondary remains independent
      seqPrimary = null;
      readSeqHook.rerender();
      assert.deepEqual(readSeqHook.current(), { primary: null, secondary: 1 });
      // Returning to same reference A resumes 1; new reference B increments to 2
      seqPrimary = seqObjA;
      readSeqHook.rerender();
      assert.deepEqual(readSeqHook.current(), { primary: 1, secondary: 1 });
      seqPrimary = seqObjB;
      readSeqHook.rerender();
      assert.deepEqual(readSeqHook.current(), { primary: 2, secondary: 1 });
      seqSecondary = seqObjB;
      readSeqHook.rerender();
      assert.deepEqual(readSeqHook.current(), { primary: 2, secondary: 2 });
    } finally {
      readSeqHook.unmount();
    }
    // Unmount + remount resets counter back to 1
    let remountInput = seqObjA;
    const remountSeqHook = mountHook(() => QuerySession.useReadSeq(remountInput));
    try {
      assert.equal(remountSeqHook.current(), 1);
      remountInput = seqObjB;
      remountSeqHook.rerender();
      assert.equal(remountSeqHook.current(), 2);
    } finally {
      remountSeqHook.unmount();
    }

    // R1-A05 + R2-A01 + R2-N01: GanttViewport.useGanttCenter preserves center time across right-edge widening,
    // mid-track widening, label-width breakpoint shifts, fit-to-full-track, printing freeze/restore, and canLocate() layout alignment
    const GanttViewport = await loadModule('GanttViewport.js');
    const boardNode = { clientWidth: 900, scrollLeft: 1360 };
    const boardRef = { current: boardNode };
    let syncedLeft = null;
    let centerGeom = {
      containerWidth: 900,
      viewport: GanttViewport.trackViewport(900, 220),
      trackWidth: 2040,
      start: 0,
      end: 1000,
      printing: false,
    };
    ganttCenterHook = mountHook(() =>
      GanttViewport.useGanttCenter(boardRef, centerGeom, node => {
        syncedLeft = node.scrollLeft;
      }),
    );
    const centerOf = () =>
      GanttViewport.centerTimeAt({
        scrollLeft: boardNode.scrollLeft,
        viewport: centerGeom.viewport,
        trackWidth: centerGeom.trackWidth,
        start: centerGeom.start,
        end: centerGeom.end,
      });
    const visibleTimeRange = () => {
      const span = centerGeom.end - centerGeom.start;
      return [
        centerGeom.start + (boardNode.scrollLeft / centerGeom.trackWidth) * span,
        centerGeom.start + ((boardNode.scrollLeft + centerGeom.viewport) / centerGeom.trackWidth) * span,
      ];
    };

    // 1) Right-edge widening (1366 -> 1920): browser clamps scrollLeft before new trackWidth commits;
    // record() rejects the stale-clientWidth scroll and layout effect restores exact right-edge centerTime
    const rightEdgeCenter = centerOf();
    assert.ok(Math.abs(rightEdgeCenter - (1700 / 2040) * 1000) < 1e-6);
    assert.equal(ganttCenterHook.current().canLocate(), true);
    boardNode.clientWidth = 1460;
    boardNode.scrollLeft = 800;
    assert.equal(ganttCenterHook.current().canLocate(), false);
    ganttCenterHook.current().record();
    centerGeom = {
      ...centerGeom,
      containerWidth: 1460,
      viewport: GanttViewport.trackViewport(1460, 220),
      trackWidth: 3720,
    };
    ganttCenterHook.rerender();
    assert.equal(ganttCenterHook.current().canLocate(), true);
    assert.ok(Math.abs(boardNode.scrollLeft - 2480) < 0.5);
    assert.ok(Math.abs(syncedLeft - boardNode.scrollLeft) < 1e-6);
    assert.ok(Math.abs(centerOf() - rightEdgeCenter) < 1e-6);
    const [rightVisStart, rightVisEnd] = visibleTimeRange();
    assert.ok(rightVisStart < rightEdgeCenter && rightEdgeCenter < rightVisEnd);

    // 2) Mid-track widening: explicit user scroll updates stable center, then widening restores exact centerTime
    boardNode.clientWidth = 900;
    boardNode.scrollLeft = 500;
    centerGeom = {
      ...centerGeom,
      containerWidth: 900,
      viewport: GanttViewport.trackViewport(900, 220),
      trackWidth: 2040,
    };
    ganttCenterHook.rerender();
    boardNode.scrollLeft = 500;
    ganttCenterHook.current().record();
    const midCenter = centerOf();
    boardNode.clientWidth = 1400;
    boardNode.scrollLeft = 200;
    ganttCenterHook.current().record();
    centerGeom = {
      ...centerGeom,
      containerWidth: 1400,
      viewport: GanttViewport.trackViewport(1400, 220),
      trackWidth: 3540,
    };
    ganttCenterHook.rerender();
    const expectedMidLeft = GanttViewport.scrollLeftForCenterTime({
      centerTime: midCenter,
      viewport: centerGeom.viewport,
      trackWidth: centerGeom.trackWidth,
      start: 0,
      end: 1000,
    });
    assert.ok(Math.abs(boardNode.scrollLeft - expectedMidLeft) < 0.5);
    assert.ok(Math.abs(syncedLeft - boardNode.scrollLeft) < 1e-6);
    assert.ok(Math.abs(centerOf() - midCenter) < 1e-6);

    // 3) Crossing label-width threshold: container widens (980 -> 1040) while label column jumps (180 -> 260),
    // shrinking net track viewport (800 -> 780) without drifting centerTime
    boardNode.clientWidth = 980;
    centerGeom = {
      ...centerGeom,
      containerWidth: 980,
      viewport: GanttViewport.trackViewport(980, 180),
      trackWidth: 2400,
    };
    ganttCenterHook.rerender();
    boardNode.scrollLeft = 600;
    ganttCenterHook.current().record();
    const thresholdCenter = centerOf();
    boardNode.clientWidth = 1040;
    boardNode.scrollLeft = 580;
    ganttCenterHook.current().record();
    centerGeom = {
      ...centerGeom,
      containerWidth: 1040,
      viewport: GanttViewport.trackViewport(1040, 260),
      trackWidth: 2340,
    };
    ganttCenterHook.rerender();
    assert.ok(Math.abs(boardNode.scrollLeft - 585) < 0.5);
    assert.ok(Math.abs(syncedLeft - boardNode.scrollLeft) < 1e-6);
    assert.ok(Math.abs(centerOf() - thresholdCenter) < 1e-6);

    // Printing freezes centerTime and blocks canLocate() even if scrollLeft mutates during print, then restores on exit
    centerGeom = { ...centerGeom, printing: true };
    ganttCenterHook.rerender();
    assert.equal(ganttCenterHook.current().canLocate(), false);
    boardNode.scrollLeft = 0;
    ganttCenterHook.current().record();
    centerGeom = { ...centerGeom, printing: false };
    ganttCenterHook.rerender();
    assert.equal(ganttCenterHook.current().canLocate(), true);
    assert.ok(Math.abs(boardNode.scrollLeft - 585) < 0.5);
    assert.ok(Math.abs(centerOf() - thresholdCenter) < 1e-6);

    // 4) Fit-to-full-track (trackWidth === viewport): scrollLeft clamps cleanly to 0 and stays 0 on further widening
    centerGeom = { ...centerGeom, trackWidth: centerGeom.viewport };
    ganttCenterHook.rerender();
    assert.equal(boardNode.scrollLeft, 0);
    assert.equal(centerOf(), 500);
    boardNode.clientWidth = 1400;
    centerGeom = {
      ...centerGeom,
      containerWidth: 1400,
      viewport: GanttViewport.trackViewport(1400, 260),
      trackWidth: GanttViewport.trackViewport(1400, 260),
    };
    ganttCenterHook.rerender();
    assert.equal(boardNode.scrollLeft, 0);
    assert.equal(centerOf(), 500);

    // 5) R2-A01 canLocate() drawer-open locate contract: narrowing clientWidth before containerWidth commits returns
    // canLocate() === false so caller defers locate; after containerWidth commits, locate + record() commits target
    // without snapping back to old 0, and subsequent drawer toggle / user scroll-away preserves current center
    boardNode.clientWidth = 1644;
    boardNode.scrollLeft = 0;
    centerGeom = {
      containerWidth: 1644,
      viewport: GanttViewport.trackViewport(1644, 220),
      trackWidth: GanttViewport.trackViewport(1644, 220) * 4,
      start: 0,
      end: 1000,
      printing: false,
    };
    ganttCenterHook.rerender();
    boardNode.scrollLeft = 0;
    ganttCenterHook.current().record();
    assert.equal(ganttCenterHook.current().canLocate(), true);
    // Drawer opens -> DOM shrinks immediately to 1312 before React containerWidth commits
    boardNode.clientWidth = 1312;
    assert.equal(ganttCenterHook.current().canLocate(), false);
    // ResizeObserver commits narrowed geometry -> canLocate() becomes true, then caller executes deferred locate
    centerGeom = {
      ...centerGeom,
      containerWidth: 1312,
      viewport: GanttViewport.trackViewport(1312, 220),
      trackWidth: GanttViewport.trackViewport(1312, 220) * 4,
    };
    ganttCenterHook.rerender();
    assert.equal(ganttCenterHook.current().canLocate(), true);
    const locatedLeft = GanttViewport.scrollLeftForInterval({
      itemStart: 860,
      itemEnd: 920,
      viewport: centerGeom.viewport,
      trackWidth: centerGeom.trackWidth,
      start: centerGeom.start,
      end: centerGeom.end,
    });
    assert.ok(locatedLeft > 0);
    boardNode.scrollLeft = locatedLeft;
    ganttCenterHook.current().record();
    const locatedCenter = centerOf();
    const [locVisStart, locVisEnd] = visibleTimeRange();
    assert.ok(locVisStart <= 860 && 920 <= locVisEnd);
    // Pure drawer close / widening (1312 -> 1644) keeps locatedCenter (never pulled back to old 0)
    boardNode.clientWidth = 1644;
    boardNode.scrollLeft = Math.min(boardNode.scrollLeft, centerGeom.trackWidth - GanttViewport.trackViewport(1644, 220));
    ganttCenterHook.current().record();
    centerGeom = {
      ...centerGeom,
      containerWidth: 1644,
      viewport: GanttViewport.trackViewport(1644, 220),
      trackWidth: GanttViewport.trackViewport(1644, 220) * 4,
    };
    ganttCenterHook.rerender();
    assert.ok(boardNode.scrollLeft > 0);
    assert.ok(Math.abs(syncedLeft - boardNode.scrollLeft) < 1e-6);
    assert.ok(Math.abs(centerOf() - locatedCenter) < 1e-6);
    // User manually scrolls away from located target; subsequent drawer toggle preserves userCenter (never snaps back)
    boardNode.scrollLeft = 400;
    ganttCenterHook.current().record();
    const userCenter = centerOf();
    assert.ok(Math.abs(userCenter - locatedCenter) > 100);
    boardNode.clientWidth = 1312;
    centerGeom = {
      ...centerGeom,
      containerWidth: 1312,
      viewport: GanttViewport.trackViewport(1312, 220),
      trackWidth: GanttViewport.trackViewport(1312, 220) * 4,
    };
    ganttCenterHook.rerender();
    assert.ok(Math.abs(syncedLeft - boardNode.scrollLeft) < 1e-6);
    assert.ok(Math.abs(centerOf() - userCenter) < 1e-6);

    // R2-A02: TrialSession.useCommands + TrialEditSession.useTrialEditSession + WorkbenchGuards command ownership
    const TrialSession = await loadModule('TrialSession.js');
    const TrialEditSession = await loadModule('TrialEditSession.js');
    const WorkbenchGuards = await loadModule('WorkbenchGuards.js');
    const trialDraftRef = ref(301);
    const trialTaskRef = ref(302);
    const trialMach1 = ref(310);
    const trialMach2 = ref(311);
    const trialOpRes = ref(312);
    const trialTask = {
      task_ref: trialTaskRef,
      operation_ref: ref(303),
      row_ref: ref(304),
      original: { row_ref: ref(305) },
      source: 'internal',
      machine_ref: trialMach1,
      operator_ref: trialOpRes,
      start: '2026-10-12T08:00:00',
      edit_context: { can_change: true, pause_constraint: null },
    };
    const trialDraftData = {
      draft_ref: trialDraftRef,
      revision: 1,
      status: 'editing',
      tasks: [trialTask],
      baseline_freshness: { current_official: { version: 2 } },
    };
    const editGuardOwner = 'trial-edit-ownership-test';
    trialOwnershipHook = mountHook(() => {
      const commands = TrialSession.useCommands(() => {}, 'draft:' + trialDraftRef);
      const editSession = TrialEditSession.useTrialEditSession({
        data: trialDraftData,
        commands,
        guardOwner: editGuardOwner,
      });
      return { commands, editSession };
    });

    const makeCommandReceiptResponse = (result, data) => ({
      ok: true,
      status: 200,
      headers: { get: name => (name.toLowerCase() === 'content-type' ? 'application/json; charset=utf-8' : null) },
      json: async () => ({
        ok: true,
        result,
        receipt_ref: '4'.repeat(32),
        data,
      }),
    });

    // R3-N01 + Wave 3C: Open editor with zero edits -> submit(trialTask) in-flight (ownBusy/dirty=true, localDirty=false) ->
    // 503 service_unavailable releases busy/dirty cleanly without locking leaving, then resubmission sends fresh request_key & succeeds
    trialOwnershipHook.current().editSession.open(trialTask);
    assert.equal(trialOwnershipHook.current().editSession.localDirty, false);
    let resolveZeroSubmit = null;
    nextFetchResponse = new Promise(resolve => {
      resolveZeroSubmit = resolve;
    });
    const zeroSubmitPromise = trialOwnershipHook.current().editSession.submit(trialTask);
    assert.equal(trialOwnershipHook.current().editSession.ownBusy, true);
    assert.equal(trialOwnershipHook.current().editSession.dirty, true);
    assert.equal(trialOwnershipHook.current().editSession.localDirty, false);
    const firstSubmitReq = fetchLog[fetchLog.length - 1];
    const firstSubmitBody = JSON.parse(firstSubmitReq.init.body);
    assert.deepEqual(Object.keys(firstSubmitBody).sort(), ['input', 'request_key']);
    assert.equal(firstSubmitBody.input.expected_draft_revision, 1);
    assert.equal(firstSubmitBody.input.expected_plan_version, 2);
    resolveZeroSubmit(makeErrorResponse(503, 'service_unavailable', '系统维护中'));
    const zeroSubmitOk = await zeroSubmitPromise;
    assert.equal(zeroSubmitOk, false);
    assert.equal(trialOwnershipHook.current().editSession.ownBusy, false);
    assert.equal(trialOwnershipHook.current().editSession.localDirty, false);
    assert.equal(trialOwnershipHook.current().editSession.dirty, false);
    assert.equal(trialOwnershipHook.current().editSession.ownError.code, 'service_unavailable');
    assert.equal(trialOwnershipHook.current().editSession.ownError.confirmedUncommitted, false);
    assert.equal(trialOwnershipHook.current().commands.rejection, null);
    assert.equal(WorkbenchGuards.hasDirty(), false);
    assert.equal(await WorkbenchGuards.confirmLeave({ owner: editGuardOwner }), true);
    nextFetchResponse = makeCommandReceiptResponse('unchanged', {
      draft_ref: trialDraftRef,
      revision: 1,
      status: 'editing',
      cascaded_successor_count: 0,
    });
    const beforeRetry = fetchLog.length;
    const retryOwnOk = await trialOwnershipHook.current().editSession.submit(trialTask);
    assert.equal(retryOwnOk, true);
    assert.equal(fetchLog.length, beforeRetry + 1);
    const retryReq = fetchLog[beforeRetry];
    const retryBody = JSON.parse(retryReq.init.body);
    assert.equal(retryReq.target, firstSubmitReq.target);
    assert.deepEqual(retryBody.input, firstSubmitBody.input);
    assert.notEqual(retryBody.request_key, firstSubmitBody.request_key);
    assert.equal(trialOwnershipHook.current().editSession.ownBusy, false);
    assert.equal(trialOwnershipHook.current().editSession.dirty, false);
    assert.equal(trialOwnershipHook.current().editSession.ownError, null);
    assert.equal(WorkbenchGuards.hasDirty(), false);
    assert.equal(await WorkbenchGuards.confirmLeave({ owner: editGuardOwner }), true);

    // ① Open editor with zero edits + discard 503 service_unavailable -> editor stays clean & does not claim discard
    trialOwnershipHook.current().editSession.open(trialTask);
    nextFetchResponse = makeErrorResponse(503, 'service_unavailable', '系统维护中');
    const discardZeroOk = await trialOwnershipHook
      .current()
      .commands.execute({ action: 'discard', draft_ref: trialDraftRef, input: { confirm: true } });
    assert.equal(discardZeroOk, false);
    assert.equal(trialOwnershipHook.current().editSession.localDirty, false);
    assert.equal(trialOwnershipHook.current().editSession.dirty, false);
    assert.equal(trialOwnershipHook.current().editSession.ownError, null);
    assert.equal(trialOwnershipHook.current().commands.activeIntent.action, 'discard');
    assert.equal(WorkbenchGuards.hasDirty(), false);
    assert.equal(await WorkbenchGuards.confirmLeave({ owner: editGuardOwner }), true);
    trialOwnershipHook.current().commands.clearRejection();

    // ② Task change 422 confirmedUncommitted -> activeIntent stays 'change', rejection & editSession.ownError set
    nextFetchResponse = makeErrorResponse(422, 'calendar_unproven', '当前时段未排班');
    const change422Ok = await trialOwnershipHook.current().editSession.submit(trialTask);
    assert.equal(change422Ok, false);
    assert.equal(trialOwnershipHook.current().commands.activeIntent.action, 'change');
    assert.equal(trialOwnershipHook.current().commands.activeIntent.input.task_ref, trialTaskRef);
    assert.notEqual(trialOwnershipHook.current().commands.rejection, null);
    assert.notEqual(trialOwnershipHook.current().editSession.ownError, null);
    assert.equal(trialOwnershipHook.current().editSession.ownError.confirmedUncommitted, true);
    assert.equal(trialOwnershipHook.current().editSession.ownError.code, 'calendar_unproven');
    trialOwnershipHook.current().commands.clearRejection();
    assert.equal(trialOwnershipHook.current().commands.activeIntent, null);
    assert.equal(trialOwnershipHook.current().commands.rejection, null);
    assert.equal(trialOwnershipHook.current().editSession.ownError, null);

    // ③ Real field edit in editor + discard 503 -> localDirty=true, guard prompt reflects local edit only
    trialOwnershipHook.current().editSession.updateForm({
      ...trialOwnershipHook.current().editSession.session.form,
      machine_ref: trialMach2,
    });
    nextFetchResponse = makeErrorResponse(503, 'service_unavailable', '系统维护中');
    const discardDirtyOk = await trialOwnershipHook
      .current()
      .commands.execute({ action: 'discard', draft_ref: trialDraftRef, input: { confirm: true } });
    assert.equal(discardDirtyOk, false);
    assert.equal(trialOwnershipHook.current().commands.activeIntent.action, 'discard');
    assert.equal(trialOwnershipHook.current().editSession.localDirty, true);
    assert.equal(trialOwnershipHook.current().editSession.dirty, true);
    assert.equal(trialOwnershipHook.current().editSession.ownError, null);
    const leavePending = WorkbenchGuards.confirmLeave({ owner: editGuardOwner });
    const promptNow = WorkbenchGuards.getPrompt();
    assert.ok(promptNow !== null);
    assert.deepEqual(promptNow.messages, ['试调工序的设备、人员、开工或顺延选择尚未保存。']);
    WorkbenchGuards.resolvePrompt(promptNow.id, false);
    assert.equal(await leavePending, false);
    trialOwnershipHook.current().commands.clearRejection();

    // Wave 3C-①: DecisionHistoryAPI accepts plan:<48hex> & run:<48hex>, rejects retired adoption prefix and short hex
    const DecisionHistoryAPI = await loadModule('DecisionHistoryAPI.js');
    const planEntryRef = 'plan:' + ref(401);
    const runEntryRef = 'run:' + ref(402);
    const retiredAdoption32 = 'adoption:' + 'a'.repeat(32);
    const retiredAdoption48 = 'adoption:' + ref(403);
    assert.equal(DecisionHistoryAPI.scope({ selected_entry_ref: planEntryRef }).selected_entry_ref, planEntryRef);
    assert.equal(DecisionHistoryAPI.scope({ selected_entry_ref: runEntryRef }).selected_entry_ref, runEntryRef);
    assert.equal(
      DecisionHistoryAPI.context({ query: { selected_entry_ref: planEntryRef } }).selected_entry_ref,
      planEntryRef,
    );
    assert.equal(
      DecisionHistoryAPI.context({
        query: { selected_entry_ref: planEntryRef },
        selected_entry_ref: planEntryRef,
      }).selected_entry_ref,
      planEntryRef,
    );
    for (const badEntryRef of [retiredAdoption32, retiredAdoption48, 'plan:' + 'a'.repeat(32), 'plan:' + 'A'.repeat(48)]) {
      assert.throws(() => DecisionHistoryAPI.scope({ selected_entry_ref: badEntryRef }), err => Kit.isFailure(err));
      assert.throws(
        () => DecisionHistoryAPI.context({ query: { selected_entry_ref: null }, selected_entry_ref: badEntryRef }),
        err => Kit.isFailure(err),
      );
    }

    // Wave 3C-②: RunJobAPI.accept sends only { input_ref, request_key } and accepts receipts without replayed
    const RunJobAPI = await loadModule('RunJobAPI.js');
    const runInputRef = ref(410);
    const runJobRef = ref(411);
    const runReqKey = 'run-' + '2'.repeat(48);
    nextFetchResponse = makeRawJsonResponse({
      ok: true,
      result: 'accepted',
      run_ref: runJobRef,
      receipt_ref: '5'.repeat(32),
    });
    const beforeRunAccept = fetchLog.length;
    const acceptedRun = await RunJobAPI.accept(runInputRef, runReqKey);
    assert.equal(acceptedRun.result, 'accepted');
    assert.equal(acceptedRun.run_ref, runJobRef);
    assert.equal('replayed' in acceptedRun, false);
    const runAcceptBody = JSON.parse(fetchLog[beforeRunAccept].init.body);
    assert.deepEqual(runAcceptBody, { input_ref: runInputRef, request_key: runReqKey });
    nextFetchResponse = makeRawJsonResponse({ ok: true, result: 'committed', run_ref: runJobRef, receipt_ref: '5'.repeat(32) });
    await assert.rejects(() => RunJobAPI.accept(runInputRef, runReqKey), err => Kit.isFailure(err));
    assert.equal(RunJobAPI.terminal({ state: 'running' }), false);
    assert.equal(RunJobAPI.terminal({ state: 'complete' }), true);
    assert.equal(RunJobAPI.terminal({ state: 'failed' }), true);

    // Wave 3C-③: RunHistoryWorkspace session banner navigates directly to 'run', while persisted catalog runs ('complete' / 'partial') open in 'analysis'
    const RunHistoryAPI = await loadModule('RunHistoryAPI.js');
    const WorkbenchFormat = await loadModule('WorkbenchFormat.js');
    const esbuild = require(path.resolve(__dirname, '../../vendor/node_modules/esbuild'));
    ReactRuntime.Fragment = Symbol('Fragment');
    ReactRuntime.createElement = (type, props, ...children) => ({
      type,
      props: { ...(props || {}), children },
    });
    const BannerStub = () => null;
    const TableStub = () => null;
    const StubCtrl = () => null;
    const rhCompiled = esbuild.transformSync(
      fs.readFileSync(path.join(APP_DIR, 'RunHistoryWorkspace.jsx'), 'utf8'),
      {
        loader: 'jsx',
        format: 'cjs',
        jsxFactory: 'React.createElement',
        jsxFragment: 'React.Fragment',
        charset: 'utf8',
      },
    ).code;
    const rhExports = {};
    const rhModule = { exports: rhExports };
    const rhDeps = {
      './shared/runtime/react.js': { __esModule: true, default: ReactRuntime },
      './RunHistoryAPI.js': { __esModule: true, default: RunHistoryAPI.default },
      './RunHistoryControls.jsx': {
        __esModule: true,
        default: {
          Button: StubCtrl,
          ErrorBox: StubCtrl,
          Filters: StubCtrl,
          SessionBanner: BannerStub,
          Table: TableStub,
          Pager: StubCtrl,
        },
      },
      './shared/session/query.js': { __esModule: true, ...QuerySession },
      './WorkbenchPageContext.jsx': {
        __esModule: true,
        default: { usePageLocate: () => ({ unlockSidebar: () => {} }), useSnapshot: () => {} },
      },
      './ResourceControls.jsx': { __esModule: true, EmptyState: StubCtrl },
      './WorkbenchFormat.js': { __esModule: true, default: WorkbenchFormat.default },
      './DecisionHistoryWorkspace.jsx': { __esModule: true, default: StubCtrl },
    };
    new Function('require', 'module', 'exports', rhCompiled)(
      spec => {
        if (!(spec in rhDeps)) throw new Error('Unexpected RunHistoryWorkspace import: ' + spec);
        return rhDeps[spec];
      },
      rhModule,
      rhExports,
    );
    const RunHistoryWorkspace = rhModule.exports.RunHistoryWorkspace;
    const activeRunItem = {
      run_ref: ref(420),
      state: 'running',
      counts_final: false,
      accepted_at: '2026-10-12T08:00:00',
      scope_summary: { batch_count: 2, operation_count: 8 },
    };
    const failedBannerItem = {
      run_ref: ref(421),
      state: 'failed',
      counts_final: true,
      accepted_at: '2026-10-12T07:50:00',
      error: { message: '排产失败' },
    };
    const completeCatalogRun = {
      run_ref: ref(422),
      state: 'complete',
      counts_final: true,
      accepted_at: '2026-10-12T07:30:00',
    };
    const partialCatalogRun = {
      run_ref: ref(423),
      state: 'partial',
      counts_final: true,
      accepted_at: '2026-10-12T07:40:00',
    };
    nextFetchData = {
      run_count: 2,
      active_run: activeRunItem,
      recent_failures: [failedBannerItem],
      runs: [completeCatalogRun, partialCatalogRun],
      page: { number: 1, size: 20, total: 2, pages: 1 },
    };
    const navEvents = [];
    const workspaceRoot = RunHistoryWorkspace({
      initialContext: {},
      pageContext: {},
      onNavigate: (view, ctx) => navEvents.push({ view, ctx }),
      navigation: null,
    });
    runHistoryHook = mountHook(() => workspaceRoot.type(workspaceRoot.props));
    await new Promise(resolve => setImmediate(resolve));
    const findNodeByType = (node, targetType) => {
      if (!node || typeof node !== 'object') return null;
      if (Array.isArray(node)) {
        for (const child of node) {
          const hit = findNodeByType(child, targetType);
          if (hit) return hit;
        }
        return null;
      }
      if (node.type === targetType) return node;
      return node.props ? findNodeByType(node.props.children, targetType) : null;
    };
    const bannerNode = findNodeByType(runHistoryHook.current(), BannerStub);
    const tableNode = findNodeByType(runHistoryHook.current(), TableStub);
    assert.ok(bannerNode !== null, 'SessionBanner must render when active_run or recent_failures present');
    assert.ok(tableNode !== null, 'Table must render when runs present');
    assert.equal(bannerNode.props.activeRun.run_ref, activeRunItem.run_ref);
    assert.equal(bannerNode.props.failures.length, 1);

    bannerNode.props.onInspect(activeRunItem);
    bannerNode.props.onInspect(failedBannerItem);
    tableNode.props.onOpen(completeCatalogRun);
    tableNode.props.onOpen(partialCatalogRun);
    assert.deepEqual(
      navEvents.map(ev => [ev.view, ev.ctx.run_ref]),
      [
        ['run', activeRunItem.run_ref],
        ['run', failedBannerItem.run_ref],
        ['analysis', completeCatalogRun.run_ref],
        ['analysis', partialCatalogRun.run_ref],
      ],
    );
    assert.equal(navEvents[0].ctx.return_to.view, 'analysis');
    assert.equal(navEvents[0].ctx.return_to.context.source, 'run_history');
  } finally {
    if (runHistoryHook) runHistoryHook.unmount();
    if (trialOwnershipHook) trialOwnershipHook.unmount();
    if (ganttCenterHook) ganttCenterHook.unmount();
    if (exportHook) exportHook.unmount();
    if (trialSessionHook) trialSessionHook.unmount();
    if (mountedHook) mountedHook.unmount();
    globalThis.fetch = savedFetch;
    globalThis.location = savedLocation;
    if (globalThis.window) globalThis.window.crypto = savedWindowCrypto;
    Object.assign(ReactRuntime, savedReact);
  }
}

async function runChoiceAndOutsourcingContracts() {
  const RC = await loadModule('resource-contract.js');
  const OC = await loadModule('OutsourcingContract.js');

  // R1-A03 + R2-N02: O13 外协详情 reportedText 8 格黄金表（含 (2, 0, 1) 明确 0 件与未填数量并存）
  const reportedGolden = [
    [{ active_report_count: 0, known_completed_quantity: 0, unknown_quantity_count: 0 }, ' · 未报工'],
    [{ active_report_count: 1, known_completed_quantity: 0, unknown_quantity_count: 1 }, ' · 已报工（数量未填）'],
    [{ active_report_count: 2, known_completed_quantity: 0, unknown_quantity_count: 2 }, ' · 已报工（数量未填）'],
    [
      { active_report_count: 2, known_completed_quantity: 0, unknown_quantity_count: 1 },
      ' · 已报合格 0 件（另有 1 条未填数量）',
    ],
    [
      { active_report_count: 3, known_completed_quantity: 0, unknown_quantity_count: 2 },
      ' · 已报合格 0 件（另有 2 条未填数量）',
    ],
    [
      { active_report_count: 2, known_completed_quantity: 5, unknown_quantity_count: 1 },
      ' · 已报合格 5 件（另有 1 条未填数量）',
    ],
    [{ active_report_count: 1, known_completed_quantity: 0, unknown_quantity_count: 0 }, ' · 已报合格 0 件'],
    [{ active_report_count: 2, known_completed_quantity: 10, unknown_quantity_count: 0 }, ' · 已报合格 10 件'],
  ];
  for (const [entry, expectedText] of reportedGolden) {
    assert.equal(OC.reportedText(entry), expectedText);
  }

  // R1-A02 + N10: <Choice> 请求闭包对账、删除标识、同号重建隔离、known 缓存收缩与双宿主保存门禁
  const groupField = { key: 'group_ref', label: '设备组', kind: 'machine_group', catalog: true };
  const shiftField = { key: 'shift_profile_ref', label: '班次', kind: 'shift_profile', catalog: true };
  const opTypeField = { key: 'op_type_refs', label: '可做工种', kind: 'op_type', category: 'internal', multiple: true };
  const machineField = { key: 'actual_machine_ref', label: '实际设备', kind: 'machine' };

  const grpA = { ref: ref(501), business_code: 'R1-GRP-A', label: '探针设备组甲', status: 'active', fields: {} };
  const grpBOld = { ref: ref(502), business_code: 'R1-GRP-B', label: '探针设备组乙', status: 'active', fields: {} };
  const grpBNew = { ref: ref(503), business_code: 'R1-GRP-B', label: '探针设备组乙', status: 'active', fields: {} };

  // 1) 删除与同号重建新旧 ref 隔离 + 改选新 ref 立即恢复可保存
  let known = { [grpBOld.ref]: { item: grpBOld, seq: 1, deleted: false, verifiedGen: 0 } };
  let overlay = {};
  // 刷新延迟期间（loading=true）禁止盲存
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpBOld.ref],
      known,
      catalogOverlay: overlay,
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 1,
      loading: true,
      hasError: false,
      originalRefs: [grpA.ref],
    }),
    'pending',
  );
  assert.ok(RC.choiceVerificationReason({ group_ref: 'pending' }, [groupField]).includes('正在确认'));
  // 刷新请求失败不产假删除，状态为 failed
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpBOld.ref],
      known,
      catalogOverlay: overlay,
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 1,
      loading: false,
      hasError: true,
      originalRefs: [grpA.ref],
    }),
    'failed',
  );
  assert.equal(known[grpBOld.ref].deleted, false);
  // 刷新成功返回：selected 为空，items 含同号重建的 grpBNew -> grpBOld 标 deleted 且保留原展示，绝不偷换为 grpBNew
  const rDeleted = RC.reconcileChoiceResponse({
    currentKnown: known,
    currentOverlay: overlay,
    responseData: { items: [grpA, grpBNew], selected: [] },
    requestedSelectedRefs: [grpBOld.ref],
    requestOverlayGen: 0,
    requestRefreshGen: 1,
    currentSelectedRefs: [grpBOld.ref],
    seq: 2,
  });
  known = rDeleted.known;
  overlay = rDeleted.catalogOverlay;
  assert.deepEqual(Object.keys(known), [grpBOld.ref]);
  assert.equal(known[grpBOld.ref].deleted, true);
  assert.equal(known[grpBOld.ref].item.deleted, true);
  assert.equal(known[grpBOld.ref].item.business_code, 'R1-GRP-B');
  assert.equal(known[grpBOld.ref].item.label, '探针设备组乙');
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpBOld.ref],
      known,
      catalogOverlay: overlay,
      responseItems: [grpA, grpBNew],
      responseSelected: [],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [grpA.ref],
    }),
    'deleted',
  );
  assert.ok(RC.choiceVerificationMessage('deleted').includes('已删除'));
  assert.ok(RC.choiceVerificationReason({ group_ref: 'deleted' }, [groupField]).includes('设备组'));
  // 用户改选同号重建的新 ref（grpBNew）立即恢复 valid，无需再等新一轮请求
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpBNew.ref],
      known,
      catalogOverlay: overlay,
      responseItems: [grpA, grpBNew],
      responseSelected: [],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [grpA.ref],
    }),
    'valid',
  );
  assert.equal(RC.choiceVerificationReason({ group_ref: 'valid' }, [groupField]), '');

  // 2) N10: 跨 5 页（每页 50 项共 250 项）翻页时 known 始终收缩为仅保留当前已选项
  const pickedPage1 = { ref: ref(1001), business_code: 'MG-1001', label: '第一页已选', status: 'active', fields: {} };
  let pagedKnown = {};
  let pagedOverlay = {};
  for (let page = 0; page < 5; page += 1) {
    const pageItems = Array.from({ length: 50 }, (_, idx) => {
      const id = 1001 + page * 50 + idx;
      return { ref: ref(id), business_code: 'MG-' + id, label: '组-' + id, status: 'active', fields: {} };
    });
    const out = RC.reconcileChoiceResponse({
      currentKnown: pagedKnown,
      currentOverlay: pagedOverlay,
      responseData: { items: pageItems, selected: [pickedPage1] },
      requestedSelectedRefs: [pickedPage1.ref],
      requestOverlayGen: 0,
      requestRefreshGen: 0,
      currentSelectedRefs: [pickedPage1.ref],
      seq: 10 + page,
    });
    pagedKnown = out.known;
    pagedOverlay = out.catalogOverlay;
    assert.deepEqual(Object.keys(pagedKnown), [pickedPage1.ref]);
    assert.equal(pagedKnown[pickedPage1.ref].deleted, false);
  }
  const clearedPage = RC.reconcileChoiceResponse({
    currentKnown: pagedKnown,
    currentOverlay: pagedOverlay,
    responseData: { items: [grpA], selected: [] },
    requestedSelectedRefs: [],
    requestOverlayGen: 0,
    requestRefreshGen: 0,
    currentSelectedRefs: [],
    seq: 20,
  });
  assert.equal(Object.keys(clearedPage.known).length, 0);

  // 3) 多选删除 1 项 -> 移除即恢复 valid
  const op1 = { ref: ref(601), business_code: 'OP-1', label: '车削', status: null, fields: { category: 'internal' } };
  const op2 = { ref: ref(602), business_code: 'OP-2', label: '铣削', status: null, fields: { category: 'internal' } };
  const multiStart = {
    [op1.ref]: { item: op1, seq: 1, deleted: false, verifiedGen: 0 },
    [op2.ref]: { item: op2, seq: 1, deleted: false, verifiedGen: 0 },
  };
  const multiAfter = RC.reconcileChoiceResponse({
    currentKnown: multiStart,
    currentOverlay: {},
    responseData: { items: [op1], selected: [op1] },
    requestedSelectedRefs: [op1.ref, op2.ref],
    requestOverlayGen: 0,
    requestRefreshGen: 1,
    currentSelectedRefs: [op1.ref, op2.ref],
    seq: 2,
  }).known;
  assert.equal(multiAfter[op1.ref].deleted, false);
  assert.equal(multiAfter[op2.ref].deleted, true);
  assert.equal(
    RC.evaluateChoiceVerification({
      field: opTypeField,
      selectedRefs: [op1.ref, op2.ref],
      known: multiAfter,
      catalogOverlay: {},
      responseItems: [op1],
      responseSelected: [op1],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [],
    }),
    'deleted',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: opTypeField,
      selectedRefs: [op1.ref],
      known: multiAfter,
      catalogOverlay: {},
      responseItems: [op1],
      responseSelected: [op1],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [],
    }),
    'valid',
  );

  // 4) 请求在途新选入 / 更新目录回执 / 旧代次响应晚到均不误标删除或覆盖新代次
  const op3 = { ref: ref(603), business_code: 'OP-3', label: '磨削', status: null, fields: { category: 'internal' } };
  const inflightKnown = {
    [op1.ref]: { item: op1, seq: 1, deleted: false, verifiedGen: 1 },
    [op3.ref]: { item: op3, seq: 2, deleted: false, verifiedGen: 1 },
  };
  const inflightOut = RC.reconcileChoiceResponse({
    currentKnown: inflightKnown,
    currentOverlay: {},
    responseData: { items: [op1], selected: [op1] },
    requestedSelectedRefs: [op1.ref],
    requestOverlayGen: 0,
    requestRefreshGen: 1,
    currentSelectedRefs: [op1.ref, op3.ref],
    seq: 3,
  });
  assert.equal(inflightOut.known[op3.ref].deleted, false);
  // 目录维护更新代次 (overlayGen=2 > requestOverlayGen=1) 不被旧 /choices 覆盖
  const catNew = {
    ref: ref(604),
    business_code: 'MG-CAT',
    label: '新建组',
    status: 'active',
    fields: {},
    overlayGen: 2,
    verifiedGen: 1,
  };
  const catOut = RC.reconcileChoiceResponse({
    currentKnown: {},
    currentOverlay: { [catNew.ref]: catNew },
    responseData: { items: [grpA], selected: [] },
    requestedSelectedRefs: [catNew.ref],
    requestOverlayGen: 1,
    requestRefreshGen: 1,
    currentSelectedRefs: [catNew.ref],
    seq: 4,
  });
  assert.equal(catOut.known[catNew.ref].deleted, false);
  assert.equal(catOut.catalogOverlay[catNew.ref].label, '新建组');
  // 已在 refreshVersion=2 核实的项，迟到的 requestRefreshGen=1 缺席响应不得倒退覆盖
  const newerKnown = { [grpBNew.ref]: { item: grpBNew, seq: 5, deleted: false, verifiedGen: 2 } };
  const staleLate = RC.reconcileChoiceResponse({
    currentKnown: newerKnown,
    currentOverlay: {},
    responseData: { items: [grpA], selected: [] },
    requestedSelectedRefs: [grpBNew.ref],
    requestOverlayGen: 0,
    requestRefreshGen: 1,
    currentSelectedRefs: [grpBNew.ref],
    seq: 6,
  });
  assert.equal(staleLate.known[grpBNew.ref].deleted, false);
  assert.equal(staleLate.known[grpBNew.ref].verifiedGen, 2);

  // 5) 原历史停用关系豁免 vs 新选停用拒绝 vs 人员转在岗班次停用拒绝 vs 已删不豁免
  const inactiveGrp = { ref: ref(701), business_code: 'MG-OFF', label: '停用组', status: 'inactive', fields: {} };
  const inactiveShift = { ref: ref(702), business_code: 'SH-OFF', label: '停用班次', status: 'inactive', fields: {} };
  const inactiveMach = { ref: ref(703), business_code: 'M-OFF', label: '停用设备', status: 'inactive', fields: {} };
  const externalOp = { ref: ref(704), business_code: 'OP-EXT', label: '电镀', status: null, fields: { category: 'external' } };
  const bothOp = { ref: ref(705), business_code: 'OP-BOTH', label: '通用', status: null, fields: { category: 'both' } };

  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [inactiveGrp.ref],
      known: { [inactiveGrp.ref]: { item: inactiveGrp, seq: 1, deleted: false, verifiedGen: 1 } },
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [inactiveGrp],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [inactiveGrp.ref],
      allowOriginalUnavailable: true,
    }),
    'valid',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [inactiveGrp.ref],
      known: { [inactiveGrp.ref]: { item: inactiveGrp, seq: 1, deleted: false, verifiedGen: 1 } },
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [inactiveGrp],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [grpA.ref],
      allowOriginalUnavailable: true,
    }),
    'unavailable',
  );
  // R2-A02: 人员保持非在岗时原停用班次连续三态：① 仅展示资料无响应 -> pending；② 首包 refreshVersion=0 确认存在 -> valid；③ 转在岗 -> unavailable
  assert.equal(
    RC.evaluateChoiceVerification({
      field: shiftField,
      selectedRefs: [inactiveShift.ref],
      known: {},
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [inactiveShift.ref],
      fallbackItems: [inactiveShift],
      allowOriginalUnavailable: true,
    }),
    'pending',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: shiftField,
      selectedRefs: [inactiveShift.ref],
      known: {},
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [inactiveShift],
      responseRefreshGen: 0,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [inactiveShift.ref],
      fallbackItems: [inactiveShift],
      allowOriginalUnavailable: true,
    }),
    'valid',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: shiftField,
      selectedRefs: [inactiveShift.ref],
      known: {},
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [inactiveShift],
      responseRefreshGen: 0,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [inactiveShift.ref],
      fallbackItems: [inactiveShift],
      allowOriginalUnavailable: false,
    }),
    'unavailable',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: shiftField,
      selectedRefs: [inactiveShift.ref],
      known: {},
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [inactiveShift.ref],
      fallbackItems: [inactiveShift],
      allowOriginalUnavailable: false,
    }),
    'unavailable',
  );
  // 报工历史停用设备豁免，新报工拒停用，已删除设备即使在 originalRefs 中仍拒保存
  assert.equal(
    RC.evaluateChoiceVerification({
      field: machineField,
      selectedRefs: [inactiveMach.ref],
      known: { [inactiveMach.ref]: { item: inactiveMach, seq: 1, deleted: false, verifiedGen: 1 } },
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [inactiveMach],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [inactiveMach.ref],
    }),
    'valid',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: machineField,
      selectedRefs: [inactiveMach.ref],
      known: { [inactiveMach.ref]: { item: inactiveMach, seq: 1, deleted: false, verifiedGen: 1 } },
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [inactiveMach],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [],
    }),
    'unavailable',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: machineField,
      selectedRefs: [inactiveMach.ref],
      known: { [inactiveMach.ref]: { item: { ...inactiveMach, deleted: true }, seq: 2, deleted: true, verifiedGen: 1 } },
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: 1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [inactiveMach.ref],
    }),
    'deleted',
  );
  assert.equal(RC.isChoiceUnavailable(opTypeField, externalOp), true);
  assert.equal(RC.isChoiceUnavailable(opTypeField, bothOp), false);

  // 6) 宿主多字段汇总优先级 & 外协/只读空字段零阻塞
  const twoFields = [opTypeField, groupField];
  assert.ok(RC.choiceVerificationReason({ op_type_refs: 'pending', group_ref: 'deleted' }, twoFields).includes('设备组'));
  assert.ok(RC.choiceVerificationReason({ op_type_refs: 'unavailable', group_ref: 'failed' }, twoFields).includes('已停用'));
  assert.ok(RC.choiceVerificationReason({ op_type_refs: 'valid', group_ref: 'failed' }, twoFields).includes('未能确认'));
  assert.ok(RC.choiceVerificationReason({ op_type_refs: 'pending', group_ref: 'valid' }, twoFields).includes('正在确认'));
  assert.equal(RC.choiceVerificationReason({ op_type_refs: 'deleted', group_ref: 'deleted' }, []), '');

  // 7) R2-A01 + R2-A02: 展示资料默认 verifiedGen=-1、目录回执仅主动删除清值且绑定 refreshVersion、选值记忆不越代
  const displayKnown = RC.updateChoiceKnownDisplay(
    {},
    [{ ref: grpA.ref, business_code: grpA.business_code, label: grpA.label, status: 'active', fields: {} }],
    new Set([grpA.ref]),
    1,
  );
  assert.equal(displayKnown[grpA.ref].verifiedGen, -1);
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpA.ref],
      known: displayKnown,
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [grpA.ref],
    }),
    'pending',
  );

  // 非删除目录回执（改备注、停用）绝不改选值；仅主动删除当前选中项清空
  const shiftRemarkChange = [{ ...inactiveShift, label: '停用班次（改备注）', deleted: false }];
  const shiftDisableChange = [{ ...inactiveShift, status: 'inactive', deleted: false }];
  const shiftDeleteOther = [{ ref: ref(799), business_code: 'SH-OTHER', label: '其他班次', status: 'active', fields: {}, deleted: true }];
  const shiftDeleteChosen = [{ ...inactiveShift, deleted: true }];
  assert.equal(RC.resolveChoiceCatalogValue(shiftRemarkChange, inactiveShift.ref), inactiveShift.ref);
  assert.equal(RC.resolveChoiceCatalogValue(shiftDisableChange, inactiveShift.ref), inactiveShift.ref);
  assert.equal(RC.resolveChoiceCatalogValue(shiftDeleteOther, inactiveShift.ref), inactiveShift.ref);
  assert.equal(RC.resolveChoiceCatalogValue(shiftDeleteChosen, inactiveShift.ref), '');

  const catalogApplied = RC.applyChoiceCatalogChanges({
    currentKnown: {},
    currentOverlay: {},
    changes: [{ ...grpA, status: 'active', deleted: false }],
    selectedRefs: [grpA.ref],
    seq: 1,
    overlayGen: 1,
    refreshVersion: 0,
  });
  assert.equal(catalogApplied.catalogOverlay[grpA.ref].verifiedGen, 0);
  // 同代 refreshVersion=0 放行，外层刷新推进到 refreshVersion=1 后旧 overlay 不得无条件放行
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpA.ref],
      known: catalogApplied.known,
      catalogOverlay: catalogApplied.catalogOverlay,
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [],
    }),
    'valid',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpA.ref],
      known: catalogApplied.known,
      catalogOverlay: catalogApplied.catalogOverlay,
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 1,
      loading: false,
      hasError: false,
      originalRefs: [],
    }),
    'pending',
  );
  // 首轮 refreshVersion=0 查询失败（无有效依据）精确进入 failed，重试返回 responseRefreshGen=0 后转为 valid
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpA.ref],
      known: displayKnown,
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [],
      responseRefreshGen: -1,
      refreshVersion: 0,
      loading: false,
      hasError: true,
      originalRefs: [grpA.ref],
    }),
    'failed',
  );
  assert.equal(
    RC.evaluateChoiceVerification({
      field: groupField,
      selectedRefs: [grpA.ref],
      known: displayKnown,
      catalogOverlay: {},
      responseItems: [],
      responseSelected: [grpA],
      responseRefreshGen: 0,
      refreshVersion: 0,
      loading: false,
      hasError: false,
      originalRefs: [grpA.ref],
    }),
    'valid',
  );
  // rememberChoiceSelection 对页外无依据项记 verifiedGen=-1，不误给 0
  const unverifiedPick = RC.rememberChoiceSelection({
    currentKnown: {},
    currentOverlay: {},
    found: grpA,
    inCurrentPayload: false,
    payloadRefreshGen: -1,
    seq: 1,
  });
  assert.equal(unverifiedPick[grpA.ref].verifiedGen, -1);

  // 8) R2-A01 + R2-A02 合法域随机状态序列属性测试（覆盖首开、内联改备注/停用/启用/主动删除、收起重挂、页外带入、查询成功/失败/重试、历史停用豁免）
  const runChoiceStateMachineProperty = () => {
    let seed = 0x5f3759df;
    const nextRand = () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 0x100000000;
    };
    const pick = (arr) => arr[Math.floor(nextRand() * arr.length)];
    const hitEvents = new Map();
    const hitStatuses = new Map();
    const bump = (map, key) => map.set(key, (map.get(key) || 0) + 1);

    const scenarios = [
      { field: shiftField, multiple: false, hasCatalog: true, toggleAllowOrig: true },
      { field: groupField, multiple: false, hasCatalog: true, toggleAllowOrig: false },
      { field: machineField, multiple: false, hasCatalog: false, toggleAllowOrig: false },
      { field: opTypeField, multiple: true, hasCatalog: false, toggleAllowOrig: false },
    ];

    for (let trial = 0; trial < 160; trial += 1) {
      const spec = scenarios[trial % scenarios.length];
      const baseId = 2000 + trial * 10;
      const pool = Array.from({ length: 5 }, (_, idx) => ({
        ref: ref(baseId + idx),
        business_code: 'P-' + idx,
        label: '项-' + idx,
        status: spec.field.kind === 'op_type' ? null : idx === 3 ? 'inactive' : 'active',
        fields: spec.field.kind === 'op_type' ? { category: idx === 3 ? 'external' : 'internal' } : {},
        deleted: false,
      }));
      const byRef = new Map(pool.map((item) => [item.ref, item]));
      const originalRefs = spec.multiple ? [pool[0].ref, pool[3].ref] : [pool[trial % 2 === 0 ? 3 : 0].ref];
      let selectedRefs = originalRefs.slice();
      let allowOriginalUnavailable = spec.toggleAllowOrig ? trial % 2 === 0 : true;
      let refreshVersion = 0;
      let seq = 0;
      let overlayGen = 0;
      let known = {};
      let catalogOverlay = {};
      let responseItems = [];
      let responseSelected = [];
      let responseRefreshGen = -1;
      let loading = true;
      let hasError = false;
      let fallbackItems = selectedRefs.map((r) => ({ ...byRef.get(r), deleted: false }));

      const evaluate = () =>
        RC.evaluateChoiceVerification({
          field: spec.field,
          selectedRefs,
          known,
          catalogOverlay,
          responseItems,
          responseSelected,
          responseRefreshGen,
          refreshVersion,
          loading,
          hasError,
          originalRefs,
          fallbackItems,
          allowOriginalUnavailable,
        });

      const assertInvariants = (contextTag) => {
        const status = evaluate();
        bump(hitStatuses, status);
        const origSet = new Set(originalRefs);
        const itemsMap = new Map(responseItems.map((i) => [i.ref, i]));
        const selMap = new Map(responseSelected.map((i) => [i.ref, i]));
        const fbMap = new Map(fallbackItems.map((i) => [i.ref, i]));

        if (!selectedRefs.length) {
          assert.equal(status, 'valid', `${contextTag}: empty selection must always be valid`);
          return status;
        }
        if (status === 'valid') {
          for (const r of selectedRefs) {
            const ov = catalogOverlay[r];
            const en = known[r];
            assert.equal(Boolean((ov && ov.deleted) || (!ov && en && en.deleted)), false, `${contextTag}: deleted ref cannot be valid`);
            const hasProof =
              Boolean(ov && ov.verifiedGen >= refreshVersion) ||
              Boolean(en && en.verifiedGen >= refreshVersion) ||
              (responseRefreshGen >= refreshVersion && (selMap.has(r) || itemsMap.has(r)));
            assert.equal(hasProof, true, `${contextTag}: valid requires verification proof for current refreshVersion`);
            const item = ov || selMap.get(r) || itemsMap.get(r) || (en && en.item) || fbMap.get(r) || null;
            if (item && RC.isChoiceUnavailable(spec.field, item)) {
              assert.equal(
                allowOriginalUnavailable && origSet.has(r),
                true,
                `${contextTag}: unavailable ref without original exemption cannot be valid`,
              );
            }
          }
        }
        return status;
      };

      // 首开未收到响应前，非空选择绝不可为 valid
      assert.notEqual(assertInvariants('initial_open'), 'valid');
      bump(hitEvents, 'initial_open');

      for (let step = 0; step < 24; step += 1) {
        const eventChoices = [
          'choices_success',
          'choices_failure',
          'choices_retry_success',
          'refresh_parent',
          'display_meta_update',
          'remount_restore',
          'programmatic_fill_out_of_page',
          'user_select_valid_in_page',
          'user_clear_or_uncheck',
        ];
        if (spec.hasCatalog) {
          eventChoices.push(
            'catalog_edit_remark',
            'catalog_deactivate',
            'catalog_reactivate',
            'catalog_delete_selected',
            'catalog_delete_other',
          );
        }
        if (spec.toggleAllowOrig) eventChoices.push('toggle_operator_active');
        const ev = pick(eventChoices);

        if (ev === 'refresh_parent') {
          refreshVersion += 1;
          loading = true;
          hasError = false;
          bump(hitEvents, ev);
        } else if (ev === 'remount_restore') {
          // 模拟收起卸载后重挂：草稿与原关系保留，核实缓存与响应清空，refreshVersion 保持不归零特判
          known = {};
          catalogOverlay = {};
          responseItems = [];
          responseSelected = [];
          responseRefreshGen = -1;
          loading = true;
          hasError = false;
          if (selectedRefs.length > 0) {
            assert.notEqual(assertInvariants('remount_restore'), 'valid');
          }
          bump(hitEvents, ev);
        } else if (ev === 'display_meta_update') {
          const prevKnown = known;
          const updates = selectedRefs.map((r) => {
            const live = byRef.get(r);
            return {
              ref: r,
              business_code: live.business_code,
              label: live.label + '-显示' + step,
              status: spec.field.kind === 'machine' ? null : live.status,
              fields: live.fields,
            };
          });
          known = RC.updateChoiceKnownDisplay(known, updates, new Set(selectedRefs), ++seq);
          for (const r of selectedRefs) {
            if (!prevKnown[r] && known[r]) {
              assert.equal(known[r].verifiedGen, -1, 'display_meta_update must never grant verifiedGen >= 0');
            }
          }
          bump(hitEvents, ev);
        } else if (ev === 'programmatic_fill_out_of_page') {
          const outRef = pool[4].ref;
          selectedRefs = spec.multiple ? Array.from(new Set(selectedRefs.concat(outRef))) : [outRef];
          fallbackItems = selectedRefs.map((r) => ({ ...byRef.get(r), status: null, deleted: false }));
          if (!known[outRef] && !catalogOverlay[outRef] && !responseItems.some((i) => i.ref === outRef) && !responseSelected.some((i) => i.ref === outRef)) {
            assert.notEqual(assertInvariants('programmatic_fill_out_of_page'), 'valid');
          }
          bump(hitEvents, ev);
        } else if (ev === 'choices_failure') {
          loading = false;
          hasError = true;
          responseItems = [];
          responseSelected = [];
          responseRefreshGen = -1;
          const hasConfirmedDeleted = selectedRefs.some((r) => {
            const ov = catalogOverlay[r];
            const en = known[r];
            return Boolean((ov && ov.deleted) || (!ov && en && en.deleted));
          });
          const hasConfirmedUnavailable = selectedRefs.some((r) => {
            const ov = catalogOverlay[r];
            const en = known[r];
            const item = ov || (en && en.item) || fallbackItems.find((f) => f.ref === r) || null;
            return Boolean(
              item &&
                RC.isChoiceUnavailable(spec.field, item) &&
                !(allowOriginalUnavailable && originalRefs.includes(r)),
            );
          });
          const hasUnverified = selectedRefs.some((r) => {
            const ov = catalogOverlay[r];
            const en = known[r];
            return !(Boolean(ov && ov.verifiedGen >= refreshVersion) || Boolean(en && en.verifiedGen >= refreshVersion));
          });
          if (selectedRefs.length > 0 && !hasConfirmedDeleted && !hasConfirmedUnavailable && hasUnverified) {
            assert.equal(assertInvariants('choices_failure'), 'failed', 'choices_failure with unverified ref must enter failed');
          }
          bump(hitEvents, ev);
        } else if (ev === 'choices_success' || ev === 'choices_retry_success') {
          // 偶发服务器后台删除 pool[2] 或切换其可用性
          if (ev === 'choices_success' && nextRand() < 0.25) {
            pool[2].deleted = true;
          }
          const reqRefreshGen = ev === 'choices_retry_success' ? refreshVersion : Math.max(0, refreshVersion - (nextRand() < 0.2 ? 1 : 0));
          const reqOverlayGen = overlayGen;
          // 首页仅放 pool[0..2] 中未删除项，pool[4] 留作页外项由 selected 返回
          const pageItems = pool.slice(0, 3).filter((i) => !i.deleted).map((i) => ({ ...i }));
          const requestedSelectedRefs = selectedRefs.slice();
          const selItems = requestedSelectedRefs
            .map((r) => byRef.get(r))
            .filter((i) => i && !i.deleted)
            .map((i) => ({ ...i }));
          const out = RC.reconcileChoiceResponse({
            currentKnown: known,
            currentOverlay: catalogOverlay,
            responseData: { items: pageItems, selected: selItems },
            requestedSelectedRefs,
            requestOverlayGen: reqOverlayGen,
            requestRefreshGen: reqRefreshGen,
            currentSelectedRefs: selectedRefs,
            seq: ++seq,
          });
          known = out.known;
          catalogOverlay = out.catalogOverlay;
          responseItems = pageItems;
          responseSelected = selItems;
          responseRefreshGen = reqRefreshGen;
          loading = false;
          hasError = false;
          if (ev === 'choices_retry_success' && selectedRefs.length > 0) {
            const st = assertInvariants('choices_retry_success');
            assert.ok(['valid', 'unavailable', 'deleted'].includes(st), 'retry success must resolve pending/failed');
          }
          bump(hitEvents, ev);
        } else if (ev === 'user_select_valid_in_page') {
          const activeInPage = responseItems
            .map((i) => {
              const ov = catalogOverlay[i.ref];
              if (ov && ov.deleted) return null;
              return ov ? { ...i, ...ov, deleted: false } : i;
            })
            .find((i) => i && !i.deleted && !RC.isChoiceUnavailable(spec.field, i));
          if (activeInPage) {
            known = RC.rememberChoiceSelection({
              currentKnown: known,
              currentOverlay: catalogOverlay,
              found: activeInPage,
              inCurrentPayload: responseRefreshGen >= 0,
              payloadRefreshGen: responseRefreshGen,
              seq: ++seq,
            });
            selectedRefs = [activeInPage.ref];
            if (responseRefreshGen >= refreshVersion) {
              assert.equal(assertInvariants('user_select_valid_in_page'), 'valid');
            }
            bump(hitEvents, ev);
          }
        } else if (ev === 'user_clear_or_uncheck') {
          selectedRefs = spec.multiple && selectedRefs.length > 1 ? selectedRefs.slice(0, 1) : [];
          if (!selectedRefs.length) {
            assert.equal(assertInvariants('user_clear_empty'), 'valid');
          }
          bump(hitEvents, ev);
        } else if (ev === 'toggle_operator_active') {
          allowOriginalUnavailable = !allowOriginalUnavailable;
          bump(hitEvents, ev);
        } else if (
          ev === 'catalog_edit_remark' ||
          ev === 'catalog_deactivate' ||
          ev === 'catalog_reactivate' ||
          ev === 'catalog_delete_selected' ||
          ev === 'catalog_delete_other'
        ) {
          const currentVal = selectedRefs[0] || '';
          let target = currentVal ? byRef.get(currentVal) : pool.find((i) => !i.deleted);
          if (ev === 'catalog_delete_selected') {
            target = currentVal && !byRef.get(currentVal).deleted ? byRef.get(currentVal) : null;
          } else if (ev === 'catalog_delete_other') {
            target = pool.find((i) => i.ref !== currentVal && !i.deleted);
          } else if (target && target.deleted) {
            target = pool.find((i) => !i.deleted);
          }
          if (target) {
            let changeItem = { ...target, deleted: false };
            if (ev === 'catalog_edit_remark') {
              target.label = target.label + '·改';
              changeItem = { ...target, deleted: false };
            } else if (ev === 'catalog_deactivate') {
              target.status = 'inactive';
              changeItem = { ...target, deleted: false };
            } else if (ev === 'catalog_reactivate') {
              target.status = 'active';
              changeItem = { ...target, deleted: false };
            } else if (ev === 'catalog_delete_selected' || ev === 'catalog_delete_other') {
              target.deleted = true;
              changeItem = { ...target, deleted: true };
            }
            const changes = [changeItem];
            const applied = RC.applyChoiceCatalogChanges({
              currentKnown: known,
              currentOverlay: catalogOverlay,
              changes,
              selectedRefs,
              seq: ++seq,
              overlayGen: ++overlayGen,
              refreshVersion,
            });
            known = applied.known;
            catalogOverlay = applied.catalogOverlay;
            const nextVal = RC.resolveChoiceCatalogValue(changes, currentVal);
            if (ev === 'catalog_delete_selected') {
              assert.equal(nextVal, '', 'active catalog delete of selected item must clear value');
            } else {
              assert.equal(nextVal, currentVal, `${ev}: non-delete or unrelated catalog change must never clear value`);
            }
            selectedRefs = nextVal ? [nextVal] : [];
            bump(hitEvents, ev);
          }
        }
        assertInvariants(ev);
      }
    }

    for (const requiredEvent of [
      'initial_open',
      'remount_restore',
      'refresh_parent',
      'display_meta_update',
      'programmatic_fill_out_of_page',
      'choices_success',
      'choices_failure',
      'choices_retry_success',
      'user_select_valid_in_page',
      'user_clear_or_uncheck',
      'catalog_edit_remark',
      'catalog_deactivate',
      'catalog_reactivate',
      'catalog_delete_selected',
      'catalog_delete_other',
      'toggle_operator_active',
    ]) {
      assert.ok((hitEvents.get(requiredEvent) || 0) > 0, `property test never hit event ${requiredEvent}`);
    }
    for (const requiredStatus of ['valid', 'pending', 'failed', 'unavailable', 'deleted']) {
      assert.ok((hitStatuses.get(requiredStatus) || 0) > 0, `property test never hit status ${requiredStatus}`);
    }
  };
  runChoiceStateMachineProperty();
}

async function runNavigationContracts() {
  const { execFileSync } = require('node:child_process');
  const rootDir = path.resolve(__dirname, '../..');
  const python = [path.join(rootDir, '.venv/bin/python'), path.join(rootDir, '.venv/Scripts/python.exe')].find((p) =>
    fs.existsSync(p),
  ) || 'python3';
  const boot = JSON.parse(
    execFileSync(
      python,
      [
        '-c',
        'import json; from web.routes.workbench.navigation_metadata import NAVIGATION_RULES, VIEW_TITLES; print(json.dumps({"navigation_rules": NAVIGATION_RULES, "titles": VIEW_TITLES}))',
      ],
      { cwd: rootDir, encoding: 'utf8' },
    ),
  );
  const Nav = await loadModule('WorkbenchNavigation.js');
  const PlanNav = await loadModule('PlanNavigation.js');
  const Trial = await loadModule('TrialContract.js');

  const taskOrigin = { plan_ref: ref(1), operation_ref: ref(2), task_ref: ref(3) };

  // Candidate variant: details_open allowed without selected_row_ref (unplanned ops only have operation_ref), excluded from sidebar
  const candCtx = { run_ref: ref(10), candidate_ref: ref(11), operation_ref: ref(12), details_open: false };
  Nav.admit(boot, 'analysis', candCtx);
  Nav.admit(boot, 'run', candCtx);
  const candProj = Nav.sidebarProjection(boot, 'analysis', candCtx);
  assert.equal(Object.hasOwn(candProj.kept, 'details_open'), false);
  assert.equal(candProj.entry, true);
  for (const bad of ['false', 0, null, undefined]) {
    assert.throws(() => Nav.admit(boot, 'analysis', { ...candCtx, details_open: bad }), /定位信息无效/);
  }

  // Plan variant: details_open requires selected_task_ref, must be boolean, excluded from sidebar
  const planCtx = { selected_task_ref: ref(20), details_open: false };
  Nav.admit(boot, 'analysis', planCtx);
  Nav.admit(boot, 'gantt', planCtx);
  assert.equal(Object.hasOwn(Nav.sidebarProjection(boot, 'gantt', planCtx).kept, 'details_open'), false);
  assert.throws(() => Nav.admit(boot, 'gantt', { details_open: false }), /定位信息无效/);
  for (const bad of ['false', 0, null, undefined]) {
    assert.throws(() => Nav.admit(boot, 'gantt', { selected_task_ref: ref(20), details_open: bad }), /定位信息无效/);
    assert.throws(() => PlanNav.accept({ selected_task_ref: ref(20), details_open: bad }), /定位信息无效/);
  }
  assert.deepEqual(PlanNav.accept({ selected_task_ref: ref(20), details_open: false }), planCtx);
  assert.deepEqual(PlanNav.accept({ selected_task_ref: ref(20), details_open: true }), {
    selected_task_ref: ref(20),
    details_open: true,
  });

  // Trial variant: create_dismissed requires base; details_open excludes base; neither leaks into sidebar; plain draft hasEntry === false
  const createDismissedCtx = { base: { plan_ref: ref(1) }, create_dismissed: true };
  Nav.admit(boot, 'trial', createDismissedCtx);
  const dismissedProj = Nav.sidebarProjection(boot, 'trial', createDismissedCtx);
  assert.deepEqual(dismissedProj.kept, { base: { plan_ref: ref(1) } });
  assert.equal(dismissedProj.entry, true);
  assert.throws(() => Nav.admit(boot, 'trial', { create_dismissed: true }), /定位信息无效/);
  assert.throws(() => Nav.admit(boot, 'trial', { base: { plan_ref: ref(1) }, details_open: false }), /定位信息无效/);

  const draftWithOriginCtx = { draft_ref: ref(30), task_origin: taskOrigin, details_open: false };
  Nav.admit(boot, 'trial', draftWithOriginCtx);
  const draftOriginProj = Nav.sidebarProjection(boot, 'trial', draftWithOriginCtx);
  assert.deepEqual(draftOriginProj.kept, { draft_ref: ref(30) });
  assert.equal(draftOriginProj.entry, true);

  const plainDraftCtx = { draft_ref: ref(30) };
  Nav.admit(boot, 'trial', plainDraftCtx);
  assert.equal(Nav.hasEntry(boot, 'trial', plainDraftCtx), false);
  assert.deepEqual(Nav.sidebarProjection(boot, 'trial', plainDraftCtx).kept, plainDraftCtx);

  for (const bad of ['true', 1, null, undefined]) {
    assert.throws(() => Nav.admit(boot, 'trial', { base: { plan_ref: ref(1) }, create_dismissed: bad }), /定位信息无效/);
    assert.throws(() => Nav.admit(boot, 'trial', { draft_ref: ref(30), details_open: bad }), /定位信息无效/);
    assert.throws(() => Trial.target({ base: { plan_ref: ref(1) }, create_dismissed: bad }), /试调数据不完整/);
    assert.throws(() => Trial.target({ draft_ref: ref(30), details_open: bad }), /试调数据不完整/);
  }
  assert.deepEqual(Trial.target(createDismissedCtx), createDismissedCtx);
  assert.deepEqual(Trial.target(draftWithOriginCtx), draftWithOriginCtx);

  // Recursive return_to admission enforces boolean type on nested context
  assert.throws(
    () =>
      Nav.admit(boot, 'trial', {
        draft_ref: ref(30),
        return_to: { view: 'gantt', context: { selected_task_ref: ref(20), details_open: 'false' } },
      }),
    /定位信息无效/,
  );
}

(async () => {
  const started = process.hrtime.bigint();
  await runFormatAndPickerContracts();
  await runGuardsContracts();
  await runTermsExecutorPreflightAndRouteDraftContracts();
  await runNavigationContracts();
  await runGanttAlgorithmContracts();
  await runDashboardAndReplayContracts();
  await runChoiceAndOutsourcingContracts();
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  process.stdout.write(`pure_js_contracts passed in ${elapsedMs.toFixed(1)} ms\n`);
})().catch(err => {
  console.error(err);
  process.exit(1);
});
