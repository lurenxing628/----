import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { failure, trimPySpace } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
const stages = [['', '全部', 'total'], ['route', '待完善路线', 'route'], ['source', '待定归属', 'source'], ['hours', '待填工时', 'hours'], ['ready', '已就绪', 'ready']];
const sorts = [['business_code', '图号'], ['label', '零件名称'], ['operation_count', '工序数量'], ['stage', '进度']];
const columns = sorts.map(([key, title], index) => ({ key, title, numeric: key === 'operation_count', width: [140, 150, 90, 350][index] }));
const groupIndex = groups => new Map(groups.map(row => [row.ref, row]));
function groupCycle(row, groups) {
  if (row.external_days_source !== 'group') return null;
  const group = groups.get(row.external_group_ref);
  return '整段 ' + String(group.total_days) + ' 天 · 工序 ' + group.start_sequence + ' 至 ' + group.end_sequence;
}
function previewBody(mode, routeRaw, rows, snapshot) {
  let body;
  if (mode === 'text') body = { mode, route_raw: routeRaw };
  else {
    const fields = [];
    const input = rows.map((row, index) => {
      const raw = trimPySpace(row.seq), digits = raw.replace(/^0+/, '') || '0';
      let seq = null;
      if (!/^\d+$/.test(raw) || digits === '0' || digits.length > 16 || digits.length === 16 && digits > '9007199254740991')
        fields.push({ path: 'rows.' + index + '.seq', message: '第 ' + (index + 1) + ' 行工序号必须是正整数，而且不能超出可用范围。' });
      else seq = Number(digits);
      return { seq, op_type_name: row.op_type_name };
    });
    if (fields.length) throw failure('请核对逐行输入。', { fields: fields });
    body = { mode: 'rows', rows: input };
  }
  if (snapshot) body.snapshot_ref = snapshot;
  return body;
}
function sourceLabel(value) { return WorkbenchTerms.operation_sources[value] || '未归类'; }
function valueText(value) { return value === null ? '未填写' : WorkbenchFormat.number(value, { digits: 4, trim: true }) + (value <= 0 ? ' · 请复核' : ''); }
const stageNames = { route: '工艺路线', source: '归属', hours: '工时定额', ready: '已就绪' };
const workflowStateLabels = { confirmed: '已确认', missing: '待录入', unconfirmed: '待确认' };
function workflowStateLabel(key, state) {
  return state === 'locked' ? (key === 'source' ? '待路线确认' : '待归属确认') : workflowStateLabels[state];
}
function stageLabel(key) { return stageNames[key]; }
const APSProcessContract = { stages, columns, groupIndex, groupCycle, previewBody, sourceLabel, valueText, workflowStateLabel, stageLabel };

export {
  APSProcessContract,
  stages,
  columns,
  groupIndex,
  groupCycle,
  previewBody,
  sourceLabel,
  valueText,
  workflowStateLabel,
  stageLabel
};
export default APSProcessContract;
