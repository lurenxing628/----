import C from './resource-contract.js';
import {
  failure,
  parseDecimalText,
  reconcileDraft,
  reconcileNotice,
  sameNumText,
  samePeriods,
  sameTrimText,
} from './shared/contract/kit.js';
import WorkbenchFormat from './WorkbenchFormat.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const path = '/api/workbench/v1/calendar';
const keys = ['type', 'periods', 'eff', 'allowNormal', 'allowUrgent', 'note'];
// 工厂日历日的判定与算术（isDate、monthDays、moveDay 等）统一在 shared/contract/kit.js。
// 工作时段（全局日历、个人日历、默认工作时间与班次档共用）在前端只编辑与展示：段数、起止、重叠、跨度和首段从当天开始
// 都只由后端准入（core/models/calendar_periods.py），422 带字段路径，由表单按路径整组标红。
const clockMinutes = (text) => Number(text.slice(0, 2)) * 60 + Number(text.slice(3));
// 一组时段逐段起止之差的合计（小时），只供实时展示；起止没填齐的一段不计。
function periodHours(periods) {
  return (
    periods.reduce((total, row) => {
      if (!row.start || !row.end) return total;
      const start = clockMinutes(row.start),
        end = clockMinutes(row.end);
      return total + end - start + (end <= start ? 1440 : 0);
    }, 0) / 60
  );
}
function periodsText(periods) {
  return (
    periods
      .map((row) => (row.day_offset ? '次日 ' : '') + row.start + '–' + (row.end <= row.start ? '次日 ' : '') + row.end)
      .join('、') || '无工作时段'
  );
}
// 工作日却没有可排工时：全局日历和个人日历编辑这一天时按草稿实时显示，不拦保存。事实句与日历文件导入预检
// （calendar_files/files.py 的 zero_hour_workday_note）相同，后半句的操作提示针对表单控件：只补时段、两项许可都不允许仍排不了产。
const zeroHoursNote =
  '这一天是工作日，但可排工时是 0，排产时一道工序也排不进来。要设为工作日请填写工作时间，并把要排的类别设为允许；要休息请改选休息日。';
function isZeroSchedulableWorkday(draft) {
  return (
    draft.type === 'work' && (draft.periods.length === 0 || (draft.allowNormal === 'no' && draft.allowUrgent === 'no'))
  );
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
  if (Array.isArray(value))
    return { type: 'work', periods: value, eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '' };
  const fields = value.fields;
  return {
    type: fields.type,
    ...workPart(fields.type === 'rest', fields.periods, fields.allowNormal, fields.allowUrgent, value.default_periods),
    eff: String(fields.eff),
    note: fields.note ?? '',
  };
}
function effNumber(value) {
  const result = parseDecimalText(value);
  // 提交前只确认能解析成十进制有限数；取值范围由后端校验，422 带字段路径。
  if (result === null)
    throw failure('请填写有效的效率。', { fields: [{ path: 'fields.eff', message: '请输入有效数字。' }] });
  return result;
}
function sameWorkdaySchedule(a, b) {
  return (
    a.type === b.type &&
    (a.type === 'rest' ||
      (samePeriods(a.periods, b.periods) &&
        sameNumText(a.eff, b.eff) &&
        a.allowNormal === b.allowNormal &&
        a.allowUrgent === b.allowUrgent))
  );
}
function sameDraft(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  return sameWorkdaySchedule(a, b) && sameTrimText(a.note, b.note);
}
function reconcile(local, beforeDay, afterDay) {
  const previous = draft(beforeDay),
    fresh = draft(afterDay);
  const typeChanged = local.type !== previous.type || fresh.type !== previous.type;
  const specs = typeChanged
    ? [
        {
          keys: ['type', 'periods', 'eff', 'allowNormal', 'allowUrgent'],
          label: '工作日安排',
          same: sameWorkdaySchedule,
        },
        { key: 'note', label: '备注', kind: 'trim' },
      ]
    : [
        ...(fresh.type === 'work'
          ? [
              { key: 'periods', label: '工作时段', kind: 'periods' },
              { key: 'eff', label: '效率', kind: 'number' },
              { key: 'allowNormal', label: '允许普通件排产', kind: 'exact' },
              { key: 'allowUrgent', label: '允许急件排产', kind: 'exact' },
            ]
          : []),
        { key: 'note', label: '备注', kind: 'trim' },
      ];
  const merged = reconcileDraft(local, previous, fresh, specs);
  return { ...merged, notice: reconcileNotice(merged) };
}
// 原来就登记为休息日的一天（范围设置没有原行）。仍选休息时原样保存：不发时段，已登记的时段和许可都不变。
const storedRest = (original) => Boolean(original && original.explicit && original.fields.type === 'rest');
function input(value, original) {
  const keepExistingRestPeriods = storedRest(original) && value.type === 'rest';
  const periods = value.type === 'rest' ? [] : value.periods;
  const note = value.note.trim();
  const converted = {
    type: value.type,
    ...(keepExistingRestPeriods ? {} : { periods }),
    note: note === '' ? null : note,
  };
  if (value.type === 'work') {
    Object.assign(converted, {
      eff: effNumber(value.eff),
      allowNormal: value.allowNormal,
      allowUrgent: value.allowUrgent,
    });
  }
  // A default date has no stored row; creating it must not inherit different domain defaults.
  if (!original || !original.explicit) return converted;
  const output = {};
  keys.forEach((key) => {
    if (!C.own(converted, key)) return;
    const before = original.fields[key];
    const unchanged =
      key === 'periods'
        ? samePeriods(converted[key], before)
        : key === 'eff'
          ? sameNumText(converted[key], before)
          : key === 'note'
            ? sameTrimText(converted[key], before)
            : converted[key] === before;
    if (!unchanged) output[key] = converted[key];
  });
  // 休息日改工作日必须明确带上工作时段：哪怕和原来一样（全部移除就是明确 0 工时），后端都不替它沿用。
  if (value.type === 'work' && original.fields.type === 'rest') output.periods = converted.periods;
  return output;
}
// 月历格子里的工时带单位显示，数字格式和单位统一走 WorkbenchFormat，不在这里手拼“小时”。
const hoursText = (value) => WorkbenchFormat.hoursMinutes(value);
function tag(row) {
  const working = row.effective.is_working;
  let text = working ? hoursText(row.fields.hours) : '休';
  let tone = row.is_weekend ? 'we' : '';
  if (row.explicit) {
    tone = row.is_weekend === working ? 'rest' : working ? 'cfg' : 'we';
    text =
      row.is_weekend && working ? '加班 ' + hoursText(row.fields.hours) : !row.is_weekend && !working ? '调休' : text;
    if (working && row.fields.allowNormal !== row.fields.allowUrgent)
      text += row.fields.allowNormal === 'yes' ? ' · 仅普通件' : ' · 仅急件';
  }
  return { tone, text };
}
const APSCalendarContract = {
  path,
  periodHours,
  periodsText,
  zeroHoursNote,
  isZeroSchedulableWorkday,
  workPart,
  draft,
  sameWorkdaySchedule,
  sameDraft,
  reconcile,
  storedRest,
  input,
  tag,
};
export {
  APSCalendarContract,
  path,
  periodHours,
  periodsText,
  zeroHoursNote,
  isZeroSchedulableWorkday,
  workPart,
  draft,
  sameWorkdaySchedule,
  sameDraft,
  reconcile,
  storedRest,
  input,
  tag,
};
export default APSCalendarContract;
