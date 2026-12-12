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
// 一天草稿里的上班安排（工作时段与两项许可），全局与个人日历的草稿共用这一份。
// 上班 / 休息来回切换只换 type，这份安排原样保留，含用户明确清空的空时段和手动改的许可。
// 原本休息、自己没存工作时段的一天，先放默认工作时段，普通件和急件都可以，第一次改上班就用它；
// 自己存着时段的休息日（全局日历文件导入的假期带工时）用它自己存的时段和许可。
function workPart(rest, periods, allowNormal, allowUrgent, defaultPeriods) {
  if (rest && !periods.length) return { periods: defaultPeriods, allowNormal: 'yes', allowUrgent: 'yes' };
  return { periods, allowNormal, allowUrgent };
}
function draft(value) {
  if (Array.isArray(value)) return { type: 'work', periods: value, eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '' };
  const fields = value.fields;
  return { type: fields.type,
    ...workPart(fields.type === 'rest', fields.periods, fields.allowNormal, fields.allowUrgent, value.default_periods),
    eff: displayNumber(fields.eff), note: fields.note ?? '' };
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
  return { ...merged, notice: reconcileNotice(merged) };
}
// 原来就登记为休息日的一天（范围设置没有原行）。仍选休息时原样保存：不发时段，已登记的时段和许可都不变。
const storedRest = original => Boolean(original && original.explicit && original.fields.type === 'rest');
function input(value, original) {
  const keepExistingRestPeriods = storedRest(original) && value.type === 'rest';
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
const APSCalendarContract = { path, workPart, draft, sameWorkdaySchedule, sameDraft, reconcile, storedRest, input, tag, displayNumber };
export { APSCalendarContract, path, workPart, draft, sameWorkdaySchedule, sameDraft, reconcile, storedRest, input, tag, displayNumber };
export default APSCalendarContract;
