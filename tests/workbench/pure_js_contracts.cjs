'use strict';

// Pure Node ESM contract suite for frontend/workbench/app/*.js algorithms and domain logic.
// Zero DOM, zero React, zero esbuild, zero vm.createContext.

const assert = require('node:assert/strict');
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
  assert.equal(T.condition_value('piece_id', 'no'), 'no');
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

  // PreflightContract rejects removed material_strategy='split'
  const validDraft = { ...Preflight.initialState(undefined).draft, batch_refs: ['a'.repeat(48)], start_date: '2026-10-08', end_date: '2026-10-14', material_strategy: 'stage' };
  const removedSplit = Object.freeze({ ...validDraft, material_strategy: 'split' });
  assert.throws(() => Preflight.initialState(removedSplit), /请核对已选批次/);
  assert.match(Preflight.admitDraft(removedSplit).error.message, /请核对已选批次/);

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

  // Point diamond paint preserves outer selection highlight
  {
    const edges = [];
    const ctx = {
      save() {}, restore() {}, setLineDash() {}, beginPath() {}, moveTo() {}, lineTo() {}, closePath() {}, fill() {},
      stroke() { edges.push([this.strokeStyle, this.lineWidth]); },
    };
    PointGanttModel.paint(ctx, 14, 14, 'white', 'blue', true, 2, 'gold');
    assert.deepEqual(edges, [['gold', 4], ['blue', 2]]);
  }

  // Build canonical graph with common start/end, two sibling pieces, and a zero-duration point op
  const specs = [
    [1, null, 8, 9, 'common-start'], [2, 'A', 9, 10, 'piece-a-before'], [3, 'A', 10, 10, 'piece-a-point'],
    [4, 'A', 10, 11, 'piece-a-after'], [5, 'B', 9, 11, 'piece-b'], [6, null, 11, 12, 'common-end'],
    [7, 'A', 7, 8, 'other-batch'],
  ];
  const tasks = specs.map(([id, piece_id, start, end, process_label]) => ({
    task_ref: ref(id), operation_ref: ref(id + 20), plan_ref: ref(100), batch_id: id === 7 ? 'B2' : 'B1',
    piece_id, start: at(start), end: at(end), process_label, sequence: id * 10,
    machine_ref: ref(id === 7 ? 202 : 200), operator_ref: null, supplier_ref: null, occupied_segments: [],
    ...(start === end ? { event_kind: 'point', duration_seconds: 0, occupies_resources: false } : {}),
  }));
  const edge = (from, to, edge_type = 'process') => ({ from_task_ref: ref(from), to_task_ref: ref(to), edge_type });
  const predecessors = new Map([[2, [1]], [3, [2]], [4, [3]], [6, [4, 5]], [5, [1]]]);
  const graph = {
    state: 'available', reason: null, scope: 'full_plan',
    nodes: tasks.map((task, idx) => ({ ...task, predecessor_operation_refs: (predecessors.get(idx + 1) || []).map(id => ref(id + 20)) })),
    critical_task_refs: [7, 1, 2, 3, 4, 6].map(ref),
    critical_edges: [edge(7, 1, 'machine'), ...[[1, 2], [2, 3], [3, 4], [4, 6]].map(p => edge(...p))],
  };
  const candidateTasks = tasks.map(t => ({ ...t, row_ref: t.task_ref }));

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
  missingGraph.nodes[2].predecessor_operation_refs.push(ref(999));
  const missingIndex = G.create(missingGraph);
  assert.equal(missingIndex.missingPredecessors.get(ref(3)), 1);
  assert.deepEqual(refs(G.route(missingIndex, ref(3)).previous.get(ref(3)).map(n => n.task_ref)), expected([2]));

  const tieGraph = G.create({
    state: 'available', reason: null, scope: 'full_plan',
    nodes: [
      { task_ref: ref(93), operation_ref: ref(193), batch_id: 'B-TIE', piece_id: 'B', sequence: 10, process_label: '分件B十序', start: at(9), end: at(10), predecessor_operation_refs: [ref(191)] },
      { task_ref: ref(92), operation_ref: ref(192), batch_id: 'B-TIE', piece_id: 'A', sequence: 10, process_label: '分件A十序', start: at(8), end: at(9), predecessor_operation_refs: [ref(191)] },
      { task_ref: ref(91), operation_ref: ref(191), batch_id: 'B-TIE', piece_id: null, sequence: 2, process_label: '二序最前', start: at(7), end: at(8), predecessor_operation_refs: [] },
    ],
    critical_task_refs: [], critical_edges: [],
  });
  assert.deepEqual(clone(G.route(tieGraph, ref(91)).groups.map(g => [g.pieceId, g.nodes.map(n => n.task_ref)])), [[null, [ref(91)]], ['A', [ref(92)]], ['B', [ref(93)]]]);

  // Route membership, caching, reverse schedule topological ordering, and edge deduplication
  const index = G.create(graph);
  const active = G.selection(index, { targetRef: ref(3) });
  const fullRoute = G.route(index, ref(3));
  const samePiece = G.selection(index, { targetRef: ref(4) });
  const sameBatchRoute = G.route(index, ref(1));
  assert.strictEqual(samePiece.related, active.related);
  assert.strictEqual(samePiece.adjacency, active.adjacency);
  assert.strictEqual(sameBatchRoute.groups, fullRoute.groups);
  assert.deepEqual(clone(fullRoute.groups.map(g => [g.pieceId, g.nodes.map(n => n.task_ref)])), [[null, [ref(1), ref(6)]], ['A', [ref(2), ref(3), ref(4)]], ['B', [ref(5)]]]);
  assert.deepEqual(refs(fullRoute.previous.get(ref(6)).map(n => n.task_ref)), expected([4, 5]));

  const reversedSchedule = clone(graph);
  Object.assign(reversedSchedule.nodes.find(n => n.task_ref === ref(2)), { start: at(11), end: at(12) });
  Object.assign(reversedSchedule.nodes.find(n => n.task_ref === ref(4)), { start: at(7), end: at(8) });
  assert.deepEqual(clone(G.route(G.create(reversedSchedule), ref(3)).groups.find(g => g.pieceId === 'A').nodes.map(n => n.task_ref)), [ref(2), ref(3), ref(4)]);

  assert.deepEqual(refs(active.related), expected([1, 2, 3, 4, 6]));
  const activeEdges = edgesOf(active);
  assert.equal(activeEdges.length, 4);
  assert(activeEdges.every(e => e.kind === 'related'));
  assert.equal(edgesOf(G.selection(index)).length, 0);
  assert.deepEqual(refs(G.selection(index, { targetRef: ref(1) }).related), expected([1, 2, 3, 4, 5, 6]));
  assert.deepEqual(refs(G.selection(index, { targetRef: ref(7) }).related), expected([7]));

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
    resource_ref: ref(200), kind: 'machine', has_overlap: false, conflict_segments: [], segments: [],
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
      ...task, batch_ref: ref(task.batch_id === 'B1' ? 300 : 301), batch_label: task.batch_id,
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

    const filtered = layout('piece-a');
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
    const seg = (s, e, m) => ({ start: at(s), end: at(e), machine: { ref: m, label: frozen[m] }, operator: { ref: ref(203), label: frozen[ref(203)] } });
    const splitItems = [{ operation_ref: tasks[3].operation_ref, change: 'moved', before: { ...tasks[3], start: at(7), end: at(9), machine_ref: ref(202), occupied_segments: [seg(7, 8, ref(202)), seg(8, 9, ref(200))] } }];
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
    const seg = (s, e, m, o) => ({ start: at(s), end: at(e), machine: resObj(m), operator: resObj(o) });
    const op = (id, s, e, m, segs = []) => ({
      ...candidateData.tasks[0], task_ref: ref(id), row_ref: ref(id), operation_ref: ref(id + 20),
      start: at(s), end: at(e), machine_ref: m, machine: resObj(m),
      occupied_machine_refs: segs.length ? [...new Set(segs.map(x => x.machine.ref))] : [m], occupied_segments: segs,
    });
    const beforeOp = op(31, 6, 7, M2), midOp = op(32, 8, 12, M1, [seg(8, 10, M1, O1), seg(10, 12, M2, O2)]), afterOp = op(33, 13, 14, M2), m1Next = op(34, 10, 11, M1);
    const segSplit = { ...candidateData, gantt_graph: null, task_span: { start: at(6), end: at(14) }, tasks: [beforeOp, midOp, afterOp, m1Next] };
    assert.deepEqual(SegmentLaneModel.bars(RunCandidateModel.prepare(segSplit).items[1], 'machine', null).map(b => [b.segIndex, b.entry, b.exit]), [[0, true, false], [1, false, true]]);
    const makeChain = (ids, cEdges) => G.selection(G.create({
      state: 'available', reason: null, scope: 'full_candidate',
      nodes: segSplit.tasks.map(t => ({ ...t, predecessor_operation_refs: [] })),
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
    assert.equal(drawnSeg(m2Chain, segSplit, 'batch').paths.length, 2);

    // Whole-bar fallback omits unexpanded segment-tagged critical edges on machine lane, keeps them on batch lane
    const fallbackData = {
      ...data, tasks: [beforeOp, { ...midOp, occupied_segments: [] }, afterOp],
      resources: [{ ref: M1, label: 'M1' }, { ref: M2, label: 'M2' }],
      plan_span: { start: at(6), end: at(14) }, time_scope: { range_start: at(6), range_end: at(14) },
      projections: { ...data.projections, occupancy: { resources: [] }, baseline: { state: 'unavailable', items: [] } },
    };
    const fbMach = planLayout(fallbackData, 'machine', '', false, false, width);
    const fbMachPts = G.locations(fbMach);
    assert.equal(fbMachPts.get(ref(32)).split, false);
    assert.equal(G.paths(m2Chain, fbMach, width, { left: 0, top: 0, width, height: fbMach.height }, { locationIndex: G.locationIndex(fbMachPts) }).paths.length, 0);
    const fbBatch = planLayout(fallbackData, 'batch', '', false, false, width);
    const fbBatchPts = G.locations(fbBatch);
    assert.equal(G.paths(m2Chain, fbBatch, width, { left: 0, top: 0, width, height: fbBatch.height }, { locationIndex: G.locationIndex(fbBatchPts) }).paths.length, 2);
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
    assert.deepEqual(clone([whole.start, whole.end, whole.segIndex, whole.segIndexes, whole.entry, whole.exit]), [instant(at(8)), instant(at(10)), null, [1], false, true]);
    assert.deepEqual(['batch', 'machine'].map(mode => [0, 1, null].map(i => PlanGanttModel.hasWindowBar(winFacts, { task: frozenOp, before: false, segIndex: i }, mode))), [[false, true, true], [false, true, true]]);
    assert.deepEqual([L.barPicked(0, whole), L.barPicked(1, whole), L.barPicked(null, whole)], [false, true, true]);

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

  // ActualGanttModel: overlapping reports, frozen plan vs live report separation, point diamonds, wip_continuation segments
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

    // Enclosing report holds both endpoints; filtering out outer report omits edges cleanly
    const rows = [mkRow(32, 0, M1, [reportBar('outer', 8, 12, M1)]), mkRow(31, 88, M2, [planBar(6, 7)]), mkRow(32, 176, M2, [reportBar('inner', 9, 10, M2)]), mkRow(33, 264, M2, [planBar(13, 14)])];
    const model = { mode: 'machine', start: instant(at(6)), end: instant(at(14)), rows, taskIndex: new Map([[ref(31), anchors(31, 'plan', 'plan')], [ref(32), anchors(32, 'outer', 'outer')], [ref(33), anchors(33, 'plan', 'plan')]]), laneLocations: laneLocs(rows), height: 352 };
    const chain = [[31, 32], [32, 33]].map(([from, to], order) => ({ edge: { from_task_ref: ref(from), to_task_ref: ref(to), edge_type: 'process', kind: 'related' }, order }));
    const linked = { adjacency: new Map(chain.map(it => [it.edge.from_task_ref, [it]])), critical: new Set(), related: new Set([31, 32, 33].map(ref)), target: null };
    const emptyGraph = G.create({ state: 'unavailable', reason: null, scope: 'full_plan', nodes: [], critical_task_refs: [], critical_edges: [] });
    const pts = ActualGanttModel.graphLocations(model, emptyGraph);
    assert.strictEqual(pts.get(ref(32)).in, pts.get(ref(32)).out);
    assert.equal(G.paths(linked, model, width, { left: 0, top: 0, width, height: model.height }, { locationIndex: G.locationIndex(pts) }).paths.length, 2);
    assert.equal(G.paths(linked, model, width, { left: 0, top: 176, width, height: 88 }, { locationIndex: G.locationIndex(pts) }).paths.length, 0);

    // Post-report planned critical anchor stays on frozen plan bar while related follows live report
    const postRows = [mkRow(51, 0, M1, [planBar(8, 11), reportBar('r1', 8, 10, M1, O1)]), mkRow(52, 88, M1, [planBar(11, 13)]), mkRow(51, 176, M2, [reportBar('r2', 10, 12, M2, O2)]), mkRow(53, 264, M1, [planBar(13, 15)])];
    const postModel = { mode: 'machine', start: instant(at(8)), end: instant(at(16)), rows: postRows, taskIndex: new Map([[ref(51), anchors(51, 'r1', 'r2')], [ref(52), anchors(52, 'plan', 'plan')], [ref(53), anchors(53, 'plan', 'plan')]]), laneLocations: laneLocs(postRows), height: 352 };
    const postGraph = G.create({
      state: 'available', reason: null, scope: 'full_plan',
      nodes: [
        { task_ref: ref(51), operation_ref: ref(151), batch_id: 'B1', piece_id: null, sequence: 10, process_label: 'A', start: at(8), end: at(11), basis_kind: 'planned', reservation: resv(8, 11), predecessor_operation_refs: [] },
        { task_ref: ref(52), operation_ref: ref(152), batch_id: 'B1', piece_id: null, sequence: 20, process_label: 'B', start: at(11), end: at(13), basis_kind: 'planned', reservation: resv(11, 13), predecessor_operation_refs: [ref(151)] },
        { task_ref: ref(53), operation_ref: ref(153), batch_id: 'B1', piece_id: null, sequence: 30, process_label: 'C', start: at(14), end: at(16), basis_kind: 'group_actual_derived', predecessor_operation_refs: [ref(152)] },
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
    const wipGraph = G.create({
      state: 'available', reason: null, scope: 'full_plan',
      nodes: [
        { task_ref: ref(61), operation_ref: ref(161), batch_id: 'B1', piece_id: null, sequence: 10, process_label: '续占', start: at(13), end: at(17), basis_kind: 'planned', reservation: resv(13, 17, M1, O1, 'wip_continuation'), predecessor_operation_refs: [], segments: [{ start: at(8), end: at(12), machine_ref: M1, machine_label: 'M1', operator_ref: O1, operator_label: 'O1', report_ref: 'r-am' }] },
        { task_ref: ref(62), operation_ref: ref(162), batch_id: 'B2', piece_id: null, sequence: 10, process_label: '插单', start: at(12), end: at(13), basis_kind: 'planned', reservation: resv(12, 13), predecessor_operation_refs: [] },
      ],
      critical_task_refs: [ref(61), ref(62)],
      critical_edges: [{ from_task_ref: ref(61), to_task_ref: ref(62), edge_type: 'machine', from_segment: 0 }, { from_task_ref: ref(62), to_task_ref: ref(61), edge_type: 'machine', to_segment: 1 }],
    });
    const wipPts = ActualGanttModel.graphLocations(wipModel, wipGraph);
    assert.equal(wipPts.get(ref(61)).criticalSplit, true);
    assert.equal(wipPts.get(ref(61)).criticalSegments.get(0).start, instant(at(8)));
    assert.equal(wipPts.get(ref(61)).criticalSegments.get(1).start, instant(at(13)));
    assert.equal(G.paths(G.selection(wipGraph, { enabled: true }), wipModel, width, { left: 0, top: 0, width, height: wipModel.height }, { locationIndex: G.locationIndex(wipPts) }).paths.length, 2);
  }

  // Connector routing monotonicity, vertical equal-time handoffs, reversed timing, and viewport edge clipping
  {
    const connector = ({ gap, fromTop = 0, toTop = 56, candidate = false, point = false }) => {
      const end = 200, next = end + gap, h = 56;
      const src = { task_ref: ref(801), row_ref: ref(801) }, dst = { task_ref: ref(802), row_ref: ref(802) };
      const sItem = { task: src, start: point ? end : 100, end, entry: true, exit: true };
      const dItem = { task: dst, start: next, end: next + 100, entry: true, exit: true };
      const rows = fromTop === toTop ? [{ top: fromTop, height: h, items: [sItem, dItem] }] : [{ top: fromTop, height: h, point, items: [sItem] }, { top: toTop, height: h, items: [dItem] }];
      const model = { start: 0, end: 500, rows, height: Math.max(fromTop, toTop) + h };
      const set = new Set([src.task_ref, dst.task_ref]);
      const adj = new Map([[src.task_ref, [{ edge: { from_task_ref: src.task_ref, to_task_ref: dst.task_ref }, order: 0 }]]]);
      return G.paths({ adjacency: adj, critical: set, related: set }, model, 500, { left: 0, top: 0, width: 500, height: model.height }, { locationIndex: G.locationIndex(G.locations(model, { candidate })) }).paths[0].d;
    };
    for (const isCandidate of [false, true]) {
      for (const gap of [0, 0.25, 8, 30]) {
        for (const [fromTop, toTop] of [[0, 0], [0, 56], [56, 0]]) {
          const d = connector({ gap, fromTop, toTop, candidate: isCandidate });
          const xs = horizontalSteps(d);
          assert(xs.every((v, i) => i === 0 || v >= xs[i - 1]));
          if (fromTop === toTop) assert(!routePath(d).includes(' V'));
          else if (gap === 0) assert(!routePath(d).includes(' H'));
        }
      }
      assert(horizontalSteps(connector({ gap: -30, toTop: 56, candidate: isCandidate })).some((v, i, a) => i > 0 && v < a[i - 1]));
      assert.equal(routePath(connector({ gap: 0, toTop: 56, candidate: isCandidate, point: true })), 'M200,34 V63');
    }

    // Exact bar edge viewport clipping
    const src = { task_ref: ref(951) }, dst = { task_ref: ref(952) }, set = new Set([src.task_ref, dst.task_ref]);
    const act = { adjacency: new Map([[src.task_ref, [{ edge: { from_task_ref: src.task_ref, to_task_ref: dst.task_ref }, order: 0 }]]]), critical: set, related: set };
    const whole = (task, s, e) => ({ task, start: s, end: e, entry: true, exit: true });
    const drawn = (rows, vp) => G.paths(act, { start: 0, end: 500, rows, height: Math.max(...rows.map(r => r.top + r.height)) }, 500, vp, { locationIndex: G.locationIndex(G.locations({ rows })) });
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
    const twoDayAxis = GanttPresentation.axis({ start: twoDayStart, end: twoDayStart + 10 * dayMs, width: 10 * 80 });
    const twoDayLabels = twoDayAxis.ticks.filter(t => t.showLabel);
    assert(twoDayLabels.length > 0 && twoDayLabels.every(t => /^\d{2}:\d{2}$/.test(t.label)));

    assert.equal(GanttPresentation.taskLines({ sequence: 20, process: '车削', batch: 'B1', piece: '分件 A', resource: '张三' }, 'machine', 150).secondary, 'B1 · 张三 · 分件 A');
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: false, finish_deviation_minutes: null } }), null);
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: true, finish_deviation_minutes: 0 } }), '按计划完成');
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: true, finish_deviation_minutes: 0.01 } }), '延后 0.01 分钟');
    assert.equal(ActualGanttModel.finishDeviation({ deviation: { complete: true, finish_deviation_minutes: -2.5 } }), '提前 2.5 分钟');
    const laneNames = { machine: 'M1', operator: '张三' };
    assert.deepEqual(['machine', 'operator', 'batch'].map(m => GanttPresentation.laneResource(m, k => laneNames[k])), ['张三', 'M1', 'M1 / 张三']);
    assert.equal(PointContract.isPoint(tasks[2]), true);
    assert.equal(PointContract.isPoint(tasks[0]), false);
  }
}

(async () => {
  const started = process.hrtime.bigint();
  await runFormatAndPickerContracts();
  await runGuardsContracts();
  await runTermsExecutorPreflightAndRouteDraftContracts();
  await runGanttAlgorithmContracts();
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
  process.stdout.write(`pure_js_contracts passed in ${elapsedMs.toFixed(1)} ms\n`);
})().catch(err => {
  console.error(err);
  process.exit(1);
});
