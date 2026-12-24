// 用户可见文案的前端词表与句式模板。词表决策：.codestable/compound/2026-09-13-decision-ui-copy-glossary.md
import WorkbenchFormat from './WorkbenchFormat.js';
import { depthTiers, objectiveLabel } from './RunGenerationContract.js';
import { isDate } from './shared/contract/kit.js';

const sentence = (text) => (/[。！？；]$/.test(text) ? text : text + '。');
const countText = (value) => WorkbenchFormat.number(value, { digits: 0 });

// 缺料和其他未安排工序可以出现在同一批次，摘要按工序分别列出。
function missingArrangements(unplannedCount, deferredCount) {
  if (unplannedCount == null && deferredCount == null) return '未安排工序数待确认，请查看原因';
  const items = [];
  if (unplannedCount > 0)
    items.push(countText(unplannedCount) + ' 道工序' + (deferredCount > 0 ? '因其他原因未安排' : '未安排'));
  if (deferredCount > 0) items.push(countText(deferredCount) + ' 道工序因缺料暂未安排');
  return items.join('；');
}

function completionSummary(scope) {
  if (scope.state === 'not_applicable') return '本次没有需要安排的批次';
  const items = [];
  if (scope.complete_batch_count > 0) items.push(countText(scope.complete_batch_count) + ' 批工序已排齐');
  if (scope.closed_out_batch_count > 0) items.push(countText(scope.closed_out_batch_count) + ' 批已结案退出');
  const missing = missingArrangements(scope.unplanned_operation_count, scope.deferred_operation_count);
  if (missing) items.push(missing);
  if (scope.unknown_batch_count > 0) items.push(countText(scope.unknown_batch_count) + ' 批工序安排待确认，请查看原因');
  return items.join('；');
}

// 比较一侧没有对应安排时的说法：批次影响、工序安排、值班台与候选分析的“无对比方案”同一个词；与后端 DECISION_ARRANGEMENT_STATE_LABELS 同字。
const arrangementStates = Object.freeze({
  deferred: '待料未排',
  closed_out: '已结案退出',
  missing: '未安排',
  unavailable: '无对比方案',
});
// 逐批差值格（超期变化、批次末端变化）：候选分析、值班台与方案对比批次详情同一优先级。没有对比基准写“无对比方案”；
// 两侧完工依据不同（后端批次行 delivery_comparable 为 false）写这一句；有差值按各页格式写数；缺值时交期已清除
// （dueMissing，只用于超期）写“未记录交期”，其余写各页自己的待确认词。未指定交期的写法由各页先判。
function batchDeltaText(value, { baselineAvailable, comparable, dueMissing }, pending, format) {
  if (!baselineAvailable) return arrangementStates.unavailable;
  if (comparable === false) return '两版完工依据不同，暂不对比';
  if (value !== null) return format(value);
  return dueMissing ? '未记录交期' : pending;
}

const materialStrategies = Object.freeze({ strict: '等整批物料齐套', stage: '按工序物料齐套' });
// 排产输入的缺设备人员规则与执行记录规则（PreflightContract 准入的取值）：排产检查、排产任务、排产记录、候选方案、值班台和历史条件共用。
const missingResourcePolicies = Object.freeze({ auto_assign: '自动分配', exclude: '暂不排' });
const completedPolicies = Object.freeze({ preserve_actuals: '保留开工和完工记录' });
// 批次优先级与齐套（Batches 与 BatchMaterials 的取值）：批次资料、排产检查、值班台、试调和历史条件共用。
const batchPriorities = Object.freeze({ normal: '普通', urgent: '急件', critical: '特急' });
const readyStatuses = Object.freeze({ yes: '齐套', partial: '部分齐套', no: '未齐套' });
// 批次状态：后端按报工台账实时归约的执行进度，批次资料与排产检查的选批共用。“待排”专指值班台的待排批次，不作批次状态。
const batchStatuses = Object.freeze({ pending: '未开工', processing: '加工中', completed: '已完成' });
// 工序来源（BatchOperations.source）。
const operationSources = Object.freeze({ internal: '自制', external: '外协' });
// 设备、人员、供应商原资料行的启停状态（历史条件比对保存时的资料行）；资料页按资料类型投影的状态另见 resource-contract。
const resourceStatuses = Object.freeze({ active: '启用', inactive: '停用', maintain: '停机' });
const mergeModes = Object.freeze({ separate: '分别设置', merged: '合并设置' });
const primaryMachine = Object.freeze({ no: '否', yes: '是' });
// 报工执行状态：现场记录、实际甘特、报表、校准、排产候选、试调和值班台共用；与后端导出的“排产时报工状态”一致。
const executionStates = Object.freeze({
  unreported: '待报工',
  started: '已开工',
  partial: '部分完成',
  complete: '已完工',
});
const effortQuantityBases = Object.freeze({ piece: '分件工序数量', batch: '批次目标数量', unknown: '数量待确认' });
// 一条安排的保留原因（候选任务与正式计划行的 retention_reason，取值由表结构 CHECK 约束）：候选甘特、工序详情与方案对比共用；
// 与后端 workbench_terms.RETENTION_REASON_LABELS 同字。none 是按本次排产重新安排，不画保留标记。
const retentionReasons = Object.freeze({
  none: '无',
  report_protected: '已有报工，保留原安排',
  group_derived: '随合并外协组保留',
  wip_continuation: '在加工继续占机',
  hold_window: '不重排时段保留',
  batch_pinned: '批次已锁定',
  baseline_fill: '沿用原计划',
});
// 变更影响颜色档、差值归因、影响原因与策略卡角色：方案决策、值班台与试调共用；与后端 workbench_terms 同字。
const planImpactColorTiers = Object.freeze({
  red: '新增超期',
  orange: '超期加剧',
  yellow: '顺延或换设备',
  green: '无变化或提前',
  neutral: '不可比或待排齐',
});
const planImpactAttributions = Object.freeze({ site_deviation: '现场偏差', plan_difference: '方案差' });
const planImpactReasons = Object.freeze({ original_infeasible: '原安排已不成立' });
const strategyRoles = Object.freeze({
  insert_only: 'A 原计划不动·见缝插针',
  rush_minimal_shift: 'B 急单按期·最小顺延（推荐）',
  global_reoptimize: 'C 全厂重新统筹',
});

const deliveryIssues = Object.freeze({
  no_admission_baseline: '排产时没有正式计划可供对比',
  saved_plan_incomplete: '保存的工序安排记录不完整',
  operations_unscheduled: '尚有工序未安排',
  material_deferred: '工序因缺料暂未安排',
  due_date_missing: '交期未记录',
  due_date_invalid: '交期无效',
  part_label_missing: '图号或零件名称未填写',
  trial_constraints_blocked: '试调安排有约束冲突',
});

const yesNo = Object.freeze({ yes: '是', no: '否' });
// 保存条件的受控取值按字段登记业务词表：排产配置（生成策略、派工方式、派工规则与计算模式的取值域同后端 core/models/workbench_terms.py 的
// SORT_STRATEGY_LABELS、DISPATCH_MODE_LABELS、DISPATCH_RULE_LABELS 与 ALGO_MODE_LABELS）、排产输入、批次、工序、物料外协、资源与报工。
// status 只保存在供应商、设备、人员资料行上，共用启停状态词表。
// 没登记的字段是数字、日期、编号或自由文本（图号、分件编号等），照原值显示；历史条件详情、候选来源记录、计算过程共用。
const conditionValues = Object.freeze({
  sort_strategy: Object.freeze({
    priority_first: '优先级优先',
    due_date_first: '交期优先',
    weighted: '综合优先级和交期',
    fifo: '先进先出',
  }),
  dispatch_mode: Object.freeze({ batch_order: '按批次顺序排', sgs: '智能派工' }),
  dispatch_rule: Object.freeze({
    slack: '时间余量少的先做',
    cr: '交期更紧、剩余时间更吃紧的先做',
    atc: '综合判断更紧急的先做',
  }),
  algo_mode: Object.freeze({ greedy: '快速计算', improve: '精细计算' }),
  graph_analysis_mode: Object.freeze({ off: '关闭', report: '不参与排产', on: '参与排产' }),
  search_depth_tier: depthTiers,
  auto_assign_enabled: yesNo,
  freeze_window_enabled: yesNo,
  material_strategy: materialStrategies,
  missing_resource_policy: missingResourcePolicies,
  completed_policy: completedPolicies,
  priority: batchPriorities,
  ready_status: readyStatuses,
  source: operationSources,
  merge_mode: mergeModes,
  is_primary: primaryMachine,
  execution_state: executionStates,
  target_basis: effortQuantityBases,
  status: resourceStatuses,
});
// 优化目标名（配置的 objective、所选方案的 objective_name、保存的主目标与同时探索方向）沿用排产生成契约的目标词表。
const objectiveFields = Object.freeze(['objective', 'objective_name', 'primary_objective', 'target_objectives']);
// 派工规则令牌：atc 可带交期视野参数（atc:k=<值>），其余规则不带参数。
function dispatchRule(token) {
  const match = /^atc:k=([0-9.]+)$/.exec(token);
  if (match) return conditionValues.dispatch_rule.atc + '（交期视野 ' + match[1] + '）';
  return conditionValues.dispatch_rule[token] || '未识别';
}
// 保存的条件值：登记过的字段显示中文，词表外的码显示“未识别”，不显示原文。
function conditionValue(field, value) {
  if (value === null || value === undefined || value === '') return '未记录';
  if (field === 'due_date') return value === '9999-12-31' ? '未指定交期' : String(value);
  if (field === 'dispatch_rule') return dispatchRule(value);
  if (objectiveFields.includes(field)) return objectiveLabel(value);
  if (!Object.prototype.hasOwnProperty.call(conditionValues, field)) return String(value);
  return conditionValues[field][value] || '未识别';
}
// 求解阶段：求解内核的 9 个阶段码（后端 core/infrastructure/solve_host.py 的 SOLVE_STAGE_CODES），运行进度、候选来源与计算过程共用。
const searchStages = Object.freeze({
  construct: '生成初始方案',
  insert_only: '只插入新批次',
  cutpoints: '按急单交期分批试排',
  relax: '放宽资源限制重排',
  profiles: '按规则生成方案',
  graph_ready: '按工序关联顺序排入',
  repair: '局部微调方案',
  vns: '多方式交叉调整',
  iterated_greedy: '继续优化工序顺序',
});
// 排产记录状态（后端 RunState）：值班台、执行排产、排产记录、方案对比、历史与试调来源列表共用。
// 键序就是排产记录状态筛选的选项顺序；WorkbenchHistoryEntries.state 与 WorkbenchRuns.state 均已由表结构 CHECK 约束。
const runStatuses = Object.freeze({
  queued: '等待计算',
  running: '正在计算',
  complete: '计算完成',
  partial: '已产出部分结果',
  failed: '计算失败',
  interrupted: '已中断',
});
// 候选方案状态（后端 facts/candidate_projection.py 按排齐程度派生 completed/partial）：候选目录、值班台、执行排产页头与
// 试调来源列表共用；词表外的码显示“其他状态”，不显示原文：候选目录读的是保存的 summary.catalog.status，
// 读取只核身份和安排数、不准入状态取值（run/decision_source.py 的 _load_candidate_models、saved_candidate_catalog）。
const candidateStatuses = Object.freeze({ completed: '计算完成', partial: '工序未排齐' });
// 试调草稿状态：草稿表的 status 有枚举 CHECK（仅 editing / discarded）；已保存方案的状态走 trial_scenario_status。
const trialDraftStatuses = Object.freeze({ editing: '可继续试调', discarded: '已放弃' });
const trialScenarioStatus = '已保存';
// 试调约束检查结果（validation.constraints_status）：唯一写者是 core/models/workbench_trial.py 的 validation()；
// 草稿头、调整记录（WorkbenchTrialChanges.validation_json）与试调方案快照存的都是它的结果。
const trialConstraintStatuses = Object.freeze({ valid: '通过', warning: '有提示', blocked: '有冲突，不能采用' });
// 试调工序安排的变更类型（tasks[].change_kind）：唯一写者是后端 trial/arrangements.py 的 TrialOperationChange.change_kind。
const trialChangeKinds = Object.freeze({ trial_edit: '试调改动', execution_change: '实绩变化', unchanged: '未变' });
// 过程点标记：求解内核的 4 个标志位（后端 core/services/workbench/run/solve_outcome.py 的 _POINT_FLAGS），计算过程与导出共用。
const processFlags = Object.freeze({
  first_valid: '首次有效结果',
  first_complete: '本次计算范围首次排齐',
  strict_improvement: '评分改善',
  final: '最终记录',
});

const deltaStates = Object.freeze({
  comparable: '可比较',
  different_coverage: '比较范围不同',
  unavailable: '资料待确认',
  not_applicable: '本范围不适用',
});
// 非工时 different_coverage 差值文案：固定保留状态主词“比较范围不同”，有具体原因时拼接原因原文；方案对比与候选分析共用。
function differentCoverageText(reason) {
  return deltaStates.different_coverage + (reason && reason.message ? ' · ' + reason.message : '');
}
// 共同排齐子集差值未覆盖全部批次时的括号说明：推荐摘要/取舍卡与值班台候选收益/代价共用。
function partialCommonBatchNote(item, totalBatchCount) {
  if (item.scope === 'common_completed_batches' && item.compared_batch_count < totalBatchCount) {
    return '（双方共同排齐 ' + countText(item.compared_batch_count) + ' 批内）';
  }
  return '';
}

const deliveryRisks = Object.freeze({
  overdue: '预计超期',
  on_time: '预计按期',
  unknown: '交付待确认',
  not_applicable: '未指定交期',
});
const actualDeliveryRisks = Object.freeze({ overdue: '实际超期', on_time: '实际按期' });
const deliveryCompletionStates = Object.freeze({
  complete: '工序已排齐',
  deferred: '因缺料暂未安排',
  incomplete: '工序未排齐',
  unknown: '工序安排待确认',
});
const isActualDeliverySource = (source) => source === 'closed_out_actual' || source === 'completed_actual';
const isActualDelivery = (row) => isActualDeliverySource(row.delivery_source);
const hasActualDelivery = (summary) =>
  Boolean(summary && (summary.closed_out_batch_count > 0 || summary.completed_actual_batch_count > 0));
const deliveryCompletionLabel = (row) =>
  row.delivery_source === 'closed_out_actual'
    ? '已结案退出'
    : row.delivery_source === 'completed_actual'
      ? '已完工固定'
      : deliveryCompletionStates[row.completion_state];
const deliveryRiskLabel = (risk, source) =>
  isActualDeliverySource(source) && Object.prototype.hasOwnProperty.call(actualDeliveryRisks, risk)
    ? actualDeliveryRisks[risk]
    : Object.prototype.hasOwnProperty.call(deliveryRisks, risk)
      ? deliveryRisks[risk]
      : undefined;

const WorkbenchTerms = Object.freeze({
  overdue_count: '预计超期批次',
  delay_hours: '超期时长',
  total_tardiness_hours: '总拖期',
  overdue_label: (hasActual) => (hasActual ? '超期批次（含实绩）' : '预计超期批次'),
  finish_label: (hasActual) => (hasActual ? '完工时间' : '预计完工'),
  utilization: '利用率',
  candidate: '候选方案',
  official_plan: '正式计划',
  trial: '试调',
  resource_kinds: Object.freeze({ machine: '设备', operator: '人员' }),
  // 指标覆盖与缺项计数的对象单位（member_unit）：方案比较与历史走势共用。
  member_units: Object.freeze({ batch: '批', operation: '道工序', machine: '台设备', operator: '人', record: '项' }),
  // 人员技能等级与主操设备：可操作设备、人员资料文件与关联资料文件共用。
  skill_levels: Object.freeze({ beginner: '初级', normal: '普通', expert: '熟练' }),
  primary_machine: primaryMachine,
  resource_views: Object.freeze({ selected_batches: '本次选中批次', full_candidate: '整份候选方案' }),
  resource_metric_labels: Object.freeze({
    available_hours: '可排总时长',
    occupied_hours: '班表内已占时间',
    summed_load_hours: '班内工序总工时',
    overlap_hours: '班内冲突时长',
    outside_calendar_hours: '非工作时段时长',
    utilization_ratio: '班表内占用比例',
    demand_ratio: '工序合计占用比例',
    span_occupied_hours: '全部已占时间',
    span_summed_hours: '工序总工时',
    span_overlap_hours: '总冲突时长',
    peak_utilization: '单日最高占用率',
    balance_cv: '负荷不均度',
    unknown_days: '班表待确认天数',
  }),
  resource_states: Object.freeze({
    complete: '资料齐全',
    partial: '部分资料缺失',
    unavailable: '资料待确认',
    not_applicable: '不适用',
  }),
  // 工时资料状态（准备需求的完整性、工时与归档标准状态）：外协写“外协按周期”，在加工延续写“在加工按预计完工延续（本次不另计标准工时）”；与后端 workbench_terms.EFFORT_STATE_LABELS 同字。
  effort_states: Object.freeze({
    complete: '完整',
    partial: '部分',
    unavailable: '缺少资料',
    not_applicable: '外协按周期',
    retained_continuation: '在加工按预计完工延续（本次不另计标准工时）',
  }),
  // 指标统计范围（指标定义与差值的 scope）：方案对比、值班台候选取舍、推荐说明与历史走势共用；与后端 workbench_terms.METRIC_SCOPE_LABELS 同字。
  metric_scopes: Object.freeze({
    full_admission: '本次选中的全部批次和工序',
    selected_batch: '当前查看批次的工序',
    full_candidate: '本次排产涉及的全部已排工序（自最早开工至最晚完工）',
    completed_batches_only: '工序已排齐的批次',
    saved_algorithm_batches: '计算时比较的批次',
    candidate_search: '本次候选搜索',
    saved_schedule_resources: '计算时保存的时间范围和资源',
    fixed_resource_window: '当前时间范围和设备、人员',
    fixed_changeover_window: '后一段实占开始时间在当前范围内的设备工种切换',
    common_completed_batches: '两份安排都已排齐工序的批次',
  }),
  // 差值状态与变化方向（指标差值的 state、direction）：推荐说明、方案对比与准备需求的差值依据共用；与后端 RECOMMENDATION_STATE_LABELS、
  // DECISION_DIRECTION_LABELS 同字。
  delta_states: deltaStates,
  different_coverage_text: differentCoverageText,
  partial_common_batch_note: partialCommonBatchNote,
  delta_directions: Object.freeze({ better: '改善', worse: '增加代价', equal: '持平', neutral: '变化' }),
  arrangement_states: arrangementStates,
  batch_delta_text: batchDeltaText,
  // 试调原来源的名称：正式计划带版本（正式采用方案 · v3），排产候选写候选名称；身份由后端 plan/projection.py 与 trial/base.py 交付。
  trial_source_label: (identity) =>
    identity.kind === 'official' ? identity.display_name + ' · v' + identity.version : identity.display_name,
  changeover_count: '工种切换次数',
  algorithm_changeover_count: '算法工种切换',
  // 试调换型事件、试调与候选准备页设备重叠的设备、工种名称由后端按该侧来源或保存时资源给出；没有名称时界面写这两句，导出对应格留空。
  changeover_name_missing: Object.freeze({ machine: '设备名称未保存', type: '工种名称未保存' }),
  operation_effort_labels: Object.freeze({
    setup_standard_hours: '准备标准工时',
    processing_standard_hours: '加工标准工时',
    required_standard_hours: '所需标准工时',
    unit_standard_hours: '保存的单件加工定额',
    standard_total_hours: '保存的总标准工时',
    target_quantity: '排产目标量',
    execution_target_quantity: '报工目标量',
    remaining_quantity: '报工剩余量',
    quantity_basis: '排产数量依据',
    execution_quantity_basis: '报工数量依据',
    setup_state: '准备状态',
    requirement_role: '本次安排方式',
    external_cycle_days: '外协周期（天）',
  }),
  effort_basis_labels: Object.freeze({
    runtime_requirement_v1: '排产时保存的工时需求',
    archived_operation_standard: '保存的工序标准',
  }),
  setup_states: Object.freeze({
    pending: '尚需准备',
    retained_in_execution: '沿用开工时的准备',
    already_completed: '准备已完成',
    external: '外协按周期',
    unknown: '准备记录缺失',
  }),
  effort_roles: Object.freeze({
    new_schedule: '本次需安排',
    retained: '保留原安排',
    execution: '已开工工序',
    completed: '已报完工工序',
    not_scheduled: '本次未安排',
    unknown: '安排方式待确认',
  }),
  preparation_allocations: Object.freeze({
    new_schedule: '本次新排',
    unplanned: '其他未安排',
    deferred: '缺料未安排',
    retained: '保留原安排',
    execution: '已开工工序',
    completed: '已报完工工序',
    external: '外协按周期',
    unknown: '安排方式待确认',
  }),
  effort_quantity_bases: effortQuantityBases,
  comparison_baseline: '对比基准',
  changeover_sides: Object.freeze({ selected: '所选方案', reference: '对比基准' }),
  trial_draft: '试调草稿',
  trial_scenario: '试调方案',
  hours_unit: '小时',
  handler: '经办人',
  recorder: '记录人',
  owner: '责任人',
  // 2026-09-21 全站收口：同一概念只留一个叫法，各工作区从这里取，不再各写一份。
  refresh_latest: '刷新最新资料',
  accept_latest: '已核对，继续编辑',
  personal_calendar: '个人日历',
  name_missing: '名称未填写',
  shared_operation: '共同工序',
  overdue: '超期',
  current_official: '当前正式',
  historical_official: '历史正式',
  baseline_plan: '排产时的正式计划',
  initial_plan: '初始计划',
  batch_priorities: batchPriorities,
  batch_statuses: batchStatuses,
  ready_statuses: readyStatuses,
  // 批次在当前正式计划里的状态（详情的 plan_membership.state，后端 PlanMemberships）与拆批层级（split_lineage.tier）。
  plan_memberships: Object.freeze({
    in_plan: '在当前正式计划里',
    withdrawn: '已从当前正式计划撤出',
    not_in_plan: '不在当前正式计划里',
  }),
  split_tiers: Object.freeze({ main: '主批', sub: '分卡', child: '子卡' }),
  // 按工艺更新工序：逐道判定类别（changes[].outcome，只用于分组）、确认后的处置（changes[].disposition 与 disposition_counts，
  // pending 是由你选择而还没选的工序）与由你选择的工序的两种选择（后端 template_sync.SyncStep、CHOICES）。
  sync_outcomes: Object.freeze({
    keep: '不变',
    keep_batch: '保留批次修改',
    replace: '按新工艺替换',
    choose: '由你选择',
    remove: '删除',
    add: '新增',
  }),
  sync_dispositions: Object.freeze({
    kept: '保留',
    replaced: '按新工艺替换',
    added: '新增',
    removed: '删除',
    pending: '待选择',
  }),
  sync_choices: Object.freeze({ use_template: '用新工艺', keep_batch: '保留批次现状' }),
  // 批量生成工序的三组（后端 bulk._GENERATION_GROUPS）。
  generation_groups: Object.freeze({
    generate: '将生成工序',
    has_operations: '已有工序，跳过',
    template_incomplete: '工艺未齐，跳过',
  }),
  operation_sources: operationSources,
  resource_statuses: resourceStatuses,
  // 一道安排的执行主体（ArrangementExecutor 唯一消费）：外协工序由外协供应商承接，没记供应商写 unassigned_supplier；
  // 外协工序不占本厂设备与人员，设备、人员位置写 not_applicable；自制工序没有外协供应商，供应商位置同样写 not_applicable。
  // 与后端 core/services/report/plan_labels.py 的 NOT_APPLICABLE_LABEL、UNSPECIFIED_SUPPLIER_LABEL 同字（实际甘特导出的执行主体三格同用这两个常量）。
  arrangement_executors: Object.freeze({
    supplier: '外协供应商',
    unassigned_supplier: '未指定外协供应商',
    not_applicable: '不适用',
  }),
  missing_resource_policies: missingResourcePolicies,
  completed_policies: completedPolicies,
  // 排产记录状态与候选方案状态：值班台、执行排产、排产记录、试调列表共用同一套叫法。
  run_statuses: runStatuses,
  run_status: (code) => runStatuses[code],
  candidate_statuses: candidateStatuses,
  candidate_status: (code) => candidateStatuses[code] || '未识别',
  // 试调草稿状态、方案状态与约束检查结果：试调列表、试调页、试调结果与试调导出共用同一套叫法。
  trial_draft_statuses: trialDraftStatuses,
  trial_draft_status: (code) => trialDraftStatuses[code],
  trial_scenario_status: trialScenarioStatus,
  trial_constraint_status: (code) => trialConstraintStatuses[code],
  // 试调结果「变更」一格：变更类型与报工未记设备时的换设备待核标记（tasks[].machine_change_pending）。
  trial_change_kinds: trialChangeKinds,
  trial_machine_change_pending: '换设备待核',
  material_strategies: materialStrategies,
  yes_no: yesNo,
  condition_value: conditionValue,
  search_stage: (value) => searchStages[value],
  process_flag: (flag) => processFlags[flag],
  // 工种归属与外协周期规则：资料、工艺、候选工时依据共用。
  op_type_categories: Object.freeze({ internal: '自制', external: '外协', both: '自制和外协都可' }),
  merge_modes: mergeModes,
  material_descriptions: Object.freeze({
    strict: '这批全部用料到齐后，再安排工序开工。',
    stage: '每道工序只等本序和前序用料，不等后续用料。',
  }),
  // 值来自排产检查规范后的输入或排产记录存下的规范输入：规则恒为 strict/stage，齐套检查恒为是或否。
  material_strategy: (value, readyCheck) =>
    readyCheck === false ? '未启用（齐套检查已关闭）' : materialStrategies[value],
  // 不重排时段：排产检查、排产任务、排产记录、候选方案的回显用同一套说法。没带这一项表示按当时的交付设置推算。
  hold_window: (value) =>
    value === undefined
      ? '未记录（按当时的交付设置）'
      : value === null
        ? '不设'
        : value.start.replace('T', ' ') + ' 至 ' + value.end.replace('T', ' '),
  execution_states: executionStates,
  retention_reasons: retentionReasons,
  plan_impact_color_tiers: planImpactColorTiers,
  plan_impact_attributions: planImpactAttributions,
  plan_impact_reasons: planImpactReasons,
  strategy_roles: strategyRoles,
  is_retained: (row) => row.retention_reason !== 'none',
  downtime_reasons: Object.freeze({
    maintenance: '计划维护',
    breakdown: '故障停机',
    power: '停电/能耗',
    tooling: '换刀/工装',
    other: '其他',
  }),
  // 报工记录的数据完整性：与后端报表、实际甘特导出的叫法一致。complete 在这里是“完整”，不是执行状态的“已完工”。
  data_quality: Object.freeze({ complete: '完整', incomplete: '不完整', invalid: '需复核' }),
  // 交付判断：计划详情、执行排产、值班台、试调共用；与正式计划导出一致。
  delivery_risks: deliveryRisks,
  is_actual_delivery: isActualDelivery,
  has_actual_delivery: hasActualDelivery,
  delivery_completion_label: deliveryCompletionLabel,
  delivery_risk_label: deliveryRiskLabel,
  arrangement_labels: Object.freeze({
    status: '工序安排',
    planned_finish: '预计完工',
    partial_finish: '已安排工序预计结束',
    complete: '工序已排齐',
    unplanned: '未安排',
    other_unplanned: '其他未安排',
    deferred: '缺料未安排',
  }),
  // 逐批交付的原因码只有这八个（后端 facts/delivery_projection.py 的批次原因与 trial/delivery.py 的试调约束原因）：
  // 计划详情、候选方案、方案决策共用一张表。
  delivery_issue: (code) => deliveryIssues[code],
  delivery_completion_states: deliveryCompletionStates,
  missing_arrangements: missingArrangements,
  completion_summary: completionSummary,
  due_states: Object.freeze({ specified: '明确交期', unspecified: '未指定交期', invalid: '交期无效' }),
  due_issues: Object.freeze({ due_date_missing: '交期缺失', due_date_invalid: '交期无效' }),
  due_date: (value, state, issue) => {
    if (state === 'unspecified' || value === '9999-12-31') return '未指定交期';
    if (state === 'invalid') return issue === 'due_date_missing' ? '交期缺失' : '交期无效';
    if (value === null || value === undefined || value === '') return '未知';
    return isDate(value) ? value : '交期无效';
  },
  ready_date: (value) =>
    value === null || value === undefined || value === '' ? '未知' : isDate(value) ? value : '齐套日期无效',
  delivery_coverage: (summary) =>
    '明确交期 ' +
    summary.due_eligible_count +
    ' 批 · 已知 ' +
    summary.known_due_count +
    ' 批 · 未知 ' +
    summary.unknown_due_count +
    ' 批 · 未指定交期排除 ' +
    summary.excluded_due_count +
    ' 批 · 交期缺失或无效 ' +
    summary.invalid_due_count +
    ' 批' +
    (summary.closed_out_batch_count > 0 ? ' · 含已结案实绩 ' + countText(summary.closed_out_batch_count) + ' 批' : '') +
    (summary.completed_actual_batch_count > 0
      ? ' · 含已完工实绩 ' + countText(summary.completed_actual_batch_count) + ' 批'
      : ''),
  // 页头身份标签允许 v3；句子里写“第 3 版”。
  plan_version: (version) => '正式 v' + version,
  download_started: (name) => '已交给浏览器下载：' + name,
  data_as_of: (time) => '本次刷新 ' + time,
  // 逐次报工的动作名：现场、报表、校准三个工作区共用，不再各写一份。
  report_actions: Object.freeze({ create: '新增', supplement: '补齐', correct: '更正' }),
  // 报工来源：报工详情、报工记录导出与现场报工文件同一套叫法。
  report_sources: Object.freeze({ manual: '手工填写', excel: 'Excel 导入' }),
  actions: Object.freeze({
    add: '新增',
    save: '保存',
    confirm: '确认',
    cancel: '取消',
    clear: '清除',
    import: '导入',
    export: '导出',
    download: '下载',
    refresh: '刷新',
    adopt: '采用',
  }),
  outcomes: Object.freeze({
    done: (action, next) => action + '已完成。' + (next ? sentence(next) : ''),
    stale: '数据已更新，请刷新后重试。刚才的选择已保留。',
    unavailable: '此功能尚未开通。',
  }),
});

export { WorkbenchTerms };
export default WorkbenchTerms;
