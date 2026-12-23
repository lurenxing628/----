import APSWorkbenchTransport from './shared/network/transport.js';
import ResourceTableFilterModel from './ResourceTableFilterModel.js';
import { object, ref48, failure } from './shared/contract/kit.js';

const base = '/api/workbench/v1/calibration';
const defaults = {
  query: '',
  source: null,
  part_ref: null,
  status: 'all',
  deviation: 'all',
  page: 1,
  size: 20,
  sort: 'part_no',
  direction: 'asc',
  column_filters: {},
};
const sorts = {
  part_no: '图号',
  operation_label: '工序名称',
  old_unit_hours: '原单件定额',
  suggested_unit_hours: '建议单件定额',
  sample_count: '可用记录数',
  absolute_deviation_percent: '绝对偏差',
  status: '状态',
};

function input(value = {}) {
  if (!object(value) || Object.keys(value).some((key) => !(key in defaults) && key !== 'snapshot_ref'))
    throw failure('筛选条件不受支持，未切换到其他范围。');
  const result = { ...defaults, ...value };
  if (
    typeof result.query !== 'string' ||
    result.query.length > 200 ||
    result.query.includes('\0') ||
    (result.part_ref !== null && !ref48(result.part_ref)) ||
    ![null, 'internal', 'external', 'unknown'].includes(result.source) ||
    !['all', 'suggested', 'collecting', 'has_samples', 'insufficient_data'].includes(result.status) ||
    !['all', 'over_20_percent'].includes(result.deviation) ||
    !(result.sort in sorts) ||
    !['asc', 'desc'].includes(result.direction) ||
    !Number.isInteger(result.page) ||
    result.page < 1 ||
    result.page > 1000000 ||
    !Number.isInteger(result.size) ||
    result.size < 1 ||
    result.size > 200 ||
    (result.snapshot_ref !== undefined && (typeof result.snapshot_ref !== 'string' || !result.snapshot_ref))
  )
    throw failure('筛选或记录编号无效，请核对后重试。');
  result.query = result.query.trim();
  if (
    !object(result.column_filters) ||
    Object.keys(result.column_filters).some((key) => !(key in sorts) || !object(result.column_filters[key]))
  )
    throw failure('校准列筛选不完整。');
  result.column_filters = ResourceTableFilterModel.rules(result.column_filters);
  return result;
}

// 页面上下文只来自本页快照和执行复盘的返回入口，都只写 scope、table、selected、sample_ref、table_widths。
// 页面状态的键集已由 WorkbenchNavigation.admit 按受控导航声明准入，这里核对取值。
function initial(value) {
  if ((value.selected != null && !ref48(value.selected)) || (value.sample_ref != null && !ref48(value.sample_ref)))
    throw failure('已选记录编号无效。');
  if (
    value.table_widths !== undefined &&
    (!object(value.table_widths) ||
      Object.keys(value.table_widths).some(
        (key) =>
          !(key in sorts) ||
          !Number.isFinite(value.table_widths[key]) ||
          value.table_widths[key] < 56 ||
          value.table_widths[key] > 16384,
      ))
  )
    throw failure('校准表格列宽记录无效。');
  return input({ ...value.scope, ...value.table });
}

// checkSuggestionRef 是要后端核对“还在不在当前筛选结果里”的已选建议（不核对时传 null）：它只换回 checked_suggestion，
// 不进筛选范围，也不进快照票绑定。它是宿主当前的选择，来源已准入（页面上下文经 initial 核对，或取自列表行的 suggestion_ref）。
async function readView(value, signal, checkSuggestionRef) {
  const wanted = input(value);
  if (checkSuggestionRef !== null) wanted.check_suggestion_ref = checkSuggestionRef;
  return APSWorkbenchTransport.read(base, encode(wanted), { signal });
}

async function detail(value, query, signal) {
  const wanted = input(query);
  if (!ref48(value) || !wanted.snapshot_ref) throw failure('所选记录或数据版本缺失。');
  return APSWorkbenchTransport.read(base + '/' + value, encode(wanted), { signal });
}

// 建议行里被模板采用绑定的事实：CalibrationAdoptionAPI.binding 直接按这组键提取绑定字段。
const bindingFields = [
  'template_operation_ref',
  'template_revision',
  'template_snapshot',
  'part_ref',
  'part_no',
  'part_name',
  'sequence',
  'operation_label',
  'source',
  'old_unit_hours',
  'suggested_unit_hours',
  'sample_count',
  'eligible_sample_count',
  'candidate_count',
  'excluded_count',
  'sample_refs',
  'sample_revisions',
  'exclusion_reasons',
  'method_version',
];

function exportReason(data, format) {
  if (!data.page.total) return '当前筛选没有可导出的记录。';
  if (!data.exports.formats.includes(format)) return '当前来源不支持此导出格式。';
  return '';
}

async function download(result, value, format, signal) {
  const query = input(value),
    reason = exportReason(result.data, format);
  if (reason) throw failure(reason);
  query.format = format;
  const file = await APSWorkbenchTransport.download(base + '/export', encode(query), {
    signal,
    types: [APSWorkbenchTransport.types[format]],
  });
  if (
    file.header('X-Workbench-Snapshot-Ref') !== result.meta.snapshot_ref ||
    file.header('X-Workbench-As-Of') !== result.meta.as_of ||
    file.header('X-Workbench-Row-Count') !== String(result.data.page.total)
  )
    throw failure('导出的数据版本或总行数不一致，文件没有保存，请刷新后重试。', { code: 'snapshot_stale' });
  if (signal.aborted) throw failure('导出已取消，文件未保存。');
  APSWorkbenchTransport.saveBlob(file.filename, file.blob);
  return { rows: result.data.page.total };
}

// column_filters 已由 input() 规范成对象；空对象不上送。
function encode(value) {
  const result = { ...value };
  if (Object.keys(result.column_filters).length) result.column_filters = JSON.stringify(result.column_filters);
  else delete result.column_filters;
  return result;
}

function facetScope(value, column) {
  const checked = input(value),
    result = {};
  ['query', 'source', 'part_ref', 'status', 'deviation'].forEach((key) => {
    result[key] = checked[key];
  });
  result.column_filters = Object.fromEntries(Object.entries(checked.column_filters).filter(([key]) => key !== column));
  return result;
}

function facet(kind, request, signal, selection) {
  if (kind !== 'calibration' || !(request.column in sorts)) throw failure('校准列筛选项无效。');
  const { scope, column, ...query } = request;
  return APSWorkbenchTransport.read(
    base + (selection ? '/facet-selection/' : '/facets/') + column,
    { ...query, scope: JSON.stringify(scope) },
    { signal },
  );
}

const facets = (kind, request, signal) => facet(kind, request, signal, false);
const facetSelection = (kind, request, signal) => facet(kind, request, signal, true);

const CalibrationAPI = {
  readView,
  detail,
  download,
  input,
  initial,
  sorts,
  exportReason,
  facetScope,
  bindingFields,
  facets,
  facetSelection,
};

export {
  CalibrationAPI,
  readView,
  detail,
  download,
  input,
  initial,
  sorts,
  exportReason,
  facetScope,
  bindingFields,
  facets,
  facetSelection,
};
export default CalibrationAPI;
