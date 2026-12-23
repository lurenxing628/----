import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { failure, localSecond, parseDecimalText, sameFieldValue } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
// 报工状态与报工类型都取全站词表：现场记录、现场实际甘特、报表中心、工时校准与排产候选、值班台用同一套叫法，不再各自造词。
const states = WorkbenchTerms.execution_states;
const reportActions = WorkbenchTerms.report_actions;
const fields = [
  'completed_quantity',
  'actual_start',
  'actual_end',
  'effective_processing_hours',
  'actual_machine_ref',
  'actual_operator_ref',
  'remark',
];
const fieldNames = {
  completed_quantity: '本次完成数量',
  actual_start: '实际开工',
  actual_end: '本次实际完工',
  effective_processing_hours: '有效工时',
  actual_machine_ref: '实际设备',
  actual_operator_ref: '实际人员',
  remark: '作业备注',
};
const fieldKinds = {
  completed_quantity: 'number',
  actual_start: 'second',
  actual_end: 'second',
  effective_processing_hours: 'number',
  actual_machine_ref: 'exact',
  actual_operator_ref: 'exact',
  remark: 'exact',
};
const sameField = (key, a, b) => sameFieldValue(fieldKinds[key] || 'exact', a, b);
// 外协工序不占本厂设备人员、也不填有效工时：这三项锁定，也不随报工提交。
const externalExcluded = ['actual_machine_ref', 'actual_operator_ref', 'effective_processing_hours'];
// 人员缺这台设备授权、技能又对得上时，服务端以这个码拒绝，表单据此请用户二选一后换新操作编号重新提交。
const coverChoiceCode = 'operator_machine_not_authorized';
const coverChoices = { temporary_cover: '仅本次临时顶班', grant_machine_permission: '永久加入授权并提交' };
// 已结案批次的原报工只能维护有效工时和备注；补齐动作不能改已有值；外协工序不占本厂设备人员、也不填有效工时。
function fieldReadonly(task, record, action, key) {
  if (Boolean(task.execution.closed_out_maintenance) && !['effective_processing_hours', 'remark'].includes(key))
    return true;
  if (task.source === 'external' && externalExcluded.includes(key)) return true;
  if (action === 'supplement' && record && record[key] != null && record[key] !== '') return true;
  return false;
}
// 计划应做数量缺失的三种说法：现场记录、现场实际甘特、计划甘特提示共用，不再各写一份。
const quantityReasons = {
  plan_target_not_recorded: '原计划未记录应做数量',
  plan_target_unavailable: '原计划应做数量读不到',
  plan_target_invalid: '原计划应做数量无效',
};
const quantity = (value, options = { digits: 0 }) =>
  typeof value === 'string' ? WorkbenchFormat.integerText(value) : WorkbenchFormat.number(value, options);
// 有效工时按录入精度最多显示三位小数，极小正工时显示「不到 0.001」不误读为 0；单位由表头或调用处补，没填写由调用处的 WorkbenchFormat.currentReportValue 写。
const hours = (value) => WorkbenchFormat.magnitude(value, { digits: 3, trim: true });
const pieceLabel = (value) => (value.piece_id === null ? '共同工序' : '分件 ' + value.piece_id);
// context 是已校验过的任务、记录或预检上下文；关闭的上下文没有 write_token、capabilities 为空，原因都在 blocked_reasons 里
// （core/models/workbench_execution_input.py closed_write_context）。
function blocked(context, action) {
  if (context.write_token && context.capabilities[action] === true) return '';
  const targeted = context.blocked_reasons.filter((item) => item.action === action);
  const applicable = targeted.length ? targeted : context.blocked_reasons.filter((item) => !item.action);
  const reasons = (applicable.length ? applicable : context.blocked_reasons).map((item) => item.message);
  return reasons.length ? reasons.join('；') : '本页数据已过期，请刷新后重试。';
}
function draft(record) {
  return Object.fromEntries(
    fields
      .map((key) => [key, record && record[key] != null ? String(record[key]) : ''])
      .concat([
        ['reason', ''],
        ['declared_operator', ''],
      ]),
  );
}
// 提交载荷：新增时 record 为 null；choice 是缺授权二选一里选的 coverChoices 键，没选时为 null。
function input(value, { task, record, action, choice }) {
  const result = {},
    errors = [];
  const bad = (path, message) => errors.push({ path, message });
  fields.forEach((key) => {
    if (task.source === 'external' && externalExcluded.includes(key)) return;
    let v = value[key];
    if (['completed_quantity', 'effective_processing_hours'].includes(key)) {
      // 提交前只确认能解析成十进制有限数（空白视为清空，绝不当成 0）；取值范围由后端校验，422 带字段路径。
      const trimmed = v == null ? '' : String(v).trim();
      const number = parseDecimalText(trimmed);
      if (trimmed !== '' && number === null)
        bad(key, key === 'completed_quantity' ? '请填写有效的数量。' : '请填写有效的工时。');
      v = trimmed === '' ? null : number;
    } else if (key === 'actual_start' || key === 'actual_end') {
      const trimmed = v == null ? '' : String(v).trim();
      v = trimmed ? (trimmed.length === 16 ? trimmed + ':00' : trimmed) : null;
      if (v !== null && !localSecond(v)) bad(key, '请按 2026-09-13 08:30 这样填写；未知时请清除。');
    } else if (key.endsWith('_ref')) v = v === '' ? null : v;
    if (!record || !sameField(key, v, record[key])) result[key] = v;
  });
  if (choice) result[choice] = true;
  if (record) {
    // 补齐只填原来空着的项，原因可以不写；更正改的是已有事实，必须写原因。
    if (action === 'correct' && !value.reason.trim()) bad('reason', '请填写更正原因。');
    if (!Object.keys(result).length) throw failure('内容没有变化。');
    result.original_revision_ref = record.revision_ref;
    result.reason = value.reason.trim();
  } else result.source = 'manual';
  // 补齐不改已有值、完工不早于开工、工时不超过起止时长这些业务规则由后端校验，422 带字段路径。
  if (errors.length) throw failure('请核对标红的项。', { fields: errors });
  result.declared_operator = value.declared_operator.trim();
  return result;
}
const display = (value) => (value === null || value === undefined || value === '' ? '未知' : String(value));
// Report times are second-precision (see the time pattern and step="1" inputs): seconds stay visible whenever they are
// not :00, so nothing is lost while whole-minute times read as minutes. WorkbenchFormat has no auto option yet.
const hasSeconds = (value) => typeof value === 'string' && /:\d\d:(?!00(?:\.0+)?$)\d\d(?:\.\d+)?$/.test(value);
const date = (value) => WorkbenchFormat.dateTime(value, { seconds: hasSeconds(value), fractions: true });
const FieldContract = {
  states,
  reportActions,
  fields,
  fieldNames,
  fieldKinds,
  sameField,
  fieldReadonly,
  coverChoiceCode,
  coverChoices,
  blocked,
  draft,
  input,
  display,
  date,
  quantity,
  hours,
  pieceLabel,
  quantityReasons,
};
export {
  FieldContract,
  states,
  reportActions,
  fields,
  fieldNames,
  fieldKinds,
  sameField,
  fieldReadonly,
  coverChoiceCode,
  coverChoices,
  blocked,
  draft,
  input,
  display,
  date,
  quantity,
  hours,
  pieceLabel,
  quantityReasons,
};
export default FieldContract;
