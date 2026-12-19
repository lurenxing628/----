'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { spawnNodeSync } = require('./_support/spawn_node.cjs');
const { compile } = require('../scripts/workbench/compile.cjs');
const root = path.resolve(__dirname, '..');
const appDir = path.join(root, 'frontend/workbench/app');
const compiledMap = new Map(
  compile({
    sources: ['WorkbenchFormat.js', 'CalendarContract.js', 'WorkbenchDatePickerModel.js'].map(name => ({
      path: name,
      code: fs.readFileSync(path.join(appDir, name), 'utf8'),
    })),
    check_combined: false,
  }).outputs.map(out => [out.path, out.code])
);
const context = vm.createContext({ window: {} });
vm.runInContext(compiledMap.get('WorkbenchFormat.js'), context, { filename: path.join(appDir, 'WorkbenchFormat.js') });
const F = context.__wbRuntime.getModule('WorkbenchFormat.js').default;
const invalid = action => assert.throws(action, error => error.name === 'TypeError');

let formatterBuilds = 0;
const countedContext = vm.createContext({ window: {}, Intl: { NumberFormat: class { constructor(...args) { formatterBuilds++; return new Intl.NumberFormat(...args); } } } });
vm.runInContext(compiledMap.get('WorkbenchFormat.js'), countedContext, { filename: path.join(appDir, 'WorkbenchFormat.js') });
const counted = countedContext.__wbRuntime.getModule('WorkbenchFormat.js').default;
counted.number(1.25, { digits: 2 }); counted.hours(1.25, { digits: 2 }); counted.number(2.5, { digits: 2 });
assert.equal(formatterBuilds, 1, 'Number and hours with the same options share their Intl formatter');
counted.percent(.25, { digits: 2 }); counted.percent(.5, { digits: 2 }); assert.equal(formatterBuilds, 2);
counted.number(1.234567, { exact: true }); assert.equal(formatterBuilds, 2, 'Exact stored values do not build an Intl formatter');

if (process.argv[2] === '--timezone') {
  assert.equal(F.dateTime('2026-09-12T08:03:09.123456'), '2026-09-12 08:03');
  assert.equal(F.dateTime('2026-09-12 08:03:09', { seconds: true }), '2026-09-12 08:03:09');
  // 时刻一律按北京时间显示，与浏览器时区无关：三个时区下都得到同一个北京时间。
  const beijing = '2026-09-12 08:03:09';
  assert.equal(F.instant('2026-09-12T00:03:09.123456Z', { seconds: true }), beijing);
  assert.equal(F.instant('2026-09-12T08:03:09+08:00', { seconds: true }), beijing);
  assert.equal(F.instant('2026-09-11T20:03:09-04:00', { seconds: true }), beijing);
  assert.equal(F.instant('2026-09-11T16:03:09Z'), '2026-09-12 00:03');
  process.stdout.write('Timezone passed: ' + process.env.TZ + '\n');
} else {
  for (const empty of [null, undefined, '']) {
    for (const format of [F.date, F.dateTime, F.instant, F.number, F.integerText, F.percent, F.hours]) assert.equal(format(empty), '未知');
    assert.deepEqual({ ...F.dateTimeWithTitle(empty) }, { text: '未知', title: '未知' });
  }
  assert.equal(F.date('2024-02-29'), '2024-02-29');
  assert.equal(F.date('2024-02-29T23:59:59.123456'), '2024-02-29');
  assert.equal(F.dateTime('2000-02-29T08:03', { seconds: true }), '2000-02-29 08:03:00');
  assert.equal(F.dateTime('1900-01-01 00:00'), '1900-01-01 00:00');
  assert.equal(F.dateTime('2026-09-12T08:03:00.123456', { fractions: true }), '2026-09-12 08:03:00.123456');
  assert.equal(F.dateTime('2026-09-12T08:03:09.000001', { seconds: true, fractions: true }), '2026-09-12 08:03:09.000001');
  assert.equal(F.dateTime('2026-09-12T08:03:09', { seconds: true, fractions: true }), '2026-09-12 08:03:09');
  assert.deepEqual(
    { ...F.dateTimeWithTitle('2026-09-12T08:03:09.123456') },
    { text: '2026-09-12 08:03', title: '2026-09-12 08:03:09.123456' }
  );
  assert.deepEqual(
    { ...F.dateTimeWithTitle('2026-09-12T08:03:09.000000') },
    { text: '2026-09-12 08:03', title: '2026-09-12 08:03:09' }
  );
  assert.deepEqual(
    { ...F.dateTimeWithTitle('2026-09-12T08:03') },
    { text: '2026-09-12 08:03', title: '2026-09-12 08:03:00' }
  );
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
      text: '09-12 08:00 至 10:30',
      title: '2026-09-12 08:00:00.125000 至 2026-09-12 10:30:00.625000',
    }
  );
  invalid(() => F.dateTime('2026-09-12T08:03:09.123456\n', { fractions: true }));
  invalid(() => F.dateTime('2026-09-12T08:03:09', { fractions: 1 }));
  // The shared picker and both plan range forms retain exact factory-local microseconds.
  for (const name of ['CalendarContract.js', 'WorkbenchDatePickerModel.js'])
    vm.runInContext(compiledMap.get(name), context, { filename: path.join(appDir, name) });
  const picker = context.__wbRuntime.getModule('WorkbenchDatePickerModel.js'), precise = '2026-09-12T08:03:09.123456';
  assert.equal(picker.factoryTime('2026-09-12 08:03'), '2026-09-12T08:03:00');
  assert.equal(picker.factoryTime('2026-09-12 08:03:09.8'), '2026-09-12T08:03:09.800000');
  assert.equal(picker.factoryTime(precise), precise);
  assert.equal(picker.nextInstant(precise), '2026-09-12T08:03:09.123457');
  assert.equal(picker.nextInstant('2026-09-12T08:03:09'), '2026-09-12T08:03:09.000001');
  assert.equal(picker.nextInstant('2026-09-12T08:03:09.999999'), '2026-09-12T08:03:10');
  assert.equal(picker.nextInstant('2026-12-31T23:59:59.999999'), '2027-01-01T00:00:00');
  assert.equal(picker.nextInstant('2028-02-28T23:59:59.999999'), '2028-02-29T00:00:00');
  assert.equal(picker.factoryTime('2026-09-12T08:03:09.000000'), '2026-09-12T08:03:09');
  invalid(() => picker.factoryTime('2026-09-12T08:03:09.1234567'));
  const units = picker.precision({ type: 'factory-local', value: ' ' + precise + ' ' }), clock = picker.readTime(' ' + precise + ' ', units);
  assert.equal(picker.validate({ type: 'factory-local' }, '2026-09-13T' + picker.timeValue(clock, units)).value, '2026-09-13T08:03:09.123456');
  assert.equal(picker.validate({ type: 'factory-local', max: precise }, '2026-09-12T08:03:09.123457').valid, false);
  assert.equal(picker.validate({ type: 'factory-local' }, '2026-02-29T08:00:00').valid, false);
  const nativeUnits = picker.precision({ type: 'datetime-local', value: '2026-09-12T08:03:09.123' });
  assert.equal(picker.timeValue(picker.readTime('2026-09-12T08:03:09.123', nativeUnits), nativeUnits), '08:03:09.123');
  for (const value of ['2026-02-29', '1900-02-29', '2026-04-31', '2026-00-01', '2026-13-01', '2026-01-00',
    '0000-01-01', '2026-9-12', '2026/09/12', ' 2026-09-12', '2026-09-12 ', 0, false, {}, []]) invalid(() => F.date(value));
  for (const value of ['2026-09-12', '2026-09-12T24:00', '2026-09-12T08:60', '2026-09-12T08:00:60',
    '2026-09-12T08:00:00Z', '2026-09-12T08:00:00+08:00', '2026-09-12T08:00:00.1234567', '2026-09-12T08:00.1']) {
    invalid(() => F.dateTime(value));
    invalid(() => F.dateTimeWithTitle(value));
  }
  {
    const parseCtx = vm.createContext({ window: {}, __partsExecs: 0 });
    vm.runInContext(
      'const origExec = RegExp.prototype.exec; RegExp.prototype.exec = function (s) { if (this.source.startsWith("^(\\\\d{4})")) globalThis.__partsExecs++; return origExec.call(this, s); };',
      parseCtx
    );
    vm.runInContext(compiledMap.get('WorkbenchFormat.js'), parseCtx, { filename: path.join(appDir, 'WorkbenchFormat.js') });
    const parseMod = parseCtx.__wbRuntime.getModule('WorkbenchFormat.js').default;
    const singlePass = parseMod.dateTimeWithTitle('2026-09-12T08:03:09.123456');
    assert.deepEqual({ ...singlePass }, { text: '2026-09-12 08:03', title: '2026-09-12 08:03:09.123456' });
    assert.equal(parseCtx.__partsExecs, 1, 'R6-OD-32: dateTimeWithTitle parses timestamp parts once');
    parseCtx.__partsExecs = 0;
    const zeroParts = parseMod.rangeParts('2026-09-12T08:03:09.123456', '2026-09-12T08:03:09.123456');
    assert.deepEqual(
      { ...zeroParts },
      {
        startExact: '2026-09-12 08:03:09.123456',
        endExact: '2026-09-12 08:03:09.123456',
        text: '09-12 08:03 至 08:03',
        title: '2026-09-12 08:03:09.123456 至 2026-09-12 08:03:09.123456',
      }
    );
    assert.equal(parseCtx.__partsExecs, 1, 'R7-OD-20e: rangeParts formats zero-duration point instant once');
    parseCtx.__partsExecs = 0;
    assert.equal(parseMod.compactRange('2026-09-12T08:03:09.123456', '2026-09-12T08:03:09.123456'), '09-12 08:03 至 08:03');
    assert.equal(parseCtx.__partsExecs, 1, 'R7-OD-20e: compactRange formats zero-duration point instant once');
  }
  for (const value of ['2026-09-12T08:00:00', '2026-02-29T08:00:00Z', '2026-09-12T24:00:00Z',
    '2026-09-12T08:00:00+24:00', '2026-09-12T08:00:00+08:60', '2026-09-12 08:00:00Z', '2026-09-12T08:00Z', 0]) invalid(() => F.instant(value));
  invalid(() => F.dateTime('2026-09-12T08:00', { seconds: 1 }));
  assert.equal(F.number(123456.25), '123,456.3');
  assert.equal(F.number(0), '0.0');
  assert.equal(F.number(-1234.5, { digits: 2 }), '-1,234.50');
  assert.equal(F.number(1234.5, { digits: 0 }), '1,235');
  assert.equal(F.integerText('0'), '0');
  assert.equal(F.integerText('123'), '123');
  assert.equal(F.integerText('1234'), '1,234');
  assert.equal(F.integerText('9007199254740993'), '9,007,199,254,740,993');
  assert.equal(F.integerText('123456789012345678901234567890'), '123,456,789,012,345,678,901,234,567,890');
  for (const value of ['01', '+1', '-1', '1.0', '1e10', ' 123', '123 ', 123, true, [], {}]) invalid(() => F.integerText(value));
  assert.equal(F.hours(3.25), '3.3 小时');
  assert.equal(F.hours(-1.25, 2), '-1.25 小时');
  // Negative zero and values that round to zero never read as a reduction.
  assert.equal(F.number(-0), '0.0');
  assert.equal(F.number(-0.04), '0.0');
  assert.equal(F.number(-0.06), '-0.1');
  assert.equal(F.hours(-0), '0.0 小时');
  assert.equal(F.percent(-0), '0.0%');
  assert.equal(F.percent(-0.0004), '0.0%');
  // trim keeps entered precision (up to `digits` decimals) instead of padding a fixed one-decimal summary.
  assert.equal(F.number(12.5, { digits: 3, trim: true }), '12.5');
  assert.equal(F.number(2, { digits: 3, trim: true }), '2');
  assert.equal(F.number(0.0833, { digits: 3, trim: true }), '0.083');
  assert.equal(F.number(1234.5678, { digits: 3, trim: true }), '1,234.568');
  assert.equal(F.hours(0.05, { digits: 3, trim: true }), '0.05 小时');
  assert.equal(F.hours(3.25, { digits: 2 }), '3.25 小时');
  for (const hours of [0.123451, 0.123452, 0.0625, 5 / 60]) {
    assert.equal(F.hours(hours, { exact: true }), String(hours) + ' 小时');
  }
  assert.equal(F.hours(0, { exact: true }), '0 小时');
  assert.equal(F.number(-0, { exact: true }), '0');
  invalid(() => F.hours(1, { exact: 'yes' }));
  invalid(() => F.hours(1, { magnitude: 'yes' }));
  for (const bad of [{ magnitude: true }, { magnitude: false }, { magnitude: 'yes' }, { exact: 'yes' }]) invalid(() => F.number(1, bad));
  for (const bad of [{ exact: true }, { exact: false }, { exact: 'yes' }, { magnitude: true }, { magnitude: false }, { magnitude: 'yes' }]) invalid(() => F.percent(0.5, bad));
  // 浏览态工时最多 3 位小数，非零极小值写“不到 0.001 小时”，不与合法 0 混淆。
  assert.equal(F.hours(0, { digits: 3, trim: true, magnitude: true }), '0 小时');
  assert.equal(F.hours(-0, { digits: 3, trim: true, magnitude: true }), '0 小时');
  assert.equal(F.hours(5 / 60, { digits: 3, trim: true, magnitude: true }), '0.083 小时');
  assert.equal(F.hours(0.0004, { digits: 3, trim: true, magnitude: true }), '不到 0.001 小时');
  assert.equal(F.hours(0.0625, { digits: 3, trim: true, magnitude: true }), '0.063 小时');
  assert.equal(F.hours(1.5, { digits: 3, trim: true, magnitude: true }), '1.5 小时');
  assert.equal(F.hours(null, { digits: 3, trim: true, magnitude: true }), '未知');
  // 统一工时浏览展示原语 hoursWithTitle：正文最多 3 位小数去尾零并保护非零极小值，title 保留精确原值，支持 unit: false。
  for (const empty of [null, undefined, '']) {
    assert.deepEqual({ ...F.hoursWithTitle(empty) }, { text: '未知', title: '未知' });
    assert.deepEqual({ ...F.hoursWithTitle(empty, { unit: false }) }, { text: '未知', title: '未知' });
  }
  assert.deepEqual({ ...F.hoursWithTitle(1 / 3) }, { text: '0.333 小时', title: String(1 / 3) + ' 小时' });
  assert.deepEqual({ ...F.hoursWithTitle(1 / 3, { unit: false }) }, { text: '0.333', title: String(1 / 3) });
  assert.deepEqual({ ...F.hoursWithTitle(5 / 60) }, { text: '0.083 小时', title: String(5 / 60) + ' 小时' });
  assert.deepEqual({ ...F.hoursWithTitle(0) }, { text: '0 小时', title: '0 小时' });
  assert.deepEqual({ ...F.hoursWithTitle(-0, { unit: false }) }, { text: '0', title: '0' });
  assert.deepEqual({ ...F.hoursWithTitle(0.0004) }, { text: '不到 0.001 小时', title: '0.0004 小时' });
  assert.deepEqual({ ...F.hoursWithTitle(0.0004, { unit: false }) }, { text: '不到 0.001', title: '0.0004' });
  assert.deepEqual({ ...F.hoursWithTitle(-0.0004, { unit: false }) }, { text: '-不到 0.001', title: '-0.0004' });
  assert.deepEqual({ ...F.hoursWithTitle(1.5, { unit: false }) }, { text: '1.5', title: '1.5' });
  assert.deepEqual({ ...F.hoursWithTitle(1234.5678, { unit: false }) }, { text: '1,234.568', title: '1234.5678' });
  for (const bad of ['1', false, NaN, Infinity, -Infinity, {}, []]) invalid(() => F.hoursWithTitle(bad));
  for (const days of [0.00001, 0.04, 0.25, 3.25, 6.75]) {
    assert.equal(F.number(days, { digits: 20, trim: true }), String(days), 'entered external days must remain visible');
  }
  assert.equal(F.percent(0.5, { digits: 2 }), '50.00%');
  assert.equal(F.percent(0.5, { digits: 2, trim: true }), '50%');
  for (const options of [{ trim: 'yes' }, { digits: 21 }, null, 'x']) invalid(() => F.number(1, options));
  invalid(() => F.hours('1'));
  invalid(() => F.hours(1, { digits: 1.5 }));
  assert.equal(F.percent(0.873), '87.3%');
  assert.equal(F.percent(0), '0.0%');
  assert.equal(F.percent(1, 0), '100%');
  assert.equal(F.percent(1.2), '120.0%');
  assert.equal(F.percent(-0.125, 2), '-12.50%');
  // 日历效率按万分比录入：整个万分比域照原值显示，最小的 0.01% 不变成 0%，整百分不带多余的零。
  assert.deepEqual([0.0001, 0.8025, 0.8, 1, 2].map(F.efficiency), ['0.01%', '80.25%', '80%', '100%', '200%']);
  for (let bp = 1; bp <= 20000; bp += 1) {
    assert.equal(F.efficiency(bp / 10000), String(bp / 100) + '%', 'efficiency ' + bp + 'bp');
  }
  // 资源展示统一为“编码 · 名称”，仅完整编码前缀加分隔符去重，严防 M1 误吞 M10。
  assert.equal(F.resourceLabel('3140073', '三坐标立式加工中心 CFV1050i'), '3140073 · 三坐标立式加工中心 CFV1050i');
  assert.equal(F.resourceLabel('M1', 'M10 加工中心'), 'M1 · M10 加工中心');
  assert.equal(F.resourceLabel('M1', 'M10'), 'M1 · M10');
  assert.equal(F.resourceLabel('M1', 'M1 加工中心'), 'M1 · 加工中心');
  assert.equal(F.resourceLabel('M1', 'M1  车床'), 'M1 · 车床');
  assert.equal(F.resourceLabel('M1', 'M1 · 加工中心'), 'M1 · 加工中心');
  assert.equal(F.resourceLabel('M1', 'M1·车床'), 'M1 · 车床');
  assert.equal(F.resourceLabel('M1', 'M1 ·车床'), 'M1 · 车床');
  assert.equal(F.resourceLabel('M1', 'M1· 车床'), 'M1 · 车床');
  assert.equal(F.resourceLabel('M1', 'M1'), 'M1');
  assert.equal(F.resourceLabel('M1', ''), 'M1');
  assert.equal(F.resourceLabel('M1', null), 'M1');
  assert.equal(F.resourceLabel('', '三坐标立式加工中心 CFV1050i'), '三坐标立式加工中心 CFV1050i');
  assert.equal(F.resourceLabel(null, '三坐标立式加工中心 CFV1050i'), '三坐标立式加工中心 CFV1050i');
  assert.equal(F.resourceLabel(null, undefined), '未知');
  assert.equal(F.resourceLabel('', ''), '未知');
  for (const value of ['12', false, true, NaN, Infinity, -Infinity, {}, []]) invalid(() => F.number(value));
  for (const digits of [-1, 21, 1.5, '2', null]) invalid(() => F.number(1, { digits }));
  for (const value of ['0.1', Infinity, NaN, false]) invalid(() => F.percent(value));
  for (const digits of [-1, 21, 1.5, '2', null]) invalid(() => F.percent(0.5, digits));
  assert.equal(F.reportRevisionValue('effective_processing_hours', null, { hoursApplicable: true }), '未知');
  assert.equal(F.reportRevisionValue('effective_processing_hours', null, { hoursApplicable: false }), '不适用');
  assert.equal(F.reportRevisionValue('completed_quantity', null, { hoursApplicable: false }), '未知');
  assert(Object.isFrozen(F));
  for (const timezone of ['Asia/Shanghai', 'UTC', 'America/New_York']) {
    const result = spawnNodeSync([__filename, '--timezone'], { env: { ...process.env, TZ: timezone } }, `WorkbenchFormat (${timezone})`);
    process.stdout.write(result.stdout);
  }
  process.stdout.write('WorkbenchFormat contracts passed.\n');
}
