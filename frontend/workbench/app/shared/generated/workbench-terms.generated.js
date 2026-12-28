// 由 python -m tools.generate_workbench_terms_js --write 生成，请勿手改。
export const EFFORT_QUANTITY_BASIS_LABELS = Object.freeze({ batch: '批次目标数量', unknown: '数量待确认' });
export const SETUP_STATE_LABELS = Object.freeze({
  pending: '尚需准备',
  retained_in_execution: '沿用开工时的准备',
  already_completed: '准备已完成',
  external: '外协按周期',
  unknown: '准备记录缺失',
});
export const EFFORT_ROLE_LABELS = Object.freeze({
  new_schedule: '本次需安排',
  retained: '保留原安排',
  execution: '已开工工序',
  completed: '已报完工工序',
  not_scheduled: '本次未安排',
  unknown: '安排方式待确认',
});
export const PREPARATION_ALLOCATION_LABELS = Object.freeze({
  new_schedule: '本次新排',
  unplanned: '其他未安排',
  deferred: '缺料未安排',
  retained: '保留原安排',
  execution: '已开工工序',
  completed: '已报完工工序',
  external: '外协按周期',
  unknown: '安排方式待确认',
});
export const EFFORT_BASIS_LABELS = Object.freeze({
  runtime_requirement_v1: '排产时保存的工时需求',
  archived_operation_standard: '保存的工序标准',
});
export const CHANGEOVER_SIDE_LABELS = Object.freeze({ selected: '所选方案', reference: '对比基准' });
export const RESOURCE_VIEW_LABELS = Object.freeze({ selected_batches: '本次选中批次', full_candidate: '整份候选方案' });
export const DELIVERY_COMPLETION_STATE_LABELS = Object.freeze({
  complete: '工序已排齐',
  deferred: '因缺料暂未安排',
  incomplete: '工序未排齐',
  unknown: '工序安排待确认',
});
export const DUE_STATE_LABELS = Object.freeze({
  specified: '明确交期',
  unspecified: '未指定交期',
  invalid: '交期未知',
});
export const DUE_ISSUE_LABELS = Object.freeze({ due_date_missing: '交期缺失', due_date_invalid: '交期无效' });
export const CANDIDATE_STATUS_LABELS = Object.freeze({ completed: '计算完成', partial: '工序未排齐' });
export const REPORT_ACTION_LABELS = Object.freeze({ create: '新增', supplement: '补齐', correct: '更正' });
export const REPORT_SOURCE_LABELS = Object.freeze({ manual: '手工填写', excel: 'Excel 导入' });
export const RESOURCE_STATE_LABELS = Object.freeze({
  complete: '资料齐全',
  partial: '部分资料缺失',
  unavailable: '资料待确认',
  not_applicable: '不适用',
});
export const DELIVERY_RISK_LABELS = Object.freeze({
  overdue: '预计超期',
  on_time: '预计按期',
  unknown: '交付待确认',
  not_applicable: '未指定交期',
});
export const EFFORT_STATE_LABELS = Object.freeze({
  complete: '完整',
  partial: '部分',
  unavailable: '缺少资料',
  not_applicable: '外协按周期',
  retained_continuation: '在加工按预计完工延续（本次不另计标准工时）',
});
export const METRIC_SCOPE_LABELS = Object.freeze({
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
});
export const DECISION_ARRANGEMENT_STATE_LABELS = Object.freeze({
  deferred: '待料未排',
  closed_out: '已结案退出',
  missing: '未安排',
  unavailable: '无对比方案',
});
export const RECOMMENDATION_STATE_LABELS = Object.freeze({
  comparable: '可比较',
  different_coverage: '比较范围不同',
  unavailable: '资料待确认',
  not_applicable: '本范围不适用',
});
export const DECISION_DIRECTION_LABELS = Object.freeze({
  better: '改善',
  worse: '增加代价',
  equal: '持平',
  neutral: '变化',
});
export const RETENTION_REASON_LABELS = Object.freeze({
  none: '无',
  report_protected: '已有报工，保留原安排',
  group_derived: '随合并外协组保留',
  wip_continuation: '在加工继续占机',
  hold_window: '不重排时段保留',
  batch_pinned: '批次已锁定',
  baseline_fill: '沿用原计划',
});
export const PLAN_IMPACT_COLOR_TIER_LABELS = Object.freeze({
  red: '新增超期',
  orange: '超期加剧',
  yellow: '顺延或换设备',
  green: '无变化或提前',
  neutral: '不可比或待排齐',
});
export const PLAN_IMPACT_ATTRIBUTION_LABELS = Object.freeze({ site_deviation: '现场偏差', plan_difference: '方案差' });
export const PLAN_IMPACT_REASON_LABELS = Object.freeze({ original_infeasible: '原安排已不成立' });
export const STRATEGY_ROLE_LABELS = Object.freeze({
  insert_only: 'A 原计划不动·见缝插针',
  rush_minimal_shift: 'B 急单按期·最小顺延（推荐）',
  global_reoptimize: 'C 全厂重新统筹',
});
export const BASELINE_KIND_LABELS = Object.freeze({ candidate: '候选方案', admission_official: '排产时的正式计划' });
export const DELIVERY_ISSUE_LABELS = Object.freeze({
  no_admission_baseline: '排产时没有正式计划可供对比',
  saved_plan_incomplete: '保存的工序安排记录不完整',
  operations_unscheduled: '尚有工序未安排',
  material_deferred: '工序因缺料暂未安排',
  due_date_missing: '交期未记录',
  due_date_invalid: '交期无效',
  part_label_missing: '图号或零件名称未填写',
  trial_constraints_blocked: '试调安排有约束冲突',
});
export const SEARCH_STAGE_LABELS = Object.freeze({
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
export const SEARCH_DEPTH_TIER_LABELS = Object.freeze({ fast: '快速', standard: '常规', deep: '深入' });
export const PROCESS_FLAG_LABELS = Object.freeze({
  first_valid: '首次有效结果',
  first_complete: '本次计算范围首次排齐',
  strict_improvement: '评分改善',
  final: '最终记录',
});
export const SORT_STRATEGY_LABELS = Object.freeze({
  priority_first: '优先级优先',
  due_date_first: '交期优先',
  weighted: '综合优先级和交期',
  fifo: '先进先出',
});
export const DISPATCH_MODE_LABELS = Object.freeze({ batch_order: '按批次顺序排', sgs: '智能派工' });
export const DISPATCH_RULE_LABELS = Object.freeze({
  slack: '时间余量少的先做',
  cr: '交期更紧、剩余时间更吃紧的先做',
  atc: '综合判断更紧急的先做',
});
export const ACTUAL_DELIVERY_COMPLETION_LABELS = Object.freeze({
  closed_out_actual: '已结案退出',
  completed_actual: '已完工固定',
});
export const ACTUAL_DELIVERY_RISK_LABELS = Object.freeze({ overdue: '实际超期', on_time: '实际按期' });
export const INACTIVE_REASON_LABELS = Object.freeze({ disabled: '停用', leave: '请假', pending_review: '待复核' });
export const ACTUAL_GANTT_LATE_FILTER_LABELS = Object.freeze({
  all: '全部工序',
  finishLate: '已晚完成',
  unclosed: '到期未确认完成',
});
export const ACTUAL_GANTT_FEEDBACK_FILTER_LABELS = Object.freeze({
  all: '全部工序',
  reported: '有报工',
  unreported: '待报工',
});
export const CALIBRATION_SORT_LABELS = Object.freeze({
  part_no: '图号',
  operation_label: '工序名称',
  old_unit_hours: '原单件定额',
  suggested_unit_hours: '建议单件定额',
  sample_count: '可用记录数',
  absolute_deviation_percent: '绝对偏差',
  status: '状态',
});
export const OUTSOURCING_STATE_LABELS = Object.freeze({
  in_transit: '在途',
  partially_returned: '部分回厂',
  returned: '已回厂',
  awaiting_confirmation: '待确认',
});
export const OBJECTIVE_LABELS = Object.freeze({
  min_overdue: '交期优先',
  min_tardiness: '超期更轻',
  min_weighted_tardiness: '加权拖期更轻',
  min_changeover: '切换更少',
});
export const EXECUTION_STATE_TEXT = Object.freeze({
  unreported: '待报工',
  started: '已开工',
  partial: '部分完成',
  complete: '已完工',
});
export const DATA_QUALITY_TEXT = Object.freeze({ complete: '完整', incomplete: '不完整', invalid: '需复核' });
export const BATCH_PRIORITY_LABELS = Object.freeze({ normal: '普通', urgent: '急件', critical: '特急' });
export const READY_STATUS_LABELS = Object.freeze({ yes: '齐套', partial: '部分齐套', no: '未齐套' });
export const BATCH_STATUS_LABELS = Object.freeze({ pending: '未开工', processing: '加工中', completed: '已完成' });
export const SOURCE_TYPE_LABELS = Object.freeze({ internal: '自制', external: '外协' });
export const MERGE_MODE_LABELS = Object.freeze({ separate: '分别设置', merged: '合并设置' });
export const YES_NO_LABELS = Object.freeze({ yes: '是', no: '否' });
export const SKILL_LEVEL_LABELS = Object.freeze({ beginner: '初级', normal: '普通', expert: '熟练' });
export const OP_TYPE_CATEGORY_LABELS = Object.freeze({ internal: '自制', external: '外协', both: '自制和外协都可' });
export const MACHINE_DOWNTIME_REASON_LABELS = Object.freeze({
  maintenance: '计划维护',
  breakdown: '故障停机',
  power: '停电/能耗',
  tooling: '换刀/工装',
  other: '其他',
});
export const HISTORY_PAIR_STATE_LABELS = Object.freeze({ equal: '相同', different: '有变化', unknown: '待确认' });
export const HISTORY_TIME_BASIS_LABELS = Object.freeze({
  accepted_at_factory_local: '排产提交时间',
  adopted_at_factory_local: '方案采用时间',
  committed_at_utc_to_factory_local: '保存提交时间',
});
export const HISTORY_FIELD_LABELS = Object.freeze({
  availability: '资料是否齐全',
  start_date: '排产起日',
  end_date: '排产止日',
  ready_check: '齐套检查',
  material_strategy: '物料齐套规则',
  hold_window: '不重排时段',
  missing_resource_policy: '缺设备人员规则',
  completed_policy: '执行记录规则',
  quantity: '数量',
  due_date: '交期',
  priority: '优先级',
  ready_status: '齐套状态',
  ready_date: '齐套日期',
  status: '状态',
  seq: '工序顺序',
  source: '安排类型',
  op_type_id: '工种',
  setup_hours: '准备定额',
  unit_hours: '单件加工定额',
  machine_id: '指定设备',
  operator_id: '指定人员',
  supplier_id: '外协供应商',
  ext_days: '外协周期',
  target_quantity: '目标数量',
  remaining_quantity: '剩余数量',
  objective: '优化目标',
  search_depth_tier: '搜索深度',
  batch_member: '参排批次',
  operation_member: '应排工序',
  frozen_member: '冻结不重排工序',
  part_no: '所属零件',
  sort_strategy: '排产规则',
  priority_weight: '优先级权重',
  due_weight: '交期权重',
  ready_weight: '齐套权重',
  dispatch_mode: '工序派工方式',
  dispatch_rule: '工序派工规则',
  auto_assign_enabled: '未指定设备或人员时，系统自动分配',
  algo_mode: '算法模式',
  graph_analysis_mode: '工序关联优化',
  objective_name: '目标名称',
  primary_objective: '主目标',
  target_objectives: '同时探索方向',
  material_ref: '物料',
  available_qty: '可用量',
  required_qty: '需求量',
  use_operation_ref: '用料工序',
  reviewed_quantity: '已核对批次数量',
  quantity_review_required: '待重新核对用料',
  end_sequence: '外协段末序',
  group_ref: '外协组',
  merge_mode: '外协周期计算方式',
  sequence: '外协工序序号',
  start_sequence: '外协段首序',
  total_days: '整段周期（天）',
  supplier_facts: '供应商资料',
  default_days: '默认外协周期（天）',
  internal_work_type_eligible: '工种可用于自制',
  resource_ref: '设备或人员',
  work_type_ref: '设备支持工种',
  work_type_eligible: '人员具备该工种资格',
  max_concurrent_machines: '同时看机上限',
  authorization: '人员设备授权',
  is_primary: '主操设备',
  skill_rank: '技能等级',
  effective_hours: '当日有效工时',
  allow_normal: '允许普通件',
  allow_urgent: '允许急件',
  efficiency: '时段效率',
  end: '时段结束',
  start: '时段开始',
  pinned: '批次钉死',
  execution_state: '执行状态',
  first_actual_start: '首次实际开工时间',
  confirmed_finish: '已确认完工时间',
  known_completed_quantity: '已知累计完工数量',
  quantity_complete: '报工数量已达目标',
  records_complete: '报工必填项已齐全',
  target_basis: '目标数量依据',
  finish_estimate: '预计完工时间',
  open_pause_ref: '未恢复的暂停编号',
  open_pause_at: '暂停时间',
  actual_start: '实际开始时间',
  actual_end: '实际结束时间',
  actual_machine_ref: '实际设备',
  actual_operator_ref: '实际人员',
  completed_quantity: '本次报工完工数量',
  effective_processing_hours: '本次有效加工工时',
  reserved_wall_hours: '原正式计划占用时长（小时）',
  end_time: '正式安排结束',
  start_time: '正式安排开始',
});
export const HISTORY_SCORE_FIELD_LABELS = Object.freeze({
  failed_ops: '未安排工序',
  overdue_count: '超期批次',
  total_tardiness_hours: '总拖期',
  weighted_tardiness_hours: '加权拖期',
  makespan_hours: '排产总时长',
  changeover_count: '工种切换',
});
export const OUTSOURCING_RECORDABLE_STATES = Object.freeze(['in_transit', 'awaiting_confirmation']);
export const COMPARISON_BASELINE_LABEL = '对比基准';
export const EMPTY_RELATION_LABEL = '未选';
export const DEFAULT_SHIFT_PROFILE_LABEL = '跟随全局工作日历';
export const EMPTY_FIELD_LABEL = '未填写';
export const NOT_APPLICABLE_LABEL = '不适用';
export const UNSPECIFIED_SUPPLIER_LABEL = '未指定外协供应商';
export const DEFAULT_REPORT_TOPIC = 'delivery';
export const REPORT_TOPIC_DEFS = Object.freeze([
  Object.freeze({ key: 'delivery', label: '工序完成情况' }),
  Object.freeze({ key: 'records', label: '报工记录' }),
  Object.freeze({ key: 'machines', label: '设备工时' }),
  Object.freeze({ key: 'people', label: '人员工时' }),
  Object.freeze({ key: 'quality', label: '数据完整性' }),
]);
export const REPORT_TOPIC_SORTS = Object.freeze({
  delivery: Object.freeze(['batch_label', 'planned_end', 'finish_deviation_minutes', 'effective_processing_hours']),
  records: Object.freeze(['event_time', 'batch_label', 'completed_quantity', 'effective_processing_hours']),
  machines: Object.freeze(['resource_label', 'production_reports', 'effective_processing_hours']),
  people: Object.freeze(['resource_label', 'production_reports', 'effective_processing_hours']),
  quality: Object.freeze(['batch_label', 'production_report_count', 'data_quality']),
});
