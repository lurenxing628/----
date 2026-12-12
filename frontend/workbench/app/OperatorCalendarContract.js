import APSWorkPeriods from './WorkPeriods.js';
import { workPart } from './CalendarContract.js';
import { failure, dateRange } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
// 个人日历只描述"这个人这天哪几个时段上班"，工时由后端按工作时段算。
const effText = value => String(Number((value * 100).toPrecision(15)));

// 草稿里的上班安排（工作时段与两项许可）与全局日历同一份规则（CalendarContract.workPart）：上班 / 休息来回切换只换 type；
// 原本是休息日的一天没有自己的工作时段，先放默认工作时段，普通件和急件都可以，第一次改上班就用它。
function draftOf(value) {
  if (!value.explicit) return { explicit: false, type: 'work', eff: '100',
    allowNormal: 'yes', allowUrgent: 'yes', note: '', periods: value.default_periods };
  const rest = value.day_type === 'holiday';
  return {
    explicit: true,
    type: rest ? 'rest' : 'work',
    ...workPart(rest, value.periods, value.allow_normal, value.allow_urgent, value.default_periods),
    eff: effText(value.efficiency),
    note: value.remark === null ? '' : value.remark
  };
}
function input(draft, original) {
  const fields = { type: draft.type, allowNormal: draft.allowNormal, allowUrgent: draft.allowUrgent };
  if (draft.type === 'rest') {
    fields.allowNormal = 'no'; fields.allowUrgent = 'no';
  } else {
    const efficiency = Number(draft.eff.trim());
    // 提交前只确认能解析成有限数；取值范围由后端校验，422 带字段路径。
    if (!draft.eff.trim() || !Number.isFinite(efficiency))
      throw failure('请填写有效的效率。', { fields: [{ path: 'fields.eff', message: '请输入有效数字。' }] });
    if (!original.explicit || draft.eff !== effText(original.efficiency)) fields.eff = efficiency;
  }
  const periods = draft.type === 'rest' ? [] : draft.periods;
  const issue = APSWorkPeriods.validate(periods);
  if (issue) throw failure(issue, { fields: [{ path: 'fields.periods', message: issue }] });
  fields.periods = periods;
  const note = draft.note.trim();
  fields.note = note === '' ? null : note;
  return fields;
}
// 没有单独设置的一天按默认安排排产（有班次的人按班次轮换，没选班次的人按全局工作日历）；月历、范围预检和面板说明都用这个叫法。
const defaultText = '按默认安排';
// 单独设置的一天能不能排产：有工作时段，且普通件、急件至少一类允许。月历格子和范围预检逐日文字都按它说。
const schedulable = value => value.periods.length > 0 && (value.allow_normal === 'yes' || value.allow_urgent === 'yes');
function tag(value) {
  if (!value.explicit) return { tone: 'none', text: defaultText };
  if (!schedulable(value)) return { tone: 'rest', text: '休息' };
  return { tone: 'cfg', text: APSWorkPeriods.describe(value.periods) };
}
// 范围设置与单日保存同一份字段（input）：上班带齐工作时段、效率和两项许可；备注只在勾选「同时替换备注」时带上，
// 不勾就逐日保留各天原来的备注。清除不带字段。
function rangeInput({ range, draft, replaceNote }) {
  const request = { ...dateRange(range), scope: range.scope, operation: range.operation };
  if (range.operation === 'delete') return request;
  const fields = input(draft, { explicit: false });
  if (!replaceNote) delete fields.note;
  return { ...request, fields };
}
// 范围预检逐日结果的叫法（后端 operator_calendars.py 的 _preview_day）。
const results = Object.freeze({ new: '新增单独设置', update: '改成新安排', unchanged: '不变', delete: '清除，恢复默认' });
const allowText = value => value === 'yes' ? '允许' : '不允许';
// 预检里一天的安排：上班写出登记的工作时段、效率和两项许可；登记为上班却没有工作时段、或两类都不允许时，写明这一天排不了产。
function dayText(value) {
  if (!value.explicit) return defaultText;
  const parts = value.day_type === 'holiday' ? ['休息'] : ['上班 ' + APSWorkPeriods.describe(value.periods),
    '效率 ' + effText(value.efficiency) + '%', '普通件' + allowText(value.allow_normal), '急件' + allowText(value.allow_urgent)];
  if (value.day_type !== 'holiday' && !schedulable(value)) parts.push('这一天排不了产');
  if (value.remark !== null) parts.push('备注：' + value.remark);
  return parts.join(' · ');
}
const APSOperatorCalendar = { draftOf, input, tag, rangeInput, results, dayText, defaultText };
export { APSOperatorCalendar, draftOf, input, tag, rangeInput, results, dayText, defaultText };
export default APSOperatorCalendar;
