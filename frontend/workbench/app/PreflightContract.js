import RunGenerationContract from './RunGenerationContract.js';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import { object, ref48, isDate, localTime, moveDay, failure } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，元信息在 .meta（as_of 及按需 source_stamp）。
// 本文件另外保证：排产检查结果对应本次范围与规则。
const own = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
const fields = [
  'batch_refs',
  'start_date',
  'end_date',
  'ready_check',
  'material_strategy',
  'missing_resource_policy',
  'completed_policy',
];
// 不重排时段：不带这个键 = 按交付设置；null = 本次不设；{start, end} = 本次单独填的时段。
const HOLD_MESSAGE = '不重排时段要填完整的开始和结束时刻，开始要早于结束，并且在排产日期范围内。';
const SCOPE_MESSAGE = '请核对已选批次、排产日期范围和本次排产规则。';
// 排产日期是工厂日历日：判日与加减天数都走 kit 的纯日历算术，不受浏览器时区影响；日期的取值范围由后端校验。
// 时刻走工厂本地时间（整秒或 6 位非零微秒）；存储/地址入口认规范 isoformat，编辑草稿经 factoryTime 一次规整并校验范围（止日次日 00:00:00 也在范围里）。
function holdBounds(start, end) {
  if (!isDate(start) || !isDate(end) || start > end) return null;
  return { min: start + 'T00:00:00', max: moveDay(end, 1) + 'T00:00:00' };
}
function parseHoldPoint(value, normalize) {
  if (typeof value !== 'string') return '';
  if (!normalize) return localTime(value) ? value : '';
  try {
    return WorkbenchDatePickerModel.factoryTime(value);
  } catch (_) {
    return '';
  }
}
function checkHold(value, bounds, normalize) {
  if (value === null) return { value: null, problem: '' };
  if (!object(value) || Object.keys(value).length !== 2) return { value: null, problem: HOLD_MESSAGE };
  const start = parseHoldPoint(value.start, normalize),
    end = parseHoldPoint(value.end, normalize);
  if (!start || !end || start >= end || !bounds || start < bounds.min || end > bounds.max)
    return { value: null, problem: HOLD_MESSAGE };
  return { value: { start, end }, problem: '' };
}
function refs(value) {
  return Array.isArray(value) && value.every(ref48) && new Set(value).size === value.length;
}
function admit(value, normalizeHold) {
  let prepared = value;
  if (object(prepared) && prepared.material_strategy === undefined)
    prepared = { ...prepared, material_strategy: 'strict' };
  if (object(prepared) && prepared.hold_window === undefined && own(prepared, 'hold_window')) {
    prepared = { ...prepared };
    delete prepared.hold_window;
  }
  const bounds = object(prepared) ? holdBounds(prepared.start_date, prepared.end_date) : null;
  const hasHold = Boolean(object(prepared) && own(prepared, 'hold_window'));
  const hold = hasHold ? checkHold(prepared.hold_window, bounds, normalizeHold) : { value: undefined, problem: '' };
  const optional = ['hold_window', 'search_depth_tier'].filter((key) => object(prepared) && own(prepared, key)),
    keys = fields.concat(optional);
  const scopeInvalid =
    !object(prepared) ||
    Object.keys(prepared).length !== keys.length ||
    !keys.every((key) => own(prepared, key)) ||
    !refs(prepared.batch_refs) ||
    !bounds ||
    !['strict', 'stage'].includes(prepared.material_strategy) ||
    (prepared.material_strategy === 'stage' && !prepared.ready_check) ||
    typeof prepared.ready_check !== 'boolean' ||
    !['auto_assign', 'exclude'].includes(prepared.missing_resource_policy) ||
    prepared.completed_policy !== 'preserve_actuals' ||
    (own(prepared, 'search_depth_tier') && !RunGenerationContract.searchDepthTier(prepared.search_depth_tier));
  if (scopeInvalid || hold.problem) {
    const error = scopeInvalid
      ? failure(SCOPE_MESSAGE)
      : failure(hold.problem, { fields: [{ path: 'hold_window', message: hold.problem }] });
    return { input: null, bounds, error, holdProblem: hold.problem };
  }
  const normalized = Object.fromEntries(
    fields.map((key) => [key, key === 'batch_refs' ? prepared[key].slice().sort() : prepared[key]]),
  );
  if (hasHold) normalized.hold_window = hold.value;
  if (own(prepared, 'search_depth_tier')) normalized.search_depth_tier = prepared.search_depth_tier;
  return { input: normalized, bounds, error: null, holdProblem: '' };
}
function admitDraft(value) {
  return admit(value, true);
}
// 运行草稿 = 长期排产偏好（排产范围与规则）+ 可选的当次搜索深度 search_depth_tier。排产偏好只记前者；当次档位只随
// 这次排产检查（改期重排、明确返回链带回的草稿），全新进入和侧栏回来按偏好与运行配置的默认档位。
function splitRunDraft(input) {
  const { search_depth_tier: tier, ...preference } = input;
  return { preference, tier };
}
function joinRunDraft(preference, tier) {
  return tier === undefined ? preference : { ...preference, search_depth_tier: tier };
}
const QUICK_WINDOW_PRESETS = Object.freeze([
  ['7d', '近7天', 6],
  ['1m', '近1月', 29],
  ['3m', '近3月', 89],
  ['6m', '近半年', 179],
]);
function windowEndForPreset(start, offsetDays) {
  return moveDay(start, offsetDays);
}
function defaults(defaultWindow) {
  // 默认 7 天起止窗口由后端偏好首读按服务端工厂日期单一交付，浏览器不再各自推算“今日”。
  const start_date = defaultWindow ? defaultWindow.start_date : '';
  const end_date = defaultWindow ? defaultWindow.end_date : '';
  return {
    batch_refs: [],
    start_date,
    end_date,
    ready_check: true,
    material_strategy: 'strict',
    missing_resource_policy: 'auto_assign',
    completed_policy: 'preserve_actuals',
  };
}
// 键集、范围与单批定位的互斥、return_to 已由 WorkbenchNavigation.admit 按受控导航声明准入；这里核对取值并规整成排产输入。
// return_to 不进排产输入，由页面原样记住。
function initialState(context, defaultWindow) {
  if (context === undefined) {
    const value = defaults(defaultWindow);
    return { value, bounds: holdBounds(value.start_date, value.end_date) };
  }
  const value = defaults(defaultWindow);
  fields.concat(['hold_window', 'search_depth_tier']).forEach((key) => {
    if (own(context, key)) value[key] = context[key];
  });
  if (context.scope !== undefined) {
    const scope = context.scope;
    if (
      !object(scope) ||
      scope.source !== 'production' ||
      !refs(scope.batch_refs) ||
      Object.keys(scope).some((key) => !['source', 'batch_refs'].includes(key))
    )
      throw failure('排产范围无法确认，请重新选择批次。');
    value.batch_refs = scope.batch_refs;
  }
  if (context.entity_ref !== undefined) {
    if (!ref48(context.entity_ref)) throw failure('这个批次已失效，请点「选择批次」重新选。');
    value.batch_refs = [context.entity_ref];
  }
  const admitted = admit(value, false);
  if (admitted.error) throw admitted.error;
  return { value: admitted.input, bounds: admitted.bounds };
}
const RESOURCE_GAP_CODES = Object.freeze([
  'machine_missing',
  'operator_missing',
  'operator_skill_missing',
  'machine_authorization_missing',
]);
const TASK_STATUS_LABELS = Object.freeze({
  eligible: '资料有效',
  auto_assign_required: '待自动分配',
  skipped: '本次跳过',
  blocked: '缺资料或超范围',
  protected: '已开工保护',
});
function isActiveHeld(row) {
  return Boolean(row.held) && !row.blocked;
}
function isDataGapTask(row) {
  return row.issues.some((item) => item.code === 'operation_blocked');
}
function isMissingResourceTask(row) {
  return row.issues.some((item) => RESOURCE_GAP_CODES.includes(item.code));
}
const TASK_BUCKETS = Object.freeze({
  eligible: Object.freeze({
    label: '资料有效',
    countKey: 'ready_tasks',
    match: (row) =>
      !row.blocked && (row.status === 'eligible' || (row.status === 'auto_assign_required' && Boolean(row.held))),
  }),
  auto_assign_required: Object.freeze({
    label: '待自动分配',
    countKey: 'auto_assign_required',
    match: (row) => row.status === 'auto_assign_required' && !row.blocked && !row.held,
  }),
  skipped: Object.freeze({
    label: '本次跳过',
    countKey: 'skipped_tasks',
    match: (row) => row.status === 'skipped',
  }),
  blocked: Object.freeze({
    label: '排产受阻',
    countKey: 'blocked_tasks',
    match: (row) => Boolean(row.blocked),
  }),
  data_gap: Object.freeze({
    label: '缺资料或超范围',
    countKey: null,
    match: isDataGapTask,
  }),
  missing_resource: Object.freeze({
    label: '缺资源',
    countKey: 'missing_resource_tasks',
    match: isMissingResourceTask,
  }),
  protected: Object.freeze({
    label: '已开工保护',
    countKey: 'protected_tasks',
    match: (row) => row.status === 'protected',
  }),
});
const METRIC_ITEMS = Object.freeze([
  ['selected_tasks', '范围内工序'],
  [TASK_BUCKETS.eligible.countKey, TASK_BUCKETS.eligible.label],
  [TASK_BUCKETS.auto_assign_required.countKey, TASK_BUCKETS.auto_assign_required.label],
  [TASK_BUCKETS.skipped.countKey, TASK_BUCKETS.skipped.label],
  [TASK_BUCKETS.blocked.countKey, TASK_BUCKETS.blocked.label],
  ['no_route_batches', '未生成工艺批次'],
  ['actual_fact_tasks', '已开工工序'],
]);
const DETAIL_STATUS_FILTERS = Object.freeze([
  ['all', '全部'],
  ['blocked', TASK_BUCKETS.blocked.label],
  ['data_gap', TASK_BUCKETS.data_gap.label],
  ['missing_resource', TASK_BUCKETS.missing_resource.label],
  ['auto_assign_required', TASK_BUCKETS.auto_assign_required.label],
  ['skipped', TASK_BUCKETS.skipped.label],
  ['protected', TASK_BUCKETS.protected.label],
  ['eligible', TASK_BUCKETS.eligible.label],
]);
function matchesDetailFilter(row, key) {
  if (key === 'all') return true;
  return TASK_BUCKETS[key].match(row);
}
function taskStatusLabel(row) {
  if (isActiveHeld(row) && row.status === 'auto_assign_required') return TASK_STATUS_LABELS.eligible;
  const base = TASK_STATUS_LABELS[row.status];
  return row.blocked && row.status !== 'blocked' ? base + ' · ' + TASK_BUCKETS.blocked.label : base;
}
const PreflightContract = {
  admitDraft,
  initialState,
  splitRunDraft,
  joinRunDraft,
  windowEndForPreset,
  QUICK_WINDOW_PRESETS,
  RESOURCE_GAP_CODES,
  TASK_STATUS_LABELS,
  TASK_BUCKETS,
  METRIC_ITEMS,
  DETAIL_STATUS_FILTERS,
  isDataGapTask,
  isMissingResourceTask,
  matchesDetailFilter,
  taskStatusLabel,
};
export {
  PreflightContract,
  admitDraft,
  initialState,
  splitRunDraft,
  joinRunDraft,
  windowEndForPreset,
  QUICK_WINDOW_PRESETS,
  RESOURCE_GAP_CODES,
  TASK_STATUS_LABELS,
  TASK_BUCKETS,
  METRIC_ITEMS,
  DETAIL_STATUS_FILTERS,
  isDataGapTask,
  isMissingResourceTask,
  matchesDetailFilter,
  taskStatusLabel,
};
export default PreflightContract;
