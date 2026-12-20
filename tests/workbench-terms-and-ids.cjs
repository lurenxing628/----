'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../scripts/workbench/compile.cjs');
const root = path.resolve(__dirname, '..');
const appDir = path.join(root, 'frontend/workbench/app');
const compiledMap = new Map(
  compile({
    sources: [
      'WorkbenchTerms.js',
      'ArrangementExecutor.js',
      'WorkbenchReferences.jsx',
      'resource-contract.js',
      'ResourceControls.jsx',
      'WorkbenchDatePickerModel.js',
      'PreflightContract.js',
      'PreflightControls.jsx',
      'BatchSplitPanel.jsx',
      'WorkbenchFormat.js',
      'FieldContract.js',
      'FieldControls.jsx',
    ].map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
    check_combined: false,
  }).outputs.map(out => [out.path, out.code])
);
const React = { createElement(type, props, ...children) {
  const values = { ...props, children: children.flat(Infinity) };
  return typeof type === 'function' ? type(values) : { type, props: values };
} };
const context = vm.createContext({ window: {}, React });
for (const name of ['WorkbenchTerms.js', 'ArrangementExecutor.js', 'WorkbenchReferences.jsx']) {
  vm.runInContext(compiledMap.get(name), context, { filename: name });
}
const T = context.__wbRuntime.getModule('WorkbenchTerms.js').default;
const ArrangementExecutor = context.__wbRuntime.getModule('ArrangementExecutor.js').default;
const { WorkbenchReference: Ref, WorkbenchError: ErrorBox } = context.__wbRuntime.getModule('WorkbenchReferences.jsx');
function text(tree, omitReferences = false) {
  if (tree === null || tree === undefined || tree === false) return '';
  if (typeof tree !== 'object') return String(tree);
  if (omitReferences && tree.type === 'details' && tree.props.className === 'wb-ref') return '';
  return tree.props.children.map(child => text(child, omitReferences)).join('\n');
}
assert.equal(T.overdue_count, '预计超期批次');
assert.equal(T.total_tardiness_hours, '总拖期');
assert.equal(T.candidate, '候选方案');
assert.equal(T.actions.save, '保存');
assert.deepEqual(JSON.parse(JSON.stringify(T)), {
  overdue_count: '预计超期批次', delay_hours: '超期时长', total_tardiness_hours: '总拖期', utilization: '利用率',
  candidate: '候选方案', official_plan: '正式计划', trial: '试调', trial_draft: '试调草稿', trial_scenario: '试调方案',
  hours_unit: '小时', handler: '经办人', recorder: '记录人', owner: '责任人',
  refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑', personal_calendar: '个人日历',
  name_missing: '名称未填写', shared_operation: '共同工序', overdue: '超期',
  current_official: '当前正式', historical_official: '历史正式', baseline_plan: '排产时的正式计划', initial_plan: '初始计划',
  run_statuses: { queued: '等待计算', running: '正在计算', complete: '计算完成', partial: '已产出部分结果', failed: '计算失败', interrupted: '已中断' },
  candidate_statuses: { completed: '计算完成', partial: '工序未排齐' },
  trial_draft_statuses: { editing: '可继续试调', discarded: '已放弃' },
  trial_scenario_status: '已保存',
  trial_change_kinds: { trial_edit: '试调改动', execution_change: '实绩变化', unchanged: '未变' }, trial_machine_change_pending: '换设备待核',
  material_strategies: { strict: '等整批物料齐套', stage: '按工序物料齐套' },
  material_descriptions: { strict: '这批全部用料到齐后，再安排工序开工。', stage: '每道工序只等本序和前序用料，不等后续用料。' },
  execution_states: { unreported: '待报工', started: '已开工', partial: '部分完成', complete: '已完工' },
  retention_reasons: { none: '无', report_protected: '报工保护', group_derived: '合并外协组推导', wip_continuation: '在制续占',
    hold_window: '不重排时段保留', batch_pinned: '批次钉死', baseline_fill: '沿用原计划' },
  plan_impact_color_tiers: { red: '新增超期', orange: '超期加剧', yellow: '顺延或换设备', green: '无变化或提前', neutral: '不可比或待排齐' },
  plan_impact_attributions: { site_deviation: '现场偏差', plan_difference: '方案差' },
  plan_impact_reasons: { original_infeasible: '原安排已不成立' },
  strategy_roles: { insert_only: 'A 原计划不动·见缝插针', rush_minimal_shift: 'B 急单按期·最小顺延（推荐）', global_reoptimize: 'C 全厂重新统筹' },
  downtime_reasons: { maintenance: '计划维护', breakdown: '故障停机', power: '停电/能耗', tooling: '换刀/工装', other: '其他' },
  data_quality: { complete: '完整', incomplete: '不完整', invalid: '需复核' },
  delivery_risks: { overdue: '预计超期', on_time: '预计按期', unknown: '交付待确认', not_applicable: '未指定交期' },
  arrangement_labels: { status: '工序安排', planned_finish: '预计完工', partial_finish: '已安排工序预计结束',
    complete: '工序已排齐', unplanned: '未安排', other_unplanned: '其他未安排', deferred: '缺料未安排' },
  delivery_completion_states: { complete: '工序已排齐', deferred: '因缺料暂未安排', incomplete: '工序未排齐', unknown: '工序安排待确认' },
  resource_kinds: { machine: '设备', operator: '人员' },
  member_units: { batch: '批', operation: '道工序', machine: '台设备', operator: '人', record: '项' },
  skill_levels: { beginner: '初级', normal: '普通', expert: '熟练' }, primary_machine: { no: '否', yes: '是' },
  yes_no: { yes: '是', no: '否' }, op_type_categories: { internal: '自制', external: '外协', both: '自制和外协都可' },
  merge_modes: { separate: '分别设置', merged: '合并设置' },
  batch_priorities: { normal: '普通', urgent: '急件', critical: '特急' },
  batch_statuses: { pending: '未开工', processing: '加工中', completed: '已完成' },
  ready_statuses: { yes: '齐套', partial: '部分齐套', no: '未齐套' }, operation_sources: { internal: '自制', external: '外协' },
  arrangement_executors: { supplier: '外协供应商', unassigned_supplier: '未指定外协供应商', not_applicable: '不适用' },
  plan_memberships: { in_plan: '在当前正式计划里', withdrawn: '已从当前正式计划撤出', not_in_plan: '不在当前正式计划里' },
  split_tiers: { main: '主批', sub: '分卡', child: '子卡' },
  sync_outcomes: { keep: '不变', keep_batch: '保留批次修改', replace: '按新工艺替换', choose: '由你选择', remove: '删除', add: '新增' },
  sync_dispositions: { kept: '保留', replaced: '按新工艺替换', added: '新增', removed: '删除', pending: '待选择' },
  sync_choices: { use_template: '用新工艺', keep_batch: '保留批次现状' },
  generation_groups: { generate: '将生成工序', has_operations: '已有工序，跳过', template_incomplete: '工艺未齐，跳过' },
  resource_statuses: { active: '启用', inactive: '停用', maintain: '停机' },
  missing_resource_policies: { auto_assign: '自动分配', exclude: '暂不排' }, completed_policies: { preserve_actuals: '保留开工和完工记录' },
  resource_views: { selected_batches: '本次选中批次', full_candidate: '整份候选方案' },
  resource_metric_labels: { available_hours: '可排总时长', occupied_hours: '班表内已占时间', summed_load_hours: '班表内逐工序占用合计',
    overlap_hours: '班表内排程冲突额外负荷', outside_calendar_hours: '安排跨度跨非工作时段', utilization_ratio: '班表内占用比例', demand_ratio: '工序合计占用比例',
    span_occupied_hours: '全部已占时间', span_summed_hours: '逐工序占用合计', span_overlap_hours: '排程冲突额外负荷',
    peak_utilization: '单日最高占用比例', balance_cv: '资源占用差异', unknown_days: '班表待确认天数' },
  resource_states: { complete: '资料齐全', partial: '部分资料缺失', unavailable: '资料待确认', not_applicable: '不适用' },
  effort_states: { complete: '完整', partial: '部分', unavailable: '缺少资料', not_applicable: '外协按周期', retained_continuation: '按预计完工续占，本次不计标准工时' },
  metric_scopes: { full_admission: '本次选中的全部批次和工序', selected_batch: '当前查看批次的工序', full_candidate: '本次排产涉及的全部已排工序（自最早开工至最晚完工）', completed_batches_only: '工序已排齐的批次',
    saved_algorithm_batches: '计算时比较的批次', candidate_search: '本次候选搜索', saved_schedule_resources: '计算时保存的时间范围和资源',
    fixed_resource_window: '当前时间范围和设备、人员', fixed_changeover_window: '后一段实占开始时间在当前范围内的设备工种切换',
    common_completed_batches: '两份安排都已排齐工序的批次' },
  delta_states: { comparable: '可比较', different_coverage: '比较范围不同', unavailable: '资料待确认', not_applicable: '本范围不适用' },
  delta_directions: { better: '改善', worse: '增加代价', equal: '持平', neutral: '变化' },
  arrangement_states: { deferred: '待料未排', closed_out: '已结案退出', missing: '未安排', unavailable: '比较基准缺失' },
  changeover_count: '工种切换次数', algorithm_changeover_count: '算法工种切换',
  changeover_name_missing: { machine: '设备名称未保存', type: '工种名称未保存' },
  operation_effort_labels: { setup_standard_hours: '准备标准工时', processing_standard_hours: '加工标准工时', required_standard_hours: '所需标准工时',
    unit_standard_hours: '保存的单件加工定额', standard_total_hours: '保存的总标准工时', target_quantity: '排产目标量', execution_target_quantity: '报工目标量', remaining_quantity: '报工剩余量',
    quantity_basis: '排产数量依据', execution_quantity_basis: '报工数量依据', setup_state: '准备状态', requirement_role: '本次安排方式', external_cycle_days: '外协周期（天）' },
  effort_basis_labels: { runtime_requirement_v1: '排产时保存的工时需求', archived_operation_standard: '保存的工序标准' },
  setup_states: { pending: '尚需准备', retained_in_execution: '沿用开工时的准备', already_completed: '准备已完成', external: '外协按周期', unknown: '准备记录缺失' },
  effort_roles: { new_schedule: '本次需安排', retained: '保留原安排', execution: '已开工工序', completed: '已报完工工序', not_scheduled: '本次未安排', unknown: '安排方式待确认' },
  preparation_allocations: { new_schedule: '本次新排', unplanned: '其他未安排', deferred: '缺料未安排', retained: '保留原安排', execution: '已开工工序', completed: '已报完工工序', external: '外协按周期', unknown: '安排方式待确认' },
  effort_quantity_bases: { piece: '分件工序数量', batch: '批次目标数量', unknown: '数量依据待确认' },
  changeover_sides: { selected: '所选候选', reference: '比较基准' },
  due_states: { specified: '明确交期', unspecified: '未指定交期', invalid: '交期无效' },
  due_issues: { due_date_missing: '交期缺失', due_date_invalid: '交期无效' },
  report_actions: { create: '新增', supplement: '补齐', correct: '更正' },
  report_sources: { manual: '手工填写', excel: 'Excel 导入' },
  actions: { add: '新增', save: '保存', confirm: '确认', cancel: '取消', clear: '清除', import: '导入', export: '导出', download: '下载',
    refresh: '刷新', adopt: '采用' },
  outcomes: { stale: '数据已更新，请刷新后重试。刚才的选择已保留。', unavailable: '此功能尚未开通。' }
});
assert(Object.isFrozen(T.outcomes));
// 执行主体说法跨端同字：前端词表和 ArrangementExecutor 写出的外协执行主体，与后端 core/services/report/plan_labels.py 的常量、
// 复盘与导出共用的计划资源格（planned_review_labels 对外协排程行写出的 planned_resource_label）逐字一致。后端值由 Python 门禁
// （tests/workbench/test_ui_refinement_node_contracts.py arrangement_executor_labels）真实调用后注入。
{
  const backend = JSON.parse(process.env.WORKBENCH_ARRANGEMENT_EXECUTOR_LABELS);
  assert.equal(T.arrangement_executors.not_applicable, backend.not_applicable, '外协工序不占本厂设备人员的说法与后端同字');
  assert.equal(T.arrangement_executors.unassigned_supplier, backend.unassigned_supplier, '没记外协供应商的说法与后端同字');
  assert.equal(ArrangementExecutor.slot('external', '未选设备'), backend.not_applicable, '外协工序的本厂设备、人员位置与后端导出同字');
  assert.equal(ArrangementExecutor.supplierSlot('internal', null), backend.not_applicable, '自制工序的外协供应商位置与后端导出同字');
  assert.equal(ArrangementExecutor.supplierSlot('external', null), backend.unassigned_supplier, '没记供应商的外协供应商位置与后端导出同字');
  for (const row of backend.planned_resource) {
    assert.equal(ArrangementExecutor.summary('external', row.supplier_label, '计划资源：不会用到'), row.planned_resource_label,
      '外协工序的计划资源格与后端 planned_resource_label 同字：' + row.planned_resource_label);
    assert.equal(ArrangementExecutor.supplierText(row.supplier_label), row.planned_resource_label);
  }
}
// 保留标记只看保存的保留原因：none 是按本次排产重新安排，其余原因都画保留标记。
assert(Object.isFrozen(T.retention_reasons));
assert.deepEqual(Object.keys(T.retention_reasons).map(reason => T.is_retained({ retention_reason: reason })), [false, true, true, true, true, true, true]);
// 取值词表：已知字段显示中文，派工规则令牌带参数也能读，不认识的码不显示原文。
assert.equal(T.condition_value('dispatch_mode', 'sgs'), '智能派工');
assert.equal(T.condition_value('dispatch_rule', 'atc:k=4.0'), '综合判断更紧急的先做（交期视野 4.0）');
assert.equal(T.condition_value('dispatch_rule', 'unknown_rule'), '其他派工规则');
assert.equal(T.condition_value('sort_strategy', 'unknown'), '其他取值');
assert.equal(T.condition_value('freeze_window_enabled', 'yes'), '是');
assert.equal(T.condition_value('search_depth_tier', 'deep'), '深入');
assert.equal(T.condition_value('algo_mode', null), '未记录');
// 是/否只给登记过的开关字段；图号、分件编号这类自由文本恰好写成 yes/no 也照原值显示。
assert.equal(T.condition_value('freeze_window_enabled', 'no'), '否');
assert.equal(T.condition_value('auto_assign_enabled', 'yes'), '是');
assert.equal(T.condition_value('part_no', 'yes'), 'yes');
assert.equal(T.condition_value('piece_id', 'no'), 'no');
assert.equal(T.condition_value('due_date', '9999-12-31'), '未指定交期');
assert.equal(T.condition_value('due_date', '2026-10-15'), '2026-10-15');
// 历史条件的受控枚举按业务概念显示中文；status 只在供应商、设备、人员资料行上，取启停状态词表。
assert.deepEqual([['material_strategy', 'strict'], ['missing_resource_policy', 'auto_assign'], ['completed_policy', 'preserve_actuals'],
  ['priority', 'urgent'], ['ready_status', 'partial'], ['source', 'internal'], ['merge_mode', 'merged'], ['is_primary', 'yes'],
  ['execution_state', 'started'], ['target_basis', 'piece'], ['objective', 'min_overdue'], ['objective_name', 'min_tardiness']]
  .map(([field, value]) => T.condition_value(field, value)),
  ['等整批物料齐套', '自动分配', '保留开工和完工记录', '急件', '部分齐套', '自制', '合并设置', '是', '已开工', '分件工序数量', '交期优先', '拖期更轻']);
assert.deepEqual(['active', 'inactive', 'maintain'].map(value => T.condition_value('status', value)), ['启用', '停用', '停机']);
assert.equal(T.condition_value('priority', 'new_priority'), '其他取值');
assert.equal(T.condition_value('status', 'archived'), '其他取值');
assert.equal(T.condition_value('objective', 'new_objective'), '其他优化目标');
assert.equal(T.search_stage('vns'), '换着方式调整排法');
assert.equal(T.process_flag('final'), '最终记录');
assert.equal(T.run_status('interrupted'), '已中断');
assert.equal(T.run_status('new_state'), undefined);
// 试调草稿状态、方案状态与约束检查结果各自独立：草稿状态只有 editing/discarded，方案状态走 trial_scenario_status。
assert.deepEqual(['editing', 'discarded'].map(T.trial_draft_status), ['可继续试调', '已放弃']);
assert.equal(T.trial_draft_status('saved'), undefined);
assert.equal(T.trial_scenario_status, '已保存');
assert.deepEqual(['valid', 'warning', 'blocked'].map(T.trial_constraint_status), ['通过', '有提示', '有冲突，不能采用']);
assert.equal(T.delivery_issue('no_admission_baseline'), '排产时没有正式计划可供对比');
// 试调的约束原因也在同一张表里。
assert.equal(T.delivery_issue('trial_constraints_blocked'), '试调安排有约束冲突');
// 执行状态、停机原因、数据完整性、交付判断各只留一套叫法：现场记录、排产候选、试调、值班台都从这里取。
assert(Object.isFrozen(T.execution_states) && Object.isFrozen(T.downtime_reasons) && Object.isFrozen(T.data_quality) && Object.isFrozen(T.delivery_risks));
assert.equal('rejected' in T.outcomes, false);
assert.equal('failure' in T.outcomes, false);
assert.equal(T.outcomes.done('导入'), '导入已完成。');
assert.equal(T.outcomes.done('导入', '请到批次管理查看'), '导入已完成。请到批次管理查看。');
assert.equal(T.plan_version(3), '正式 v3');
assert.equal(T.download_started('批次.xlsx'), '已交给浏览器下载：批次.xlsx');
assert.equal(T.data_as_of('2026-09-21 16:00'), '本次刷新 2026-09-21 16:00');
assert(Object.isFrozen(T));
assert(Object.isFrozen(T.actions));
assert(!Ref({}), '没有编号时不渲染编号块');
assert(!Ref({ entries: { '资源编号': null, '操作编号': '' } }), '编号全空时不渲染编号块');
const hash = '0123456789abcdef'.repeat(3);
const refs = Ref({ entries: { '排产编号': hash, '操作编号': 'request-123' } });
assert.equal(refs.type, 'details');
assert.equal(refs.props.className, 'wb-ref');
assert.equal(refs.props.open, undefined);
assert(text(refs).includes(hash));
assert.equal(text(refs, true), '');
assert(text(Ref({ value: 0 })).includes('0'));
assert(text(Ref({ value: '<script>bad()</script>' })).includes('<script>bad()</script>'));
assert.equal(Ref({ value: 'r1' }).props.dangerouslySetInnerHTML, undefined);
assert(!ErrorBox({ error: null }), '没有错误时不渲染错误框');
const { failure } = context.__wbRuntime.getModule('shared/contract/kit.js');
const original = failure('请先填写批次数量。', { code: 'quantity.required', requestRef: hash });
const business = ErrorBox({ error: original, fields: [{ path: 'quantity', message: original.message }] });
assert.equal(text(business, true).match(/请先填写批次数量。/g).length, 1);
assert(!text(business, true).includes(hash));
assert(!text(business, true).includes('quantity.required'));
assert(text(business).includes(hash));
assert(text(business).includes('quantity.required'));
for (const message of ['工艺表.xlsx 缺少工序列，请修正后重试。', 'route_template.xlsx 缺少工序列，请修正后重试。', '无法读取 aps.db，请检查文件是否仍在原位置。']) {
  const tree = ErrorBox({ error: failure(message, { code: 'file.invalid' }) });
  assert(text(tree, true).includes(message), 'Keep actionable file context');
  assert(!text(tree, true).includes('file.invalid'));
  assert(text(tree).includes('file.invalid'));
}
// kit 文案里夹着编码、JSON 或异常名时同样只显示兜底句，原文进折叠区。
for (const message of ['HTTP 503: request_failed', 'TypeError: 无法读取', '{"message":"bad"}', '[1,2]', '{}', '引用 ' + hash + ' 已过期', 'request_failed', '资格检查 qualification.empty']) {
  const tree = ErrorBox({ error: failure(message), fallback: '保存未完成，请重试。' });
  assert(text(tree, true).includes('保存未完成，请重试。'));
  assert(!text(tree, true).includes(message));
  assert(text(tree).includes(message));
}
// 不是 kit 统一错误对象的（程序内部 TypeError、浏览器异常、别处 new 出来的 Error），原文再像中文也不当用户文案：
// 界面只显示中文兜底句，原文和错误类型只进折叠的“原始错误信息”。
for (const error of [new TypeError("Cannot read properties of undefined (reading 'data')"), new DOMException('The user aborted a request.', 'AbortError'),
  new Error('请先填写批次数量。')]) {
  const tree = ErrorBox({ error });
  assert.equal(text(tree, true).trim(), '操作未完成，请核对后重试。');
  assert(text(tree).includes('原始错误信息') && text(tree).includes(error.message));
  if (error.name !== 'Error') assert(text(tree).includes(error.name));
}
assert.equal(text(ErrorBox({ error: new RangeError('Invalid time value'), fallback: '候选方案读取失败，请刷新后重试。' }), true).trim(), '候选方案读取失败，请刷新后重试。');
// 只能放一句话的地方（禁用理由）用 errorText，与错误框同一条规则。
const { errorText } = context.__wbRuntime.getModule('WorkbenchReferences.jsx');
assert.equal(errorText(failure('计划已经更新，请刷新后重试。'), '维护状态查询失败。'), '计划已经更新，请刷新后重试。');
assert.equal(errorText(failure('HTTP 503: request_failed'), '维护状态查询失败。'), '维护状态查询失败。');
assert.equal(errorText(new TypeError('Failed to fetch'), '维护状态查询失败。'), '维护状态查询失败。');
assert.equal(errorText(new TypeError('Failed to fetch')), '操作未完成，请核对后重试。');
// 就地标红项由调用方（ResourceControls.ErrorBox）先滤掉；这里只收到剩下的字段行，同一句只显示一次。
const filtered = ErrorBox({ error: failure('必填项未完成。'), hideMessage: true, fields: [
  { path: 'due_date', message: '请选择交期。' }, { path: 'due_date', message: '请选择交期。' }
] });
assert(!text(filtered, true).includes('必填项未完成。'));
assert.equal(text(filtered, true).match(/请选择交期。/g).length, 1);
const diagnosticOnly = ErrorBox({ error: original, hideMessage: true });
assert.equal(diagnosticOnly.type, 'details', '仅剩诊断引用时不渲染空的 .wb-error 红框');
assert.equal(diagnosticOnly.props.className, 'wb-ref');
assert.equal(diagnosticOnly.props.role, undefined);
assert.equal(text(diagnosticOnly.props.children[0]).trim(), '查看标红项的校验详情', '仅剩诊断时使用明确的折叠标题');
assert.equal(text(diagnosticOnly, true).trim(), '');
assert(text(diagnosticOnly).includes(hash));
const fullAlert = ErrorBox({ error: original });
assert.equal(fullAlert.type, 'div');
assert.equal(fullAlert.props.className, 'wb-error');
assert.equal(fullAlert.props.role, 'alert');
assert.equal(text(fullAlert.props.children.find(child => child && child.type === 'details').props.children[0]).trim(), '编号', '带主错误文案的错误框折叠标题仍为编号');
// 穿透真实 ResourceControls.ErrorBox 与 resource-contract.fieldErrors：后端 422 同文 fields 全部被 excludePaths 就地标红后，
// 自动收口为“查看标红项的校验详情”折叠诊断且无 role="alert"；未标红或仍有剩余字段错误时保持带主文案的 .wb-error 红框与“编号”。
{
  const rcContext = vm.createContext({ window: {}, React });
  for (const name of ['WorkbenchReferences.jsx', 'resource-contract.js']) {
    vm.runInContext(compiledMap.get(name), rcContext, { filename: name });
  }
  rcContext.__wbRuntime.setStubs({
    'shared/session/query.js': { useQuery: () => ({ loading: false, error: null, result: null }) },
    'resource-api.js': {},
    'shared/ui/icons.jsx': { WorkbenchIcon: 'icon', TransferIcon: 'transfer-icon' },
    'WorkbenchGuards.js': {},
    'WorkbenchFormat.js': {},
  });
  vm.runInContext(compiledMap.get('ResourceControls.jsx'), rcContext, { filename: 'ResourceControls.jsx' });
  const { failure: rcFailure } = rcContext.__wbRuntime.getModule('shared/contract/kit.js');
  const { ErrorBox: RealErrorBox } = rcContext.__wbRuntime.getModule('ResourceControls.jsx');
  const validation422 = rcFailure('请先填写批次数量。', {
    code: 'validation_error', status: 422, requestRef: hash,
    fields: [{ path: 'quantity', message: '请先填写批次数量。' }],
  });
  const excludedTree = RealErrorBox({ error: validation422, excludePaths: ['quantity'] });
  assert.equal(excludedTree.type, 'details');
  assert.equal(excludedTree.props.className, 'wb-ref');
  assert.equal(excludedTree.props.role, undefined);
  assert.equal(text(excludedTree.props.children[0]).trim(), '查看标红项的校验详情');
  assert.equal(text(excludedTree, true).trim(), '');
  assert(text(excludedTree).includes('validation_error') && text(excludedTree).includes('422') && text(excludedTree).includes(hash));
  assert(!text(excludedTree).includes('原始错误信息'), '同 realm 业务 422 错误不误落入原始错误信息');
  const unexcludedTree = RealErrorBox({ error: validation422, excludePaths: [] });
  assert.equal(unexcludedTree.type, 'div');
  assert.equal(unexcludedTree.props.className, 'wb-error');
  assert.equal(unexcludedTree.props.role, 'alert');
  assert.equal(text(unexcludedTree, true).trim(), '请先填写批次数量。', '未排除字段时只显示业务字段文案，不混入兜底提示');
  assert(!text(unexcludedTree).includes('操作未完成，请核对后重试。') && !text(unexcludedTree).includes('原始错误信息'));
  assert.equal(text(unexcludedTree.props.children.find(child => child && child.type === 'details').props.children[0]).trim(), '编号');
  const partial422 = rcFailure('请先填写批次数量。', {
    code: 'validation_error', status: 422, requestRef: hash,
    fields: [{ path: 'quantity', message: '请先填写批次数量。' }, { path: 'due_date', message: '请选择交期。' }],
  });
  const partialTree = RealErrorBox({ error: partial422, excludePaths: ['quantity'] });
  assert.equal(partialTree.type, 'div');
  assert.equal(partialTree.props.className, 'wb-error');
  assert.equal(partialTree.props.role, 'alert');
  assert.equal(text(partialTree, true).trim(), '请选择交期。', '部分标红时仅展示剩余未标红字段文案，不混入兜底提示');
  assert(!text(partialTree).includes('操作未完成，请核对后重试。') && !text(partialTree).includes('原始错误信息'));
  assert.equal(text(partialTree.props.children.find(child => child && child.type === 'details').props.children[0]).trim(), '编号');
}
// 齐套规则只有 strict 和 stage；值域外的 split 按记录无效显示，关闭检查时也不能回显成正在生效。
assert.equal(T.material_strategy('strict', false), '未启用（齐套检查已关闭）');
assert(Object.isFrozen(T.material_descriptions));

function load(name) {
  vm.runInContext(compiledMap.get(name), context, { filename: name });
}
function nodes(tree, predicate) {
  if (!tree || typeof tree !== 'object') return [];
  return (predicate(tree) ? [tree] : []).concat(tree.props.children.flatMap(child => nodes(child, predicate)));
}
let id = 0;
React.useId = () => 'material-test-' + ++id;
context.__wbRuntime.setStub('ResourceControls.jsx', {
  ErrorBox,
  Button: props => React.createElement('button', props, ...props.children),
  Field: props => React.createElement('label', props, ...props.children),
  FieldCell: props => props.children,
});
load('WorkbenchFormat.js'); load('WorkbenchDatePickerModel.js'); load('RunPresentation.js'); load('PreflightContract.js'); load('PreflightControls.jsx');
const C = context.__wbRuntime.getModule('PreflightContract.js'), refA = 'a'.repeat(48), refB = 'b'.repeat(48);
const input = { ...C.initialState(undefined).draft, batch_refs: [refA], start_date: '2026-10-08', end_date: '2026-10-14', material_strategy: 'stage' };
const removed = Object.freeze({ ...input, material_strategy: 'split' });
assert.throws(() => C.initialState(removed), /请核对已选批次/, 'A split entry is rejected, never rewritten to strict');
assert.match(C.admitDraft(removed).error.message, /请核对已选批次/, 'Draft input outside strict/stage is rejected');
const patches = [], props = { value: input, bounds: C.admitDraft(input).bounds, onChange: value => patches.push(JSON.parse(JSON.stringify(value))), onInspectMaterials() {}, disabled: false };
const ruleTree = context.__wbRuntime.getModule('PreflightControls.jsx').Rules(props);
const holdInputs = nodes(ruleTree, node => node.type === 'input' && node.props['data-picker-type'] === 'factory-local');
assert.equal(holdInputs.length, 2, 'HoldWindow inputs use factory-local text picker');
const materialGroup = nodes(ruleTree, node => node.type === 'fieldset')[0];
const materialRadios = nodes(materialGroup, node => node.type === 'input' && node.props.type === 'radio');
assert.equal(materialRadios.length, 2, 'Quantity splitting is not a third material rule');
materialRadios[0].props.onChange();
assert.deepEqual(patches.pop(), { material_strategy: 'strict' }, 'Choosing a rule must not secretly enable readiness checking');
assert.equal(nodes(ruleTree, node => node.type === 'button' && text(node) === '检查物料可开工数量').length, 1);
const uncheckedTree = context.__wbRuntime.getModule('PreflightControls.jsx').Rules({ ...props, value: { ...input, ready_check: false, material_strategy: 'strict' } });
assert(nodes(uncheckedTree, node => node.type === 'fieldset')[0].props.disabled);
assert(nodes(nodes(uncheckedTree, node => node.type === 'fieldset')[0], node => node.type === 'input').every(node => node.props.disabled));
assert(nodes(uncheckedTree, node => node.type === 'button' && text(node) === '检查物料可开工数量')[0].props.disabled);

// 拆批数量面板紧挨「检查物料可开工数量」那一行，留在规则栏里（拆批只改选批次、进行中锁住范围与检查见 scheduling_preferences_contract.cjs 9b）。
const splitPanel = React.createElement('SplitPanelFixture', {});
const expandedRows = nodes(context.__wbRuntime.getModule('PreflightControls.jsx').Rules({ ...props, splitExpanded: true, materialPanel: splitPanel }),
  node => node.props.className === 'pf-rows')[0];
const actionRow = expandedRows.props.children.findIndex(node => node && node.props && node.props.className === 'pf-split-action');
assert(actionRow >= 0, 'The rule column carries the split action');
assert.equal(expandedRows.props.children[actionRow + 1], splitPanel, 'Quantity inputs appear directly beside the action, inside the rule column');

// 直接调用拆批面板组件：useState 按调用序存槽，其余 Hook 只给一次渲染所需的行为。
let stateCursor = 0; const states = [];
React.useState = initial => { const slot = stateCursor++; if (!(slot in states)) states[slot] = typeof initial === 'function' ? initial() : initial;
  return [states[slot], value => { states[slot] = typeof value === 'function' ? value(states[slot]) : value; }]; };
React.useMemo = fn => fn(); React.useCallback = fn => fn; React.useRef = value => ({ current: value }); React.useEffect = () => {}; React.useLayoutEffect = () => {};

let reads = 0;
context.__wbRuntime.setStubs({
  'BatchSplitPanel.jsx': undefined,
  'BatchAPI.js': { create: () => ({ detail() { reads++; throw new Error('Disabled panel must not read'); } }) },
  'BatchContract.js': {},
  'shared/session/command-session.js': { useCommand: () => ({ busy: false, phase: 'idle', reset: () => true, clearRejection: () => false }) },
  'ResourceForms.jsx': { Feedback: () => null },
});
load('BatchSplitPanel.jsx'); stateCursor = 0; states.length = 0;
const disabledPanel = context.__wbRuntime.getModule('BatchSplitPanel.jsx')({ refs: [refA], day: input.start_date, disabled: true });
assert(nodes(disabledPanel, node => node.type === 'input')[0].props.disabled);
nodes(disabledPanel, node => node.type === 'button' && text(node) === '预检可开工数量')[0].props.onClick();
assert.equal(reads, 0);
// 拆批面板的按钮与说明和详情拆批窗共用同一完整条件，不再无条件标“可留空”或说“可做数量”。
assert.match(text(disabledPanel), /前的到料计算；\s*有物料需求时，数量留空按最多可拆数量预检；没有物料需求时必须填写\s*。预检不会修改批次。/);
assert.doesNotMatch(text(disabledPanel), /可做数量|查看数量|可留空/);

// Report rejections, withdrawal preview and import rows share complete, readable conflict facts.
load('FieldContract.js'); load('FieldControls.jsx');
const conflicts = [
  { code: 'downstream_requires_completion', operation_ref: 'c'.repeat(48), operation_code: 'STRESS-B-001_20',
    batch_id: 'STRESS-B-001', operation_label: '20 热处理', piece_id: null,
    message: '后道工序的实际执行依赖本工序完工',
    plan: { plan_ref: 'd'.repeat(48), task_ref: 'e'.repeat(48), version: 5, start: '2026-10-20T08:30:17.123456', end: '2026-10-23T08:00:00' } },
  { code: 'downstream_requires_completion', operation_ref: 'f'.repeat(48), operation_code: 'STRESS-B-001_30',
    batch_id: 'STRESS-B-001', operation_label: '30 检验', piece_id: 'A',
    message: '后道工序的实际执行依赖本工序完工',
    plan: { plan_ref: 'd'.repeat(48), task_ref: '1'.repeat(48), version: 5, start: '2026-10-26T10:44:00', end: '2026-10-26T13:44:00' } }
];
// The transport's unified error is the kit failure: conflicts sit beside message and code.
const rejected = { phase: 'idle', busy: false, error: failure('请先处理下面列出的影响。', { code: 'constraint_conflict', conflicts, status: 409 }) };
const failureTree = context.__wbRuntime.getModule('FieldControls.jsx').Feedback({ command: rejected }), visibleFailure = text(failureTree, true);
for (const label of ['20 热处理', '30 检验', '分件 A']) assert(visibleFailure.includes(label));
assert.equal((visibleFailure.match(/后道工序的实际执行依赖本工序完工/g) || []).length, 2);
assert.equal((visibleFailure.match(/请先处理下面列出的影响/g) || []).length, 1);
assert(visibleFailure.includes('正式 v') && visibleFailure.includes('08:30:17.123456') && visibleFailure.includes('2026-10-26'));
for (const conflict of conflicts) {
  assert(text(failureTree).includes(conflict.operation_ref) && text(failureTree).includes(conflict.plan.task_ref));
  assert(!visibleFailure.includes(conflict.operation_ref) && !visibleFailure.includes(conflict.code));
}
assert(!context.__wbRuntime.getModule('FieldControls.jsx').Conflicts({ rows: [] }), '没有冲突时不渲染冲突列表');
process.stdout.write('WorkbenchTerms, references and material rule contracts passed (isolated React element fixture).\n');
