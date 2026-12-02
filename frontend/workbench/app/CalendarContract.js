import C from './resource-contract.js';
import APSWorkPeriods from './WorkPeriods.js';
import { failure, parseDecimalText, sameNumText, sameTrimText, samePeriods, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const path = '/api/workbench/v1/calendar';
const keys = ['type', 'periods', 'eff', 'allowNormal', 'allowUrgent', 'note'];
// 工厂日历日的判定与算术（isDate、monthDays、moveDay 等）统一在 shared/contract/kit.js。
function displayNumber(value) {
  if (!Number.isFinite(value)) return String(value);
  const tidy = Number(value.toPrecision(15));
  return String(Math.abs(value - tidy) <= Math.abs(value) * Number.EPSILON * 2 ? tidy : value);
}
function draft(value) {
  if (Array.isArray(value)) return { type: 'work',
    periods: value, defaultPeriods: value,
    eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '' };
  return { type: value.fields.type, allowNormal: value.fields.allowNormal, allowUrgent: value.fields.allowUrgent,
    defaultPeriods: value.default_periods,
    periods: value.fields.periods,
    eff: displayNumber(value.fields.eff), note: value.fields.note ?? '' };
}
function switchType(value, type) {
  if (type !== 'work' || value.type !== 'rest' || value.periods.length) return { ...value, type };
  return { ...value, type, periods: value.defaultPeriods, allowNormal: 'yes', allowUrgent: 'yes' };
}
function effNumber(value) {
  const result = parseDecimalText(value);
  // 提交前只确认能解析成十进制有限数；取值范围由后端校验，422 带字段路径。
  if (result === null)
    throw failure('请填写有效的效率。', { fields: [{ path: 'fields.eff', message: '请输入有效数字。' }] });
  return result;
}
function sameWorkdaySchedule(a, b) {
  return a.type === b.type && (a.type === 'rest'
    || (samePeriods(a.periods, b.periods) && sameNumText(a.eff, b.eff)
      && a.allowNormal === b.allowNormal && a.allowUrgent === b.allowUrgent));
}
function sameDraft(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  return sameWorkdaySchedule(a, b) && sameTrimText(a.note, b.note);
}
function reconcile(local, beforeDay, afterDay) {
  const previous = draft(beforeDay), fresh = draft(afterDay);
  const typeChanged = local.type !== previous.type || fresh.type !== previous.type;
  const specs = typeChanged
    ? [
        {
          keys: ['type', 'periods', 'eff', 'allowNormal', 'allowUrgent'],
          label: '工作日安排',
          same: sameWorkdaySchedule
        },
        { key: 'note', label: '备注', kind: 'trim' }
      ]
    : [
        ...(fresh.type === 'work' ? [
          { key: 'periods', label: '工作时段', kind: 'periods' },
          { key: 'eff', label: '效率', kind: 'number' },
          { key: 'allowNormal', label: '允许普通件', kind: 'exact' },
          { key: 'allowUrgent', label: '允许急件', kind: 'exact' }
        ] : []),
        { key: 'note', label: '备注', kind: 'trim' }
      ];
  const merged = reconcileDraft(local, previous, fresh, specs);
  merged.draft.defaultPeriods = fresh.defaultPeriods;
  return { ...merged, notice: reconcileNotice(merged) };
}
function input(value, original) {
  const keepExistingRestPeriods = Boolean(original && original.explicit && original.fields.type === 'rest' && value.type === 'rest');
  const periods = value.type === 'rest' ? [] : value.periods;
  const issue = APSWorkPeriods.validate(periods);
  if (issue) throw failure(issue, { fields: [{ path: 'fields.periods', message: issue }] });
  const note = value.note.trim();
  const converted = {
    type: value.type,
    ...(keepExistingRestPeriods ? {} : { periods }),
    note: note === '' ? null : note
  };
  if (value.type === 'work') {
    Object.assign(converted, { eff: effNumber(value.eff), allowNormal: value.allowNormal, allowUrgent: value.allowUrgent });
  }
  // A default date has no stored row; creating it must not inherit different domain defaults.
  if (!original || !original.explicit) return converted;
  const output = {};
  keys.forEach(key => {
    if (!C.own(converted, key)) return;
    const before = original.fields[key];
    const unchanged = key === 'periods' ? samePeriods(converted[key], before)
      : key === 'eff' ? sameNumText(converted[key], before)
      : key === 'note' ? sameTrimText(converted[key], before)
      : converted[key] === before;
    if (!unchanged) output[key] = converted[key];
  });
  // 休息日改工作日必须明确带上工作时段：哪怕和原来一样（全部移除就是明确 0 工时），后端都不替它沿用。
  if (value.type === 'work' && original.fields.type === 'rest') output.periods = converted.periods;
  return output;
}
// 月历格子里的工时带单位显示，数字格式和单位统一走 WorkbenchFormat，不在这里手拼“小时”。
const hoursText = value => APSWorkPeriods.duration(value);
function tag(row) {
  const working = row.effective.is_working;
  let text = working ? hoursText(row.fields.hours) : '休';
  let tone = row.is_weekend ? 'we' : '';
  if (row.explicit) {
    tone = row.is_weekend === working ? 'rest' : working ? 'cfg' : 'we';
    text = row.is_weekend && working ? '加班 ' + hoursText(row.fields.hours) : !row.is_weekend && !working ? '调休' : text;
    if (working && row.fields.allowNormal !== row.fields.allowUrgent) text += row.fields.allowNormal === 'yes' ? ' · 仅普通件' : ' · 仅急件';
  }
  return { tone, text };
}
const APSCalendarContract = { path, draft, sameWorkdaySchedule, sameDraft, reconcile, switchType, input, tag, displayNumber };
export { APSCalendarContract, path, draft, sameWorkdaySchedule, sameDraft, reconcile, switchType, input, tag, displayNumber };
export default APSCalendarContract;
