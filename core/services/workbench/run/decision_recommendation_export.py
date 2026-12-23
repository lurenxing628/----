"""Three inspectable flat tables from the same recommendation and source facts.

Each row's cells are written for people as the row is built: codes in Chinese, yes/no as 是/否, factory times with a
space. Record kinds, metric keys and paths, the raw values of the saved selection and the detail locators stay as saved.
"""

from core.models.workbench_run_effort import public_operation_effort
from core.models.workbench_terms import (
    ADMISSION_STATUS_LABELS,
    BASELINE_KIND_LABELS,
    COMPARISON_MODE_LABELS,
    DELAY_DIAGNOSIS_EXPORT_HEADERS,
    DELIVERY_ISSUE_LABELS,
    DUE_STATE_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    RECOMMENDATION_CONCLUSION_STATE_LABELS,
    RECOMMENDATION_FIXED_SCOPE_LABELS,
    RECOMMENDATION_FIXED_SOURCE_LABELS,
    RECOMMENDATION_SELECTION_SCOPE_LABELS,
    RECOMMENDATION_SELECTION_STATE_LABELS,
    RECOMMENDATION_STATE_LABELS,
    RECOMMENDATION_TYPE_LABELS,
    RESOURCE_VIEW_LABELS,
    TRADEOFF_KIND_LABELS,
)
from core.services.workbench.facts.export_cells import (
    batch_arrangement,
    batch_finish_label,
    batch_risk_label,
    boolean_text,
    delay_diagnosis_cells,
    local_time_text,
)
from core.services.workbench.facts.table_cells import percent_number

from .decision_export_cells import baseline_ref, code_issue_text, delta_direction_text, issue_text
from .decision_preparation_export import EFFORT_FIELDS, effort_values

COMMON_HEADERS = (
    "排产编号",
    "归档编号",
    "读取编号",
    "读取时间",
    "保存推荐候选编号",
    "当前查看候选编号",
    "比较模式",
    "查看基准编号",
    "查看基准类型",
    "范围起点（含）",
    "范围终点（不含）",
    "资源视角",
    "推荐版本",
)
EXPLANATION_FIELDS = (
    "record_kind",
    "指标标识",
    "名称",
    "范围",
    "来源",
    "状态",
    "变化方向",
    "单位",
    "基准值",
    "比较对象值",
    "差值",
    "主项类别",
    "主项顺序",
    "相关明细类型",
    "相关明细永久编号",
    "相关明细候选编号",
    "相关明细页签",
    "相关明细比较起点",
    "相关明细比较终点",
    "相关明细筛选字段",
    "相关明细筛选值",
    "说明",
    "指标版本",
)
COMPLETION_FIELDS = (
    "record_kind",
    "安排组号",
    "安排来源类型",
    "候选永久编号",
    "候选名称",
    "来源可用",
    "批次永久编号",
    "批次编号",
    "安排分类",
    "双方工序都已排齐",
    "批次工序安排状态",
    "交付状态",
    "交期状态",
    "交期",
    "预计完工",
    "已排部分预计结束",
    "拖期小时",
    "工序总数",
    "已排工序数",
    "其他未安排工序数",
    "缺料未安排工序数",
    "安排缺少资料",
) + DELAY_DIAGNOSIS_EXPORT_HEADERS
REMAINING_FIELDS = (
    "record_kind",
    "安排组号",
    "安排来源类型",
    "候选永久编号",
    "候选名称",
    "来源可用",
    "批次永久编号",
    "批次编号",
    "工序永久编号",
    "零件名称",
    "工序号",
    "工序名称",
    "单件编号",
    "排产时安排状态",
    "排产时说明",
) + tuple(label for label, _ in EFFORT_FIELDS)
RECOMMENDATION_HEADERS = COMMON_HEADERS + EXPLANATION_FIELDS
COMPLETION_HEADERS = COMMON_HEADERS + COMPLETION_FIELDS
REMAINING_HEADERS = COMMON_HEADERS + REMAINING_FIELDS
RECOMMENDATION_CSV_HEADERS = tuple(dict.fromkeys(RECOMMENDATION_HEADERS + COMPLETION_HEADERS + REMAINING_HEADERS))
_FIXED_SELECTION_FIELDS = (
    ("primary_objective", "主目标"),
    ("target_objectives", "目标方向"),
    ("selected_candidate_ref", "本轮推荐候选编号"),
    ("objective_winners", "各方向代表候选编号"),
    ("objective_winner_reasons", "各方向代表缺项原因"),
    ("objective_field_order", "各方向评分指标顺序"),
    ("selected_score", "主目标保存评分"),
    ("reason_code", "选择原因"),
)


def _scalars(value, path):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _scalars(item, path + "." + key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _scalars(item, path + "[" + str(index) + "]")
    else:
        yield path, value


def _metric_values(entry):
    """A difference's metric cells; percentages are written in percentage points, as on the page. The note is the
    entry's sentence; a reason the sentence does not already state (it is not ``指标名：原因``: different coverage, a
    common due-date reason) follows it in parentheses, where the page sets it apart (``说明 N`` / the line below)."""
    percent = entry["unit"] == "%"
    reason, text = entry["reason"], entry["text"]
    note = (
        text
        if reason is None or text == entry["label"] + "：" + reason["message"]
        else text + "（" + reason["message"] + "）"
    )
    return {
        "指标标识": entry["metric_key"],
        "名称": entry["label"],
        "范围": METRIC_SCOPE_LABELS[entry["scope"]],
        "来源": METRIC_SOURCE_LABELS[entry["source"]],
        "指标版本": entry["metric_version"],
        "单位": entry["unit"],
        "状态": RECOMMENDATION_STATE_LABELS[entry["state"]],
        "变化方向": delta_direction_text(entry),
        **{
            label: percent_number(entry[key]) if percent and entry[key] is not None else entry[key]
            for label, key in (("基准值", "reference_value"), ("比较对象值", "selected_value"), ("差值", "value"))
        },
        "说明": note,
    }


def _explanations(data):
    recommendation, basis = data["recommendation"], data["selection_basis"]
    conclusion = recommendation["recommendation_type"]
    yield {
        "record_kind": "conclusion",
        "指标标识": "recommendation_type",
        "名称": "推荐结论",
        "范围": METRIC_SCOPE_LABELS["full_admission"],
        "状态": RECOMMENDATION_CONCLUSION_STATE_LABELS[recommendation["state"]],
        "比较对象值": None if conclusion is None else RECOMMENDATION_TYPE_LABELS[conclusion],
        "说明": recommendation["headline"],
    }
    for field, label in _FIXED_SELECTION_FIELDS:
        for key, value in _scalars(basis[field], field):
            yield {
                "record_kind": "fixed_selection",
                "指标标识": key,
                "名称": label,
                "范围": RECOMMENDATION_FIXED_SCOPE_LABELS["fixed_algorithm_selection"],
                "来源": RECOMMENDATION_FIXED_SOURCE_LABELS["saved_selection"],
                "状态": RECOMMENDATION_SELECTION_STATE_LABELS["complete" if value is not None else "unavailable"],
                "比较对象值": value,
            }
    for entry in basis["explanation"]["entries"]:
        yield {
            "record_kind": "selection_explanation",
            "指标标识": entry["key"],
            "名称": entry["label"],
            "范围": RECOMMENDATION_SELECTION_SCOPE_LABELS[entry["scope"]],
            "来源": RECOMMENDATION_FIXED_SOURCE_LABELS[entry["source"]],
            "状态": RECOMMENDATION_SELECTION_STATE_LABELS[entry["state"]],
            "单位": entry["unit"],
            "比较对象值": entry["selected_value"],
            "说明": entry["text"],
        }
    for issue in basis["explanation"]["issues"]:
        yield {
            "record_kind": "missing_evidence",
            "指标标识": issue["code"],
            "名称": "推荐依据缺少资料",
            "状态": RECOMMENDATION_STATE_LABELS["unavailable"],
            "说明": issue["message"],
        }
    main = {
        row["metric_key"]: (kind, index + 1)
        for kind in ("benefits", "costs")
        for index, row in enumerate(recommendation["current_comparison"][kind])
    }
    for entry in recommendation["current_comparison"]["all_differences"]:
        category, order = main.get(entry["metric_key"], (None, None))
        yield {
            "record_kind": "difference",
            **_metric_values(entry),
            "主项类别": None if category is None else TRADEOFF_KIND_LABELS[category],
            "主项顺序": order,
        }
        for support in entry["supporting_refs"]:
            drill = support["drill"]
            record = {
                "record_kind": "support",
                "指标标识": entry["metric_key"],
                "名称": entry["label"],
                "范围": METRIC_SCOPE_LABELS[entry["scope"]],
                "来源": METRIC_SOURCE_LABELS[entry["source"]],
                "指标版本": entry["metric_version"],
                "相关明细类型": support["kind"],
                "相关明细永久编号": support["ref"],
                "相关明细候选编号": drill["candidate_ref"],
                "相关明细页签": drill.get("comparison_tab", "gantt"),
                "相关明细比较起点": drill["range_start"],
                "相关明细比较终点": drill["range_end"],
            }
            query = {
                "side": support["side"],
                **(
                    drill.get("detail_query")
                    or {
                        key: drill[key]
                        for key in (
                            "batch_ref",
                            "operation_ref",
                            "selected_row_ref",
                            "selected_segment_index",
                            "resource_ref",
                            "resource_kind",
                            "reference_view",
                            "plan_ref",
                        )
                        if key in drill
                    }
                ),
            }
            for key, value in query.items():
                yield {**record, "相关明细筛选字段": key, "相关明细筛选值": value}


def materialize_recommendation_export(source) -> None:
    """Read what ``recommendation_export_records`` writes beyond the overview or summary: every candidate's (and an
    admission official reference's) saved deliveries and completion with its remaining operations."""
    keys = [row["candidate_ref"] for row in source.rows]
    if source.comparison_mode == "admission_official":
        keys.append("reference")
    for key in keys:
        source.completion.delivery(key)
        source.completion.scope(key, details=True)


def recommendation_export_records(source, data):
    """Retain full exact sets here; the public overview carries only bounded samples."""
    explanation = list(_explanations(data))
    groups = source.completion.groups(data["candidates"])
    by_candidate = {ref: index + 1 for index, group in enumerate(groups) for ref in group["candidate_refs"]}
    fixed = data["recommendation"]["candidate_ref"]
    common = set(source.completion.common_refs(fixed)) if fixed else set()
    contexts = [(row["candidate_ref"], row["label"], "candidate") for row in data["candidates"]]
    if source.comparison_mode == "admission_official":
        contexts.append(("reference", source.baseline["label"], "admission_official"))
    completion, remaining = [], []
    for key, label, kind in contexts:
        scope = source.completion.scope(key, details=True)
        available = scope["source_available"]
        identity = {
            "安排组号": by_candidate.get(key),
            "安排来源类型": BASELINE_KIND_LABELS[kind],
            "候选永久编号": key if key != "reference" else None,
            "候选名称": label,
            "来源可用": boolean_text(available),
        }
        for row in source.completion.delivery(key):
            ref = row["batch_ref"]
            category, complete = batch_arrangement(row, available)
            completion.append(
                {
                    "record_kind": "completion_set",
                    **identity,
                    "批次永久编号": ref,
                    "批次编号": row["batch_id"],
                    "安排分类": category,
                    "双方工序都已排齐": boolean_text(ref in common and complete),
                    "批次工序安排状态": category,
                    "交付状态": batch_risk_label(row, available),
                    "交期状态": DUE_STATE_LABELS[row["due_state"]],
                    "交期": row["due_date"],
                    "预计完工": batch_finish_label(row),
                    "已排部分预计结束": local_time_text(row["partial_planned_finish"]),
                    "拖期小时": row["delay_hours"],
                    "工序总数": row["operation_count"],
                    "已排工序数": row["scheduled_operation_count"],
                    "其他未安排工序数": row["ordinary_unscheduled_operation_count"],
                    "缺料未安排工序数": row["deferred_operation_count"],
                    "安排缺少资料": code_issue_text(row["issues"], DELIVERY_ISSUE_LABELS),
                    **dict(zip(DELAY_DIAGNOSIS_EXPORT_HEADERS, delay_diagnosis_cells(row.get("delay_diagnosis")))),
                }
            )
        for batch in scope["remaining_batches"]:
            for row in batch["operations"]:
                record = {
                    "record_kind": "remaining_work",
                    **identity,
                    "批次永久编号": row["batch_ref"],
                    "批次编号": row["batch_label"],
                    "工序永久编号": row["operation_ref"],
                    "零件名称": row["part_label"],
                    "工序号": row["sequence"],
                    "工序名称": row["process_label"],
                    "单件编号": row["piece_id"],
                    "排产时安排状态": ADMISSION_STATUS_LABELS[row["disposition_status"]],
                    "排产时说明": issue_text(row["reasons"]),
                }
                record.update(
                    {
                        field: value
                        for (field, _path), value in zip(EFFORT_FIELDS, effort_values(public_operation_effort(row)))
                    }
                )
                remaining.append(record)
        if not available:
            remaining.append(
                {
                    "record_kind": "remaining_unavailable",
                    **identity,
                    "排产时说明": "这份方案未保存完整安排，无法确认未安排工序及其所需工时。",
                }
            )
    return {"推荐说明": explanation, "工序安排": completion, "剩余需求": remaining}


def common_export_columns(data, snapshot):
    scope, baseline = data["scope"], data["baseline"]
    return [
        data["run"]["run_ref"],
        data["capture_ref"],
        snapshot["snapshot_ref"],
        local_time_text(snapshot["as_of"]),
        data["recommendation"]["candidate_ref"],
        scope["selected_candidate_ref"],
        COMPARISON_MODE_LABELS[scope["comparison_mode"]],
        baseline_ref(baseline),
        BASELINE_KIND_LABELS[baseline["kind"]],
        local_time_text(scope["range_start"]),
        local_time_text(scope["range_end"]),
        RESOURCE_VIEW_LABELS[scope["resource_view"]],
        data["recommendation"]["recommendation_version"],
    ]


def recommendation_export_tables(data, snapshot):
    common = common_export_columns(data, snapshot)
    definitions = (("推荐说明", EXPLANATION_FIELDS), ("工序安排", COMPLETION_FIELDS), ("剩余需求", REMAINING_FIELDS))
    return {
        title: (
            COMMON_HEADERS + fields,
            [common + [row.get(field) for field in fields] for row in data["export_recommendation"][title]],
        )
        for title, fields in definitions
    }


def recommendation_csv(data, snapshot):
    common = dict(zip(COMMON_HEADERS, common_export_columns(data, snapshot)))
    return RECOMMENDATION_CSV_HEADERS, [
        [merged.get(field) for field in RECOMMENDATION_CSV_HEADERS]
        for rows in data["export_recommendation"].values()
        for row in rows
        for merged in ({**common, **row},)
    ]
