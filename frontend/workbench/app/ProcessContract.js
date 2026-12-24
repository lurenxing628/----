import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { failure, trimPySpace } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const stages = [
  ['', '全部', 'total'],
  ['route', '待完善路线', 'route'],
  ['source', '待定归属', 'source'],
  ['hours', '待填工时', 'hours'],
  ['ready', '已就绪', 'ready'],
];
const sorts = [
  ['business_code', '图号'],
  ['label', '零件名称'],
  ['operation_count', '工序数量'],
  ['stage', '进度'],
];
const columns = sorts.map(([key, title], index) => ({
  key,
  title,
  numeric: key === 'operation_count',
  width: [140, 150, 90, 350][index],
}));
const groupIndex = (groups) => new Map(groups.map((row) => [row.ref, row]));
function groupCycle(row, groups) {
  if (row.external_days_source !== 'group') return null;
  const group = groups.get(row.external_group_ref);
  return '整组 ' + String(group.total_days) + ' 天 · 工序 ' + group.start_sequence + ' 至 ' + group.end_sequence;
}
function previewBody(mode, routeRaw, rows, snapshot) {
  let body;
  if (mode === 'text') body = { mode, route_raw: routeRaw };
  else {
    const fields = [];
    const input = rows.map((row, index) => {
      const raw = trimPySpace(row.seq),
        digits = raw.replace(/^0+/, '') || '0';
      let seq = null;
      if (
        !/^\d+$/.test(raw) ||
        digits === '0' ||
        digits.length > 16 ||
        (digits.length === 16 && digits > '9007199254740991')
      )
        fields.push({
          path: 'rows.' + index + '.seq',
          message: '第 ' + (index + 1) + ' 行工序号必须是正整数，而且不能超出可用范围。',
        });
      else seq = Number(digits);
      return { seq, op_type_name: row.op_type_name };
    });
    if (fields.length) throw failure('请核对逐行输入。', { fields: fields });
    body = { mode: 'rows', rows: input };
  }
  if (snapshot) body.snapshot_ref = snapshot;
  return body;
}
function sourceLabel(value) {
  return WorkbenchTerms.operation_sources[value] || '归属未定';
}
// 工种类别（internal / external / both）能否承接归属 source；归属页换归属时只清掉不相容的工种。
const supportsSource = (category, source) => category === source || category === 'both';
function valueText(value) {
  return value === null
    ? '未填写'
    : WorkbenchFormat.number(value, { digits: 4, trim: true }) + (value <= 0 ? ' · 请复核' : '');
}
const stageNames = { route: '工艺路线', source: '归属', hours: '工时定额', ready: '已就绪' };
const workflowStateLabels = { confirmed: '已齐', missing: '待录入', unconfirmed: '待补' };
// 工序还在等选什么：后端在工序上给 pending（不缺为 null，否则是 { code, message, candidate_count }），在零件上给
// relationships.pending_counts；归属页在草稿上按同一口径即时算（ProcessSourceEditor 的 draftPending）。四种原因的界面文案只在这里取。
const pendingCodes = Object.freeze([
  'op_type_required',
  'source_choice_required',
  'supplier_choice_required',
  'no_supplier_available',
]);
const pendingLabels = Object.freeze({
  op_type_required: '待选工种',
  source_choice_required: '待选自制或外协',
  supplier_choice_required: '待选供应商',
  no_supplier_available: '无人承接',
});
// 每种原因等的是哪一项；各表把醒目标识放在工种、归属或供应商那一列。
const pendingFields = Object.freeze({
  op_type_required: 'op_type',
  source_choice_required: 'source',
  supplier_choice_required: 'supplier',
  no_supplier_available: 'supplier',
});
const pendingTone = (code) => (code === 'no_supplier_available' ? 'danger' : 'warn');
// sourceFirst 只由归属页传：工种和归属都空时，工种选择窗按归属筛工种，要先选自制或外协；只读页面照旧显示原因。
function pendingText(pending, sourceFirst = false) {
  if (pending.code === 'supplier_choice_required') return '待选供应商 · 有 ' + pending.candidate_count + ' 家可选';
  if (pending.code === 'no_supplier_available') return '无人承接 · 暂无可用供应商';
  if (pending.code === 'op_type_required' && sourceFirst) return '待选工种 · 请先选自制或外协';
  return pendingLabels[pending.code];
}
const pendingAt = (pending, field) => pending !== null && pendingFields[pending.code] === field;
const pendingRowStyle = (pending) =>
  pending === null
    ? undefined
    : { background: pendingTone(pending.code) === 'danger' ? 'var(--ui-danger-bg)' : 'var(--ui-warning-bg)' };
// 一组工序的待选原因（null 表示不缺）按原因计数，与 relationships.pending_counts 同形。
function pendingCounts(pendings) {
  const counts = Object.fromEntries(pendingCodes.map((code) => [code, 0]));
  pendings.forEach((pending) => {
    if (pending !== null) counts[pending.code] += 1;
  });
  return counts;
}
// 按原因计数的醒目标识，只列有工序的原因。
const pendingCountItems = (counts) =>
  pendingCodes
    .filter((code) => counts[code] > 0)
    .map((code) => ({ code, tone: pendingTone(code), text: pendingLabels[code] + ' ' + counts[code] + ' 道' }));
function workflowStateLabel(key, state) {
  return state === 'locked' ? (key === 'source' ? '待路线齐全' : '待归属齐全') : workflowStateLabels[state];
}
function stageLabel(key) {
  return stageNames[key];
}
// 归属预检交代的拟建外协段：保存后按默认合并规则新增，整段只算一次统一周期。
function createdGroupText(group) {
  return (
    '保存后将新增合并外协组 ' +
    group.start_sequence +
    ' 至 ' +
    group.end_sequence +
    '，供应商 ' +
    group.supplier_label +
    '，按统一周期 ' +
    WorkbenchFormat.number(group.total_days, { digits: 4, trim: true }) +
    ' 天计算一次。'
  );
}
const APSProcessContract = {
  stages,
  columns,
  groupIndex,
  groupCycle,
  previewBody,
  sourceLabel,
  supportsSource,
  valueText,
  workflowStateLabel,
  stageLabel,
  pendingTone,
  pendingText,
  pendingAt,
  pendingRowStyle,
  pendingCounts,
  pendingCountItems,
  createdGroupText,
};

export {
  APSProcessContract,
  stages,
  columns,
  groupIndex,
  groupCycle,
  previewBody,
  sourceLabel,
  supportsSource,
  valueText,
  workflowStateLabel,
  stageLabel,
  pendingTone,
  pendingText,
  pendingAt,
  pendingRowStyle,
  pendingCounts,
  pendingCountItems,
  createdGroupText,
};
export default APSProcessContract;
