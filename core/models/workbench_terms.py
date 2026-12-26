"""工作台页面与导出共用的中文词表：代号 → 页面与导出同一格的词。

词表决策：.codestable/compound/2026-09-13-decision-ui-copy-glossary.md。本模块（以及 workbench_outsourcing.py、
objective.py、execution_projection.py、plan_labels.py、enums.py、report/columns.py）是前后端共享词表的唯一事实源；
前端共享模块 frontend/workbench/app/shared/generated/workbench-terms.generated.js 由
``python -m tools.generate_workbench_terms_js --write`` 单向生成，并由 ``--check`` 门禁锁死漂移（存在有意场景差异的文案如
``algo_mode.improve`` 除外）。后端已有的枚举与执行状态词表仍保留在各自源模块：批次优先级、工序来源、技能级别、是否等见
core/models/enums.py，报工状态与资料完整性见 core/services/workbench/facts/execution_projection.py。
页面词表带兜底文案（词表外的码显示“其他状态”之类）的，这里只立表；某一列要不要兜底，由写这一列的导出按取值是否受控决定，
兜底文案写在各表注释里。
"""

# ============================================================
# 工时需求：准备需求、工序变化两侧所需工时、推荐剩余需求共用的 EFFORT_FIELDS 各格
# ============================================================

#: 需求数量依据、执行数量依据。WorkbenchTerms.effort_quantity_bases（契约钉住）。
EFFORT_QUANTITY_BASIS_LABELS = {"piece": "分件工序数量", "batch": "批次目标数量", "unknown": "数量待确认"}
#: 准备状态。WorkbenchTerms.setup_states（契约钉住）。
SETUP_STATE_LABELS = {
    "pending": "尚需准备",
    "retained_in_execution": "沿用开工时的准备",
    "already_completed": "准备已完成",
    "external": "外协按周期",
    "unknown": "准备记录缺失",
}
#: 安排类型（需求角色）。WorkbenchTerms.effort_roles（契约钉住）。
EFFORT_ROLE_LABELS = {
    "new_schedule": "本次需安排",
    "retained": "保留原安排",
    "execution": "已开工工序",
    "completed": "已报完工工序",
    "not_scheduled": "本次未安排",
    "unknown": "安排方式待确认",
}
#: 工序安排状态（准备分配）。WorkbenchTerms.preparation_allocations（契约钉住）。
PREPARATION_ALLOCATION_LABELS = {
    "new_schedule": "本次新排",
    "unplanned": "其他未安排",
    "deferred": "缺料未安排",
    "retained": "保留原安排",
    "execution": "已开工工序",
    "completed": "已报完工工序",
    "external": "外协按周期",
    "unknown": "安排方式待确认",
}
#: 工时计算方式。WorkbenchTerms.effort_basis_labels（契约钉住）。
EFFORT_BASIS_LABELS = {
    "runtime_requirement_v1": "排产时保存的工时需求",
    "archived_operation_standard": "保存的工序标准",
}
#: 工时资料状态（工序变化“工时状态”、两侧所需工时与准备需求的“工时资料状态”“归档标准状态”）。页面同一格：外协工序写
#: “外协按周期”，在加工延续工序写“在加工按预计完工延续（本次不另计标准工时）”。WorkbenchTerms.effort_states（契约钉住）。
EFFORT_STATE_LABELS = {
    "complete": "完整",
    "partial": "部分",
    "unavailable": "缺少资料",
    "not_applicable": "外协按周期",
    "retained_continuation": "在加工按预计完工延续（本次不另计标准工时）",
}
#: 需求来源类型（evidence_source.kind）。RunOperationEffort.jsx 的 Source 组件内的 labels，页面写在函数里，契约用例读不到。
EFFORT_EVIDENCE_SOURCE_LABELS = {
    "run": "排产记录",
    "candidate": "候选记录",
    "trial": "试调记录",
    "scenario": "试调记录",
    "official": "正式计划记录",
    "admission_official": "正式计划记录",
    "missing": "工时需求未保存",
}

# ============================================================
# 方案对比各表的公共列与工种切换
# ============================================================

#: 对比基准统一叫法。WorkbenchTerms.comparison_baseline。
COMPARISON_BASELINE_LABEL = "对比基准"
#: 工种切换的事件侧。WorkbenchTerms.changeover_sides（契约钉住）。
CHANGEOVER_SIDE_LABELS = {"selected": "所选方案", "reference": "对比基准"}
#: 资源视角。WorkbenchTerms.resource_views（契约钉住）。
RESOURCE_VIEW_LABELS = {"selected_batches": "本次选中批次", "full_candidate": "整份候选方案"}
#: 比较模式。RunDecisionComparison.jsx「对比基准」下拉的行内选项文字，与后端「比较范围」附页现有写法相同。
COMPARISON_MODE_LABELS = {"candidates": "同次候选", "admission_official": "排产时的正式计划"}
#: 对比基准类型。WorkbenchTerms.candidate 与 WorkbenchTerms.baseline_plan（契约钉住）。
BASELINE_KIND_LABELS = {"candidate": "候选方案", "admission_official": "排产时的正式计划"}
#: 一条安排的保留原因（候选任务与正式计划行的 retention_reason，取值即 core/models/enums.py 的 RETENTION_REASON_VALUES，
#: 两张表都由 CHECK 约束）：候选导出与方案对比导出的保留原因各格。WorkbenchTerms.retention_reasons（契约钉住）。
RETENTION_REASON_LABELS = {
    "none": "无",
    "report_protected": "已有报工，保留原安排",
    "group_derived": "随合并外协组保留",
    "wip_continuation": "在加工继续占机",
    "hold_window": "不重排时段保留",
    "batch_pinned": "批次已锁定",
    "baseline_fill": "沿用原计划",
}

# ============================================================
# 交付：批次影响、推荐工序安排
# ============================================================

#: 逐批交付的原因码（批次影响的基准缺项、所选缺项，推荐工序安排的安排缺少资料）：后端只给这八个码。WorkbenchTerms.js 的
#: deliveryIssues，经 WorkbenchTerms.delivery_issue 读出（契约钉住）。
DELIVERY_ISSUE_LABELS = {
    "no_admission_baseline": "排产时没有正式计划可供对比",
    "saved_plan_incomplete": "保存的工序安排记录不完整",
    "operations_unscheduled": "尚有工序未安排",
    "material_deferred": "工序因缺料暂未安排",
    "due_date_missing": "交期未记录",
    "due_date_invalid": "交期无效",
    "part_label_missing": "图号或零件名称未填写",
    "trial_constraints_blocked": "试调安排有约束冲突",
}
#: 批次工序安排状态（completion_state）。WorkbenchTerms.delivery_completion_states（契约钉住）。
DELIVERY_COMPLETION_STATE_LABELS = {
    "complete": "工序已排齐",
    "deferred": "因缺料暂未安排",
    "incomplete": "工序未排齐",
    "unknown": "工序安排待确认",
}
#: 按实绩定交付的批次（delivery_source）的安排状态，优先于 completion_state。WorkbenchTerms.delivery_completion_label（契约钉住）。
ACTUAL_DELIVERY_COMPLETION_LABELS = {"closed_out_actual": "已结案退出", "completed_actual": "已完工固定"}
#: 交期状态。WorkbenchTerms.due_states（契约钉住）。
DUE_STATE_LABELS = {"specified": "明确交期", "unspecified": "未指定交期", "invalid": "交期未知"}
#: 交期缺项（due_issue）。WorkbenchTerms.due_issues（契约钉住）。
DUE_ISSUE_LABELS = {"due_date_missing": "交期缺失", "due_date_invalid": "交期无效"}

# ============================================================
# 推荐说明
# ============================================================

#: 指标范围。WorkbenchTerms.js 的 metric_scopes（契约钉住，十键全比）。selected_batch 是值班台单批查询的换设备工序范围。
METRIC_SCOPE_LABELS = {
    "full_admission": "本次选中的全部批次和工序",
    "selected_batch": "当前查看批次的工序",
    "full_candidate": "本次排产涉及的全部已排工序（自最早开工至最晚完工）",
    "completed_batches_only": "工序已排齐的批次",
    "saved_algorithm_batches": "计算时比较的批次",
    "candidate_search": "本次候选搜索",
    "saved_schedule_resources": "计算时保存的时间范围和资源",
    "fixed_resource_window": "当前时间范围和设备、人员",
    "fixed_changeover_window": "后一段实占开始时间在当前范围内的设备工种切换",
    "common_completed_batches": "两份安排都已排齐工序的批次",
}
#: 指标来源。RunDecisionComparison.jsx 的 metricSources（契约钉住）。
METRIC_SOURCE_LABELS = {
    "archived_delivery": "保存的交付计算",
    "saved_algorithm": "计算时保存的统计",
    "candidate_comparison": "保存的安排对照",
    "archived_resource_calendar": "排产时的班表",
    "runtime_operation_effort": "排产时保存的工时需求",
    "archived_changeover_events": "设备工种切换记录",
    "admission": "本次选中的工序",
    "candidate_tasks": "保存的候选安排",
}
#: 差值状态。WorkbenchTerms.js 的 delta_states（契约钉住）。
RECOMMENDATION_STATE_LABELS = {
    "comparable": "可比较",
    "different_coverage": "比较范围不同",
    "unavailable": "资料待确认",
    "not_applicable": "本范围不适用",
}
#: 变化方向。WorkbenchTerms.js 的 delta_directions（契约钉住；方案对比差值摘要与准备需求差值依据共用）。
DECISION_DIRECTION_LABELS = {"better": "改善", "worse": "增加代价", "equal": "持平", "neutral": "变化"}
#: 主项类别。RunDecisionRecommendation.jsx 的 Panel 内行内写法。
TRADEOFF_KIND_LABELS = {"benefits": "主要收益", "costs": "主要代价"}

# ============================================================
# 推荐剩余需求
# ============================================================

#: 排产时安排状态（排产受理分类 disposition_status）。PreflightWorkspace.jsx 的 labels（契约钉住）。
ADMISSION_STATUS_LABELS = {
    "eligible": "资料有效",
    "auto_assign_required": "自动分配待补",
    "skipped": "本次跳过",
    "blocked": "缺资料",
    "protected": "已开工保护",
}

# ============================================================
# 计算过程
# ============================================================

#: 搜索深度档位（运行配置 search_depth_tier）。RunGenerationContract.js 的 depthTiers（契约钉住）；配置项选项文案也取这一份。
SEARCH_DEPTH_TIER_LABELS = {"fast": "快速", "standard": "常规", "deep": "深入"}
#: 求解阶段（求解内核的 9 个阶段码，唯一映射在 core/infrastructure/solve_host.py 的 SOLVE_STAGE_CODES）：运行进度、候选来源
#: 与保存过程的阶段都读它。WorkbenchTerms.js 的 searchStages，经 WorkbenchTerms.search_stage 读出（契约钉住）。
SEARCH_STAGE_LABELS = {
    "construct": "生成初始方案",
    "insert_only": "只插入新批次",
    "cutpoints": "按急单交期分批试排",
    "relax": "放宽资源限制重排",
    "profiles": "按规则生成方案",
    "graph_ready": "按工序关联顺序排入",
    "repair": "局部微调方案",
    "vns": "多方式交叉调整",
    "iterated_greedy": "继续优化工序顺序",
}
#: 进步标记。WorkbenchTerms.js 的 processFlags，经 WorkbenchTerms.process_flag 读出（契约钉住）。
PROCESS_FLAG_LABELS = {
    "first_valid": "首次有效结果",
    "first_complete": "本次计算范围首次排齐",
    "strict_improvement": "评分改善",
    "final": "最终记录",
}
#: 共同优化的停止原因。RunDecisionProcess.jsx 的 stopLabels（契约钉住）：greedy_single_construction——快速计算
#: （algo_mode 不是 improve）完成构造后不再迭代改进；budget_exhausted——本档搜索深度的排法计算次数已用完；
#: stagnated——连续计算没有进一步改善；search_exhausted——当前搜索在有限轮转下已无新的候选排法可继续探索（或无待排工序）。
PROCESS_STOP_REASON_LABELS = {
    "greedy_single_construction": "快速计算完成，未继续迭代改进",
    "budget_exhausted": "已用完本档搜索深度的排法计算次数",
    "stagnated": "连续计算暂无进一步改善",
    "search_exhausted": "当前搜索已结束",
}
#: 方向状态。RunDecisionProcess.jsx 的 opportunityLabels（契约钉住）。
OBJECTIVE_STATUS_LABELS = {
    "searched": "已探索",
    "paused_no_gain": "已暂停暂无改善的探索",
    "not_applicable": "该方向当前不适用",
}
#: 目标评价范围。RunDecisionProcessChart.jsx 的 scopeLabels（契约钉住）。
PROCESS_SCOPE_LABELS = {
    "all_batches": "本次参与计算的全部批次",
    "completed_batches_only": "本次计算范围内工序已排齐的批次",
    "unknown": "未知",
}
# ============================================================
# 报工来源与更正记录、资源文件只读明细
# ============================================================

#: 更正记录的动作。WorkbenchTerms.report_actions（契约钉住）。
REPORT_ACTION_LABELS = {"create": "新增", "supplement": "补齐", "correct": "更正"}
#: 报工来源。WorkbenchTerms.report_sources（契约钉住）。只有这两个码：ReportSource（core/models/enums.py），报工台账
#: source 列 NOT NULL 且受 CHECK 约束（core/infrastructure/workbench_execution_ledger_schema.py）。
REPORT_SOURCE_LABELS = {"manual": "手工填写", "excel": "Excel 导入"}
#: 更正记录前后值的项目名。ReportDetail.jsx 的 fields（契约钉住）。
REPORT_REVISION_FIELD_LABELS = {
    "actual_start": "实际开工",
    "actual_end": "本次实际结束",
    "completed_quantity": "本次完成数量",
    "effective_processing_hours": "有效加工工时（小时）",
    "remark": "备注",
}
#: 人员、供应商的停用原因。resource-contract.js 的 fieldValue 内 inactive_reason 一项（契约钉住）。
INACTIVE_REASON_LABELS = {"disabled": "停用", "leave": "请假", "pending_review": "待复核"}
#: 原技能明细、原设备授权的项目名。ResourceFileContract.js 的 detailFields（契约钉住）。
RESOURCE_DETAIL_FIELD_LABELS = {
    "skill_details": {
        "op_type_code": "工种编号",
        "skill_level": "技能级别",
        "is_primary": "是否主要",
        "created_at": "创建时间",
    },
    "machine_authorizations": {
        "machine_code": "设备编号",
        "operator_code": "工号",
        "skill_level": "技能级别",
        "is_primary": "是否主要",
        "created_at": "创建时间",
    },
}

# ============================================================
# 实际甘特的计划列
# ============================================================

#: 计划数量依据。PlanDetailsUI.jsx 工序详情「数量依据」一格的行内写法。
PLAN_QUANTITY_BASIS_LABELS = {
    "run_admission": "来自排产候选方案",
    "trial_creation": "来自试调草稿",
}
#: 计划事件类型。PlanDetailsUI.jsx 工序详情「安排类型」一格的行内写法；普通工序没有这一项。
PLAN_EVENT_KIND_LABELS = {"point": "零工时工序"}

# ============================================================
# 筛选范围里的取值（各项目名由各导出自己写，等同表头）
# ============================================================

#: 现场分析的分析范围（focus）。ReportControls.jsx 的 focuses（契约钉住）。
REPORT_FOCUS_LABELS = {
    "all": "全部工序",
    "unreported": "待报工",
    "unclosed": "到期未确认完成",
    "late_open": "超时未确认完成",
    "finish_late": "已确认晚完成",
    "complete": "已确认整道完工",
    "data_gaps": "数据待补",
}
#: 现场分析筛选的项目名。ReportControls.jsx 的 scopeNames（契约钉住）。
REPORT_SCOPE_LABELS = {
    "plan_finish_date_from": "计划完工起日",
    "plan_finish_date_to": "计划完工止日",
    "batch_ref": "批次",
    "query": "搜索",
    "resource_type": "资源类型",
    "resource_ref": "关联资源",
    "actual_machine_ref": "实际设备",
    "actual_operator_ref": "实际人员",
    "focus": "分析范围",
}
#: 实际甘特的本地筛选（late_filter）。ActualGanttModel.js 的 lateLabels（契约钉住）。
ACTUAL_GANTT_LATE_FILTER_LABELS = {"all": "全部工序", "finishLate": "已晚完成", "unclosed": "到期未确认完成"}
#: 实际甘特的报工状态快筛（feedback）。
ACTUAL_GANTT_FEEDBACK_FILTER_LABELS = {"all": "全部工序", "reported": "有报工", "unreported": "待报工"}
#: 校准的建议状态筛选。CalibrationControls.jsx「状态」下拉的行内选项。
CALIBRATION_STATUS_FILTER_LABELS = {
    "all": "全部状态",
    "suggested": "已有建议",
    "collecting": "积累中",
    "has_samples": "已有可用记录",
    "insufficient_data": "数据不足",
}
#: 校准的偏差筛选。CalibrationControls.jsx 勾选框的行内文字；不勾即 all，页面不写字。
CALIBRATION_DEVIATION_FILTER_LABELS = {"over_20_percent": "仅看绝对偏差 > 20%"}
#: 校准的排序列。CalibrationAPI.js 的 sorts（契约钉住）。
CALIBRATION_SORT_LABELS = {
    "part_no": "图号",
    "operation_label": "工序名称",
    "old_unit_hours": "原单件定额",
    "suggested_unit_hours": "建议单件定额",
    "sample_count": "可用记录数",
    "absolute_deviation_percent": "绝对偏差",
    "status": "状态",
}
#: 排序方向。各明细「顺序」下拉的行内选项（RunDecisionDetails.jsx、RunDecisionResources.jsx、RunDecisionPreparation.jsx、
#: RunDecisionProcess.jsx、CalibrationWorkspace.jsx 同一写法）。
SORT_DIRECTION_LABELS = {"asc": "升序", "desc": "降序"}
#: 批次影响的变化筛选。RunDecisionDetails.jsx 的 batchChanges（契约钉住）。
DECISION_BATCH_CHANGE_LABELS = {
    "all": "全部",
    "changed": "有明确变化",
    "earlier": "预计完工提前",
    "later": "预计完工推迟",
    "new_overdue": "新增超期",
    "relieved_overdue": "解除超期",
    "completion_improved": "工序安排改善",
    "completion_worsened": "工序安排变差",
    "operation_changed": "工序安排变化",
    "unchanged": "持平",
    "unknown": "差值待确认",
}
#: 工序变化的变化筛选。RunDecisionDetails.jsx 的 operationChanges（契约钉住）。
DECISION_OPERATION_CHANGE_LABELS = {
    "all": "全部",
    "changed": "有明确变化",
    "added": "新增安排",
    "removed": "移除安排",
    "moved": "时间移动",
    "machine_changed": "设备变化",
    "operator_changed": "人员变化",
    "supplier_changed": "供应商变化",
    "source_changed": "内外协变化",
    "status_changed": "排产状态变化",
    "unchanged": "持平",
    "unknown": "差值待确认",
}
#: 批次影响的当前状态筛选（delivery_filter）。RunDecisionDetails.jsx 的 deliveryFilters（契约钉住）。
DECISION_DELIVERY_FILTER_LABELS = {
    "attention": "需关注：超期、待料、未排",
    "all": "全部批次",
    "overdue": "已确认超期",
    "deferred": "待料未排",
    "unplanned": "其他未排",
    "on_time": "已确认准时",
}
#: 批次影响的排序。RunDecisionDetails.jsx 的 batchSorts（契约钉住）。
DECISION_BATCH_SORT_LABELS = {
    "current_priority": "当前风险优先",
    "worsened": "恶化优先",
    "improved": "改善优先",
    "after_delay_hours": "当前超期",
    "delay_delta_hours": "超期变化",
    "finish_delta_hours": "完工变化",
    "batch_id": "批次编号",
}
#: 资源影响的排序。RunDecisionResources.jsx 的 sorts（契约钉住）。
DECISION_RESOURCE_SORT_LABELS = {
    "after_peak_utilization": "当前单日最高占用率",
    "after_utilization": "当前班表内占用比例",
    "utilization_delta": "占用比例增幅",
    "after_demand_hours": "当前班内工序总工时",
    "after_available_hours": "当前可排总时长",
    "label": "资源名称",
}
#: 资源影响的状态筛选（pressure_filter）。RunDecisionResources.jsx 的 pressureFilters（契约钉住）。
DECISION_PRESSURE_FILTER_LABELS = {
    "all": "全部资源",
    "high_pressure": "高负荷",
    "demand_overload": "需求超载",
    "off_shift_actual_work": "非工作时段报工",
    "zero_capacity_reservation": "排在非工作时段",
    "conflicts": "班表内冲突",
    "unknown": "班表待确认",
}
#: 资源时段的粒度（grain）。RunDecisionResources.jsx 的 grains（契约钉住）。
DECISION_GRAIN_LABELS = {"hour": "小时", "shift": "班次", "day": "天", "week": "周"}
#: 准备需求的需求范围（work_scope）。RunDecisionPreparation.jsx「需求范围」下拉的行内选项。
DECISION_WORK_SCOPE_LABELS = {"all": "本次全部工序", "remaining": "未安排工序（含缺料）"}
#: 准备需求的安排状态筛选（allocation_state）。RunDecisionPreparation.jsx「安排状态」下拉：all 为行内选项，其余取工序安排状态。
DECISION_ALLOCATION_FILTER_LABELS = {"all": "全部安排方式", **PREPARATION_ALLOCATION_LABELS}
#: 工种切换的方案筛选（event_side）。RunDecisionPreparation.jsx「方案」下拉：all 为行内选项，其余取事件侧。
DECISION_EVENT_SIDE_FILTER_LABELS = {"all": "双方安排", **CHANGEOVER_SIDE_LABELS}
#: 准备需求的排序。RunDecisionPreparation.jsx 的 prepSorts（契约钉住）。
DECISION_PREPARATION_SORT_LABELS = {
    "sequence": "工序顺序",
    "batch_id": "批次编号",
    "after_setup_hours": "当前准备工时",
    "after_required_hours": "当前标准需求",
    "setup_delta_hours": "准备工时变化",
}
#: 工种切换的排序。RunDecisionPreparation.jsx 的 eventSorts（契约钉住）。
DECISION_CHANGEOVER_SORT_LABELS = {"next_start": "后序开始", "machine_label": "设备名称", "next_batch_id": "后序批次"}
#: 计算过程进展点的排序。RunDecisionProcess.jsx 的 sorts（契约钉住）。
DECISION_PROCESS_SORT_LABELS = {"seq": "排法计算顺序", "primary_value": "主目标值"}

# ============================================================
# 新起叫法：页面暂无对应叫法，叫法按产生它的代码定
# ============================================================

#: 实际工作片段状态。资源投影按时段内有无已保存的现场报工写 recorded / not_recorded。
ACTUAL_WORK_STATE_LABELS = {"recorded": "有现场报工", "not_recorded": "无现场报工"}
#: 范围成员类型。页面暂无对应叫法。评价范围的两组成员：已安排工序、已排齐批次；
#: 页面同一组数字写作“已安排 N 道工序，已排齐 N 批”（RunCandidateControls.jsx）。
SCOPE_MEMBER_KIND_LABELS = {"scheduled_operation": "已安排工序", "complete_batch": "已排齐批次"}
#: 推荐说明固定选择行的范围与来源。页面暂无对应叫法。页面把这组记录放在“共同优化的推荐规则与数值”之下，
#: 引用名写“查看保存的选择依据”（RunDecisionRecommendation.jsx）。
RECOMMENDATION_FIXED_SCOPE_LABELS = {"fixed_algorithm_selection": "共同优化的推荐规则"}
RECOMMENDATION_FIXED_SOURCE_LABELS = {"saved_selection": "保存的选择依据"}
#: 推荐结论类型（结论行的比较对象值）。页面暂无对应叫法（只作页面属性）。run/decision_recommendation.py：
#: complete 为整次范围工序已排齐；schedulable_scope 为可排的都已排齐、只剩缺料批次；其余为 partial。
RECOMMENDATION_TYPE_LABELS = {
    "complete": "工序已排齐",
    "schedulable_scope": "缺料以外工序已排齐",
    "partial": "有工序未排齐",
}
#: 目录报表的统计对象（selection）。页面暂无对应叫法。超期批次统计正式计划的全部批次，
#: 资源负荷与停机影响统计与统计起止日相交的安排（core/models/workbench_report_catalog.py）。
REPORT_CATALOG_SELECTION_LABELS = {
    "all_plan_batches": "正式计划的全部批次",
    "schedule_window_overlap": "与统计起止日相交的安排",
}

# ============================================================
# 方案对比的资源各表（资源影响、资源小时 / 逐日 / 班次 / 逐周）
# ============================================================

#: 资源资料状态（两侧覆盖状态）。WorkbenchTerms.resource_states（契约钉住）：值班台、试调资源的“资料状态”与方案对比资源各表
#: 读的是同一个资源窗口状态（facts/resource_projection.py：班表齐、安排可读为 complete，有已知班表或安排为 partial）。
RESOURCE_STATE_LABELS = {
    "complete": "资料齐全",
    "partial": "部分资料缺失",
    "unavailable": "资料待确认",
    "not_applicable": "不适用",
}

# ============================================================
# 正式计划导出的交付风险（工序安排一列用上面的 DELIVERY_COMPLETION_STATE_LABELS、ACTUAL_DELIVERY_COMPLETION_LABELS）
# ============================================================

#: 交付风险。WorkbenchTerms.delivery_risks（契约钉住）；计划详情「交付风险」一格经 WorkbenchTerms.delivery_risk_label 读它。
DELIVERY_RISK_LABELS = {
    "overdue": "预计超期",
    "on_time": "预计按期",
    "unknown": "交付待确认",
    "not_applicable": "未指定交期",
}
#: 按实绩定交付的批次的交付风险：只有这两个码另有叫法，其余码仍按上表。WorkbenchTerms.js 的 actualDeliveryRisks（契约钉住）。
ACTUAL_DELIVERY_RISK_LABELS = {"overdue": "实际超期", "on_time": "实际按期"}

# ============================================================
# 报表与工时校准导出的筛选范围
# ============================================================

#: 校准明细的列名；列筛选在筛选范围里写作“筛选”加列名，同页面列筛选按钮的说明文字。CalibrationControls.jsx 的 Table 内
#: columns 行内写法，契约用例读不到。
CALIBRATION_COLUMN_LABELS = {
    "part_no": "图号 / 零件",
    "operation_label": "工序 / 来源",
    "old_unit_hours": "原定额（小时/件）",
    "suggested_unit_hours": "建议（小时/件）",
    "sample_count": "可用记录数",
    "absolute_deviation_percent": "偏差",
    "status": "状态",
}
#: 列筛选方式。页面暂无对应叫法（筛选框里只有勾选框）。include 只显示勾选的值，exclude 不显示取消勾选的值
#: （core/models/workbench_resource_table_query.py::normalize_table_column_filters、ResourceTableFilterModel.js）。
COLUMN_FILTER_MODE_LABELS = {"include": "只显示", "exclude": "不显示"}
#: 资源负荷的占用来源（metric_source）。页面暂无对应叫法。整窗占用率只按正式计划的工序安排计算，
#: core/services/report/report_engine.py::utilization_report 固定写 planned。
UTILIZATION_METRIC_SOURCE_LABELS = {"planned": "正式计划安排"}

# ============================================================
# 方案对比的方案总览、批次影响、工序变化与「指标计算方式」「比较范围」附页
# ============================================================

#: 候选方案状态（方案总览“搜索状态”）。WorkbenchTerms.candidate_statuses（契约钉住）。
CANDIDATE_STATUS_LABELS = {"completed": "计算完成", "partial": "工序未排齐"}
#: 指标分组（「指标计算方式」附页的分组）。RunDecisionComparison.jsx 的 groups（契约钉住）。
METRIC_GROUP_LABELS = {
    "completeness": "工序安排",
    "delivery": "批次交付",
    "time": "时间与目标",
    "preparation": "准备与工种切换",
    "resources": "设备与人员",
    "stability": "安排变化",
}
#: 批次影响、工序变化的变化类型，也是两个变化筛选的取值。RunDecisionDetails.jsx 的 changeLabels（契约钉住）：
#: 批次与工序两组变化筛选合成一张。
DECISION_CHANGE_KIND_LABELS = {**DECISION_BATCH_CHANGE_LABELS, **DECISION_OPERATION_CHANGE_LABELS}
#: 工序变化一侧没有安排时的排产状态。WorkbenchTerms.js 的 arrangement_states（契约钉住）；已安排的一侧页面直接画出安排，
#: 没有这一格的词。
DECISION_ARRANGEMENT_STATE_LABELS = {
    "deferred": "待料未排",
    "closed_out": "已结案退出",
    "missing": "未安排",
    "unavailable": "无对比方案",
}
#: 「比较范围」附页“筛选条件”的项目名，按明细页签分开（同一个 change_kind 在批次页签叫“变化”、在工序页签叫“工序变化”）；
#: 每个页签的键就是这个页签导出时收的全部筛选条件。取各页筛选控件旁的行内标签（RunDecisionDetails.jsx、RunDecisionResources.jsx、
#: RunDecisionPreparation.jsx、RunDecisionProcess.jsx）。页面没有可见标签的项是新起叫法：
#: 资源类型同现场分析筛选（ReportControls.jsx）的叫法；小时筛选起止取附页“小时筛选范围”一行的说法；所选时段起止是
#: 资源热力图里点选的时段；查看过程候选同计算过程导出的“查看过程候选编号”。
DECISION_FILTER_FIELD_LABELS = {
    "batches": {
        "batch_ref": "批次",
        "delivery_filter": "当前状态",
        "change_kind": "变化",
        "color_tier": "影响档位",
        "sort": "排序",
        "order": "顺序",
        "selected_batch_ref": "当前查看",
    },
    "operations": {
        "batch_ref": "批次",
        "change_kind": "工序变化",
        "resource_ref": "资源",
        "sort": "排序",
        "order": "顺序",
    },
    "resources": {
        "resource_kind": "资源类型",
        "grain": "时间粒度",
        "display_start": "小时筛选起点",
        "display_end": "小时筛选终点",
        "pressure_threshold": "关注线",
        "resource_ref": "资源",
        "pressure_filter": "状态",
        "sort": "排序",
        "order": "顺序",
    },
    "resource-days": {
        "resource_kind": "资源类型",
        "resource_ref": "资源",
        "grain": "时间粒度",
        "display_start": "小时筛选起点",
        "display_end": "小时筛选终点",
        "bucket_start": "所选时段起点",
        "bucket_end": "所选时段终点",
        "pressure_threshold": "关注线",
    },
    "preparation": {
        "work_scope": "需求范围",
        "batch_ref": "批次",
        "machine_ref": "设备",
        "allocation_state": "安排状态",
        "sort": "排序",
        "order": "顺序",
    },
    "changeovers": {"machine_ref": "设备", "event_side": "方案", "sort": "排序", "order": "顺序"},
    "process": {"process_candidate_ref": "查看过程候选", "objective": "优化方向", "sort": "排序", "order": "顺序"},
}
#: 工序变化导出的排序（sort）。页面暂无对应叫法（选中批次的工序链固定按工序顺序）。
#: run/decision_impact.py 的 OPERATION_SORTS，叫法取工序变化导出的同名列。
DECISION_OPERATION_SORT_LABELS = {
    "sequence": "工序顺序",
    "start_delta_hours": "开始变化",
    "end_delta_hours": "结束变化",
    "batch_id": "批次编号",
    "change_kind": "变化类型",
}

# ============================================================
# 方案对比的推荐说明与计算过程：页面表照抄，及页面暂无叫法的新起叫法
# ============================================================

#: 共同候选来源目录里每个候选的状态沿用上面的 CANDIDATE_STATUS_LABELS（方案总览“搜索状态”同一张表）。
#: 候选实际生成与派工的生成策略、派工方式、派工规则（共同候选来源目录）。WorkbenchTerms.js 的 conditionValues 同名三项
#: （契约钉住）；派工规则 atc 可带交期视野参数 atc:k=<值>，页面写作“综合判断更紧急的先做（交期视野 <值>）”。
SORT_STRATEGY_LABELS = {
    "priority_first": "优先级优先",
    "due_date_first": "交期优先",
    "weighted": "综合优先级和交期",
    "fifo": "先进先出",
}
DISPATCH_MODE_LABELS = {"batch_order": "按批次顺序排", "sgs": "智能派工"}
DISPATCH_RULE_LABELS = {
    "slack": "时间余量少的先做",
    "cr": "交期更紧、剩余时间更吃紧的先做",
    "atc": "综合判断更紧急的先做",
}
#: 候选生成的计算模式（运行配置 algo_mode），方案来源的算法事实（facts/candidate_projection.algorithm_facts）读它。页面
#: WorkbenchTerms.js 的 conditionValues.algo_mode 只写“快速计算 / 精细计算”，这里是方案来源记录的完整叫法。
ALGO_MODE_LABELS = {"greedy": "快速计算", "improve": "精细计算（较慢，结果通常更好）"}
#: 推荐说明里保存的选择依据（固定选择行、选择依据解释行）的状态。页面暂无对应叫法。固定选择行这一项保存了值写
#: complete、没有值写 unavailable（run/decision_recommendation_export.py）；解释行同理（facts/decision_selection_explanation.py）。
RECOMMENDATION_SELECTION_STATE_LABELS = {"complete": "已保存", "unavailable": "未保存"}
#: 推荐说明结论行的状态。页面暂无对应叫法。run/decision_recommendation.py 在候选里找到保存的推荐方案写 available，
#: 否则 unavailable；页面没有推荐时的标题写“本次排产暂无推荐方案”（RunDecisionRecommendation.jsx）。
RECOMMENDATION_CONCLUSION_STATE_LABELS = {"available": "已有推荐方案", "unavailable": "暂无推荐方案"}
#: 推荐说明选择依据解释行的范围。固定选择行的 fixed_algorithm_selection 沿用 RECOMMENDATION_FIXED_SCOPE_LABELS；
#: saved_scoring_scope（各评分分量）取页面同一组记录的叫法“推荐评分范围”（RunDecisionRecommendation.jsx）；
#: shared_search（“共同优化”一项：多个业务方向共用一次求解和一份安排档案）页面暂无对应叫法。
RECOMMENDATION_SELECTION_SCOPE_LABELS = {
    **RECOMMENDATION_FIXED_SCOPE_LABELS,
    "shared_search": "多个方向共用的一次求解",
    "saved_scoring_scope": "推荐评分范围",
}
#: 影响账单颜色档、差值归因与调整原因的中文叫法，供导出与比较范围附页使用。
PLAN_IMPACT_COLOR_TIER_LABELS = {
    "red": "新增超期",
    "orange": "超期加剧",
    "yellow": "顺延或换设备",
    "green": "无变化或提前",
    "neutral": "不可比或待排齐",
}
PLAN_IMPACT_ATTRIBUTION_LABELS = {
    "site_deviation": "现场偏差",
    "plan_difference": "方案差",
}
PLAN_IMPACT_REASON_LABELS = {
    "original_infeasible": "原安排已不成立",
}
#: 有在用底盘时三张策略卡的角色标签（裁决单 T3-4 与看板 #99 联合冻结）。
STRATEGY_ROLE_LABELS = {
    "insert_only": "A 原计划不动·见缝插针",
    "rush_minimal_shift": "B 急单按期·最小顺延（推荐）",
    "global_reoptimize": "C 全厂重新统筹",
}
#: C 卡沿用 B 卡已验证安排时的中文说明（C 卡只会复用 B 卡）。
STRATEGY_CARD_REUSE_LABELS = {
    "rush_minimal_shift": "沿用急单按期方案",
}
#: 导入外键报错与操作指路共用的唯一基础资料维护入口路径词表。
MAINTENANCE_ENTRY_PATHS = {
    "op_type_internal": "基础资料 → 自制工种",
    "op_type_external": "基础资料 → 外协工种",
    "op_type": "基础资料 → 自制工种 / 外协工种",
    "machine": "基础资料 → 设备",
    "machine_group": "基础资料 → 设备 → 维护设备组",
    "operator": "基础资料 → 人员",
    "shift_profile": "基础资料 → 人员 → 维护班次",
    "supplier": "基础资料 → 供应商",
    "part": "基础资料 → 工艺",
}
#: 基础资料关系列、默认班次与表单空值文案（与前端 resource-contract.js 同字，跨语言契约锁定）。
EMPTY_RELATION_LABEL = "未选"
DEFAULT_SHIFT_PROFILE_LABEL = "跟随全局工作日历"
EMPTY_FIELD_LABEL = "未填写"

# ============================================================
# 排产超期核对：五端与双栈导出共用四列表头与分区标题
# ============================================================

#: 五端与双栈导出共用的超期核对四列表头（与前端 WorkbenchTerms / TrialExport 同字锁死）。
DELAY_DIAGNOSIS_EXPORT_HEADERS = (
    "超期概况",
    "已确认情况与可能线索",
    "资料缺项",
    "建议先核对",
)
#: 超期核对面板分区标题与重叠时段提示（与前端 WorkbenchTerms 同字锁死）。
DELAY_DIAGNOSIS_SECTION_LABELS = {
    "title": "超期核对",
    "summary": "超期概况",
    "confirmed": "已确认情况",
    "clues": "可能线索",
    "ledger": "时间明细",
    "gaps": "资料缺项",
    "suggestion": "建议先核对",
    "overlap_note": "同一时段可能有多种情况，各项时长不能相加。",
}
