import { check } from './RunCandidateAPI.js';
import G from './RunGenerationContract.js';
import T from './shared/network/transport.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { ref48, localTime } from './shared/contract/kit.js';

const queryKeys = [
  'selected_candidate_ref',
  'reference_candidate_ref',
  'comparison_mode',
  'resource_view',
  'range_start',
  'range_end',
  'snapshot_ref',
];
// 各 *Scope 只保留填了值的筛选（空串、null、undefined 都不进 q）。
function scope(runRef, query) {
  check(ref48(runRef), '请从排产记录打开方案对比。');
  const value = { resource_view: 'selected_batches' };
  queryKeys.forEach((key) => {
    if (query[key] !== undefined && query[key] !== null && query[key] !== '') value[key] = query[key];
  });
  if (value.comparison_mode === undefined && value.reference_candidate_ref !== undefined)
    value.comparison_mode = 'candidates';
  check(
    value.comparison_mode === undefined || ['candidates', 'admission_official'].includes(value.comparison_mode),
    '请选择本次排产的方案或排产时的正式计划进行比较。',
  );
  check(['selected_batches', 'full_candidate'].includes(value.resource_view), '请选择资源统计范围。');
  check(
    value.comparison_mode !== 'admission_official' || value.reference_candidate_ref === undefined,
    '比较方式与比较基准不匹配，请从排产记录重新打开方案对比。',
  );
  ['selected_candidate_ref', 'reference_candidate_ref'].forEach((key) =>
    check(value[key] === undefined || ref48(value[key]), '方案选择已失效，请重新选择。'),
  );
  if (value.range_start !== undefined || value.range_end !== undefined)
    check(
      localTime(value.range_start) && localTime(value.range_end) && value.range_start < value.range_end,
      '请同时填写开始和结束时间，结束须晚于开始。',
    );
  return value;
}
const completionFilters = ['all', 'complete', 'closed_out', 'unfinished', 'ordinary', 'deferred', 'unknown'];
function completionScope(runRef, query) {
  const value = {
    ...scope(runRef, query),
    completion_filter: 'all',
    sort: 'batch_id',
    order: 'asc',
    page: 1,
    size: 20,
  };
  ['completion_filter', 'sort', 'order', 'page', 'size'].forEach((key) => {
    if (query[key] !== undefined && query[key] !== null && query[key] !== '') value[key] = query[key];
  });
  check(ref48(value.selected_candidate_ref), '请选择要查看批次安排的方案。');
  check(
    completionFilters.includes(value.completion_filter) &&
      value.sort === 'batch_id' &&
      ['asc', 'desc'].includes(value.order),
    '批次安排的筛选或排序条件无效，请重新选择。',
  );
  check(
    Number.isInteger(value.page) && value.page > 0 && [20, 50].includes(value.size),
    '批次清单每页支持 20 或 50 条，请重新选择页码。',
  );
  return value;
}
function processScope(runRef, query) {
  const value = { ...scope(runRef, query), sort: 'seq', order: 'asc', page: 1, size: 20 };
  ['process_candidate_ref', 'objective', 'sort', 'order', 'page', 'size'].forEach((key) => {
    if (query[key] !== undefined && query[key] !== null && query[key] !== '') value[key] = query[key];
  });
  if (value.process_candidate_ref === undefined && value.selected_candidate_ref)
    value.process_candidate_ref = value.selected_candidate_ref;
  check(
    value.process_candidate_ref === undefined || ref48(value.process_candidate_ref),
    '优化过程的方案选择已失效，请重新选择方案。',
  );
  check(value.objective === undefined || G.objective(value.objective), '请选择有效的优化方向。');
  check(
    ['seq', 'primary_value'].includes(value.sort) && ['asc', 'desc'].includes(value.order),
    '优化过程的排序条件无效，请重新选择。',
  );
  check(
    Number.isInteger(value.page) && value.page > 0 && [20, 50].includes(value.size),
    '优化过程每页支持 20 或 50 条，请重新选择页码。',
  );
  return value;
}
const colorTiers = ['all', ...Object.keys(WorkbenchTerms.plan_impact_color_tiers)];
function detailScope(runRef, query, section) {
  const value = {
    ...scope(runRef, query),
    page: 1,
    size: 20,
    change_kind: 'all',
    sort: section === 'batches' ? 'worsened' : 'sequence',
    order: section === 'batches' ? 'desc' : 'asc',
  };
  if (section === 'batches') {
    value.delivery_filter = 'all';
    value.color_tier = 'all';
  }
  [
    'page',
    'size',
    'change_kind',
    'sort',
    'order',
    'batch_ref',
    ...(section === 'operations' ? ['resource_ref'] : ['delivery_filter', 'color_tier', 'selected_batch_ref']),
  ].forEach((key) => {
    if (query[key] !== undefined && query[key] !== null && query[key] !== '') value[key] = query[key];
  });
  check(ref48(value.selected_candidate_ref), '请选择需要查看的方案。');
  check(
    Number.isInteger(value.page) && value.page > 0 && [20, 50].includes(value.size),
    '明细每页支持 20 或 50 条，请重新选择页码。',
  );
  if (value.sort === 'current_priority' && query.order === undefined) value.order = 'asc';
  ['batch_ref', 'resource_ref', 'selected_batch_ref'].forEach((key) =>
    check(value[key] === undefined || ref48(value[key]), '明细的批次或资源选择已失效，请重新选择。'),
  );
  if (section === 'batches') {
    check(
      ['all', 'attention', 'overdue', 'deferred', 'unplanned', 'on_time'].includes(value.delivery_filter),
      '请选择需要查看的交付问题。',
    );
    check(colorTiers.includes(value.color_tier), '请选择需要查看的影响档位。');
  }
  return value;
}
const preparationSorts = ['sequence', 'batch_id', 'after_setup_hours', 'after_required_hours', 'setup_delta_hours'];
const changeoverSorts = ['next_start', 'machine_label', 'next_batch_id'];
function preparationScope(runRef, query, section = 'preparation') {
  check(['preparation', 'changeovers'].includes(section), '请选择准备需求或工种切换明细。');
  const value = {
    ...scope(runRef, query),
    page: 1,
    size: 20,
    sort: section === 'preparation' ? 'sequence' : 'next_start',
    order: 'asc',
    ...(section === 'preparation' ? { allocation_state: 'all', work_scope: 'all' } : { event_side: 'all' }),
  };
  [
    'page',
    'size',
    'sort',
    'order',
    'machine_ref',
    ...(section === 'preparation' ? ['batch_ref', 'allocation_state', 'work_scope'] : ['event_side']),
  ].forEach((key) => {
    if (query[key] !== undefined && query[key] !== null && query[key] !== '') value[key] = query[key];
  });
  check(ref48(value.selected_candidate_ref), '请选择需要查看的方案。');
  check(
    Number.isInteger(value.page) && value.page > 0 && [20, 50].includes(value.size),
    '准备与切换明细每页支持 20 或 50 条。',
  );
  ['machine_ref', 'batch_ref'].forEach((key) =>
    check(value[key] === undefined || ref48(value[key]), '准备与切换明细的批次或设备选择已失效，请重新选择。'),
  );
  check(
    ['asc', 'desc'].includes(value.order) &&
      (section === 'preparation' ? preparationSorts : changeoverSorts).includes(value.sort),
    '准备与切换排序无效，请重新选择。',
  );
  check(
    section === 'preparation'
      ? ['all', 'remaining'].includes(value.work_scope) &&
          ['all', ...Object.keys(WorkbenchTerms.preparation_allocations)].includes(value.allocation_state)
      : ['all', 'selected', 'reference'].includes(value.event_side),
    '准备与切换筛选无效，请重新选择。',
  );
  return value;
}
function resourceFilters(query, section = 'resources') {
  const value = { resource_kind: 'machine', grain: 'day', pressure_threshold: 0.9, page: 1, size: 20 };
  const keys = ['resource_kind', 'resource_ref', 'grain', 'pressure_threshold', 'page', 'size'];
  if (section === 'resources') {
    Object.assign(value, {
      pressure_filter: 'all',
      sort: 'after_peak_utilization',
      order: 'desc',
      heatmap_page: 1,
      heatmap_size: 7,
    });
    keys.push('pressure_filter', 'sort', 'order', 'heatmap_page', 'heatmap_size', 'display_start', 'display_end');
  } else keys.push('bucket_start', 'bucket_end');
  keys.forEach((key) => {
    if (query[key] !== undefined && query[key] !== null && query[key] !== '') value[key] = query[key];
  });
  check(['machine', 'operator'].includes(value.resource_kind), '请选择设备或人员。');
  check(value.resource_ref === undefined || ref48(value.resource_ref), '设备或人员选择已失效，请重新选择。');
  check(
    ['hour', 'shift', 'day', 'week'].includes(value.grain) &&
      typeof value.pressure_threshold === 'number' &&
      Number.isFinite(value.pressure_threshold) &&
      value.pressure_threshold > 0 &&
      value.pressure_threshold <= 1,
    '请选择时间粒度与有效的高负荷关注线。',
  );
  const rangeKeys = section === 'resources' ? ['display_start', 'display_end'] : ['bucket_start', 'bucket_end'];
  if (rangeKeys.some((key) => value[key] !== undefined))
    check(
      rangeKeys.every((key) => localTime(value[key])) &&
        value[rangeKeys[0]] < value[rangeKeys[1]] &&
        (section !== 'resources' || value.grain === 'hour'),
      '时段起止要同时填写，结束时间须晚于开始时间。',
    );
  if (section === 'resources')
    check(
      [
        'all',
        'high_pressure',
        'off_shift_actual_work',
        'zero_capacity_reservation',
        'conflicts',
        'unknown',
        'demand_overload',
      ].includes(value.pressure_filter),
      '请选择资源负荷筛选。',
    );
  if (section === 'resource-days') check(ref48(value.resource_ref), '请选择要查看逐日明细的设备或人员。');
  check(
    Number.isInteger(value.page) && value.page > 0 && [20, 50].includes(value.size),
    '资源明细每页支持 20 或 50 条，请重新选择。',
  );
  if (section === 'resources')
    check(
      Number.isInteger(value.heatmap_page) && value.heatmap_page > 0 && [7, 14, 31].includes(value.heatmap_size),
      '热力图每页支持 7、14 或 31 天，请重新选择。',
    );
  if (query.snapshot_ref !== undefined && query.snapshot_ref !== null && query.snapshot_ref !== '')
    value.snapshot_ref = query.snapshot_ref;
  return value;
}
function resourceScope(runRef, query, section = 'resources') {
  const value = { ...scope(runRef, query), ...resourceFilters(query, section) };
  check(ref48(value.selected_candidate_ref), '请选择查看方案及设备或人员。');
  return value;
}
function savedResourceView(query, cohort, comparison) {
  const next = { ...query },
    refs = cohort[next.resource_kind || 'machine'];
  if (next.resource_ref && !refs.includes(next.resource_ref)) {
    delete next.resource_ref;
    delete next.snapshot_ref;
    next.page = 1;
  }
  if (next.display_start && (next.display_start < comparison.range_start || next.display_end > comparison.range_end)) {
    delete next.display_start;
    delete next.display_end;
    delete next.snapshot_ref;
    next.heatmap_page = 1;
  }
  return next;
}
const BASE = '/api/workbench/v1/scheduling/runs/';
const read = (runRef, leaf, query, signal) =>
  T.read(BASE + runRef + '/decision' + leaf, query, { signal, timeout: 60000 });
const RunDecisionAPI = {
  decision(runRef, query, signal) {
    return read(runRef, '', scope(runRef, query), signal);
  },
  decisionSummary(runRef, query, signal) {
    return read(runRef, '/summary', scope(runRef, query), signal);
  },
  resourceWorkspace(runRef, query, savedQuery, signal) {
    const q = scope(runRef, query),
      filters = resourceFilters(savedQuery),
      wire = { ...filters },
      resourceSnapshot = wire.snapshot_ref;
    delete wire.snapshot_ref;
    return read(
      runRef,
      '/resource-workspace',
      { ...q, ...wire, ...(resourceSnapshot !== undefined ? { resource_snapshot_ref: resourceSnapshot } : {}) },
      signal,
    );
  },
  decisionDetails(runRef, q, section, signal) {
    return read(runRef, '/' + section, q, signal);
  },
  completionBatches(runRef, q, signal) {
    return read(runRef, '/completion-batches', q, signal);
  },
  process(runRef, q, signal) {
    return read(runRef, '/process', q, signal);
  },
  referenceWorkspace(runRef, query, signal) {
    const q = { ...scope(runRef, { ...query, comparison_mode: 'admission_official' }) };
    if (query.batch_ref) q.batch_ref = query.batch_ref;
    return read(runRef, '/reference-workspace', q, signal);
  },
  resources(runRef, q, signal) {
    return read(runRef, '/resources', q, signal);
  },
  resourceDays(runRef, q, signal) {
    return read(runRef, '/resource-days', q, signal);
  },
  preparation(runRef, q, signal) {
    return read(runRef, '/preparation', q, signal);
  },
  changeovers(runRef, q, signal) {
    return read(runRef, '/changeovers', q, signal);
  },
  async decisionExport(runRef, query, snapshotRef, format, signal, section) {
    check(['csv', 'xlsx'].includes(format) && typeof snapshotRef === 'string' && snapshotRef.length > 0);
    const detailSection =
      query.filter_section ||
      (['batches', 'operations', 'resources', 'resource-days', 'preparation', 'changeovers', 'process'].includes(
        section,
      )
        ? section
        : null);
    const q =
      detailSection === 'process'
        ? processScope(runRef, query)
        : ['preparation', 'changeovers'].includes(detailSection)
          ? preparationScope(runRef, query, detailSection)
          : ['resources', 'resource-days'].includes(detailSection)
            ? resourceScope(runRef, query, detailSection)
            : detailSection
              ? detailScope(runRef, query, detailSection)
              : scope(runRef, query);
    for (const key of ['page', 'size', 'heatmap_page', 'heatmap_size']) delete q[key];
    const file = await T.download(
      BASE + runRef + '/decision/export',
      { ...q, ...(detailSection ? { filter_section: detailSection } : {}), snapshot_ref: snapshotRef, format, section },
      { signal, timeout: 60000, types: [T.types[format]] },
    );
    check(
      file.header('X-Workbench-Run-Ref') === runRef && file.header('X-Workbench-Snapshot-Ref') === snapshotRef,
      '比较资料已更新，请关闭导出窗口，刷新后重新导出。',
    );
    // 传输层已校验附件、文件名与后缀、格式、魔数与非空；这里只断言本领域业务头。
    const rowCount = file.header('X-Workbench-Row-Count');
    check(rowCount !== null && /^\d+$/.test(rowCount), '导出文件没有读取到内容，请重新点击下载。');
    return { blob: file.blob, row_count: Number(rowCount), filename: file.filename };
  },
  resourceFilters,
  savedResourceView,
  scope,
  detailScope,
  completionScope,
  processScope,
  resourceScope,
  preparationScope,
};
export {
  RunDecisionAPI,
  resourceFilters,
  savedResourceView,
  scope,
  detailScope,
  completionScope,
  processScope,
  resourceScope,
  preparationScope,
};
export default RunDecisionAPI;
