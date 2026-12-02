import APSWorkPeriods from './WorkPeriods.js';
import { failure } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
// 个人日历只描述"这个人这天哪几个时段上班"，工时由后端按工作时段算。
const effText = value => String(Number((value * 100).toPrecision(15)));

function draftOf(value) {
  if (!value.explicit) return { explicit: false, type: 'work', eff: '100',
    allowNormal: 'yes', allowUrgent: 'yes', note: '', periods: value.default_periods };
  return {
    explicit: true,
    periods: value.periods,
    type: value.day_type === 'holiday' ? 'rest' : 'work',
    eff: effText(value.efficiency),
    allowNormal: value.allow_normal, allowUrgent: value.allow_urgent, note: value.remark === null ? '' : value.remark
  };
}
// 只有从休息改回上班且当前时段已清空时才补默认工作时间；已经是上班或草稿里还有逐段时段时保持原样。
function switchType(day, draft, type) {
  if (type !== 'work' || draft.type !== 'rest' || draft.periods.length) return { ...draft, type };
  return { ...draft, type, periods: day.default_periods };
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
function tag(value) {
  if (!value.explicit) return { tone: 'none', text: '按班次' };
  if (!value.periods.length || value.allow_normal === 'no' && value.allow_urgent === 'no')
    return { tone: 'rest', text: '休息' };
  return { tone: 'cfg', text: APSWorkPeriods.describe(value.periods) };
}
const APSOperatorCalendar = { draftOf, switchType, input, tag };
export { APSOperatorCalendar, draftOf, switchType, input, tag };
export default APSOperatorCalendar;
