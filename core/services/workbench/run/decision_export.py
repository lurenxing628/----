"""同次比较目录、数值和差值直接写入离线总览。"""

import codecs
import csv
from tempfile import SpooledTemporaryFile
from types import MappingProxyType
from typing import Any, Dict, Optional, Sequence, Tuple

from core.models.enums import BATCH_PRIORITY_LABELS, SOURCE_TYPE_LABELS
from core.models.workbench_action_values import FileDownload
from core.models.workbench_run_baseline import occupied_resources
from core.models.workbench_run_candidate import reject
from core.models.workbench_terms import (
    CANDIDATE_STATUS_LABELS,
    DECISION_ARRANGEMENT_STATE_LABELS,
    DECISION_CHANGE_KIND_LABELS,
    DECISION_FILTER_FIELD_LABELS,
    DELAY_DIAGNOSIS_EXPORT_HEADERS,
    DELIVERY_ISSUE_LABELS,
    DUE_ISSUE_LABELS,
    DUE_STATE_LABELS,
    EFFORT_STATE_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    PLAN_IMPACT_ATTRIBUTION_LABELS,
    PLAN_IMPACT_COLOR_TIER_LABELS,
    PLAN_IMPACT_REASON_LABELS,
    RETENTION_REASON_LABELS,
    STRATEGY_ROLE_LABELS,
)
from core.services.common.excel_instruction_sheet import close_write_only_sheets
from core.services.common.excel_templates import (
    configure_export_sheet,
    has_invalid_xlsx_text,
    mark_xlsx_text_cell,
    validate_xlsx_cell,
)
from core.services.workbench.facts.bounded_export_stream import save_workbook_bytes
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import metric_definitions
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.export_cells import (
    batch_arrangement,
    batch_finish_label,
    batch_risk_label,
    boolean_text,
    csv_cell,
    delay_diagnosis_cells,
    local_time_text,
    occupied_resource_display,
    resource_display,
)
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns
from core.services.workbench.facts.table_cells import percent_number

from .decision import decision_overview, decision_summary, materialize_overview, materialize_summary
from .decision_export_cells import (
    STATE_LABELS,
    code_issue_text,
    issue_text,
    overview_difference_cells,
)
from .decision_export_scope import DEFINITION_HEADERS, DETAIL_TITLES, PERIOD_TITLES, definition_rows, scope_rows
from .decision_preparation_export import (
    CHANGEOVER_HEADERS,
    PREPARATION_HEADERS,
    RUNTIME_OPERATION_HEADERS,
    changeover_rows,
    preparation_rows,
    runtime_operation_values,
)
from .decision_preparation_queries import (
    admit_preparation_filters,
    normalize_preparation_filters,
    preparation_export_items,
)
from .decision_process import normalize_process_filters, process_export_records, resolve_process_filters
from .decision_process_export import process_csv, process_export_tables
from .decision_queries import (
    AdmittedDetailFilters,
    admit_detail_filters,
    decision_export_items,
    normalize_filters,
    snapshot_detail_filters,
)
from .decision_recommendation_export import (
    materialize_recommendation_export,
    recommendation_csv,
    recommendation_export_records,
    recommendation_export_tables,
)
from .decision_resource_export import (
    COVERAGE_OPERATION_HEADERS,
    RESOURCE_CONFLICT_HEADERS,
    RESOURCE_DAY_HEADERS,
    RESOURCE_HEADERS,
    coverage_operation_refs,
    coverage_operation_rows,
    resource_conflict_rows,
    resource_day_rows,
    resource_rows,
)
from .decision_resources import (
    AdmittedResourceFilters,
    admit_resource_filters,
    admit_resource_target,
    check_resource_window_bounds,
    resource_export_document,
    selected_bucket_bounds,
)
from .decision_session import decision_snapshot_scope, known_decision_fields, known_process_filters
from .decision_source import DecisionSource, admit_decision_query

HEADERS = (
    "对比基准",
    "所选方案",
    "推荐方案",
    "范围开始",
    "范围结束",
    "候选名称",
    "搜索状态",
    "应排范围状态",
    "交付覆盖状态",
    "指标",
    "单位",
    "指标范围",
    "指标计算方式",
    "覆盖状态",
    "数值",
    "已知小计",
    "已知数量",
    "未知数量",
    "总数量",
    "对比基准数值",
    "差值（候选减对比基准）",
    "差值状态",
    "变化方向",
    "缺项说明",
)
BATCH_HEADERS = (
    "批次号",
    "零件编号",
    "零件名称",
    "数量",
    "优先级",
    "交期",
    "交期状态",
    "交期缺项",
    "对比基准工序安排",
    "所选工序安排",
    "对比基准交付状态",
    "所选交付状态",
    "对比基准预计完工",
    "所选预计完工",
    "对比基准已排部分预计结束",
    "所选已排部分预计结束",
    "结束变化（小时）",
    "对比基准超期（小时）",
    "所选超期（小时）",
    "超期变化（小时）",
    "变化类型",
    "工序总数",
    "对比基准已排工序数",
    "所选已排工序数",
    "对比基准未排工序数",
    "所选未排工序数",
    "对比基准缺料未安排工序数",
    "所选缺料未安排工序数",
    "对比基准其他未安排工序数",
    "所选其他未安排工序数",
    "对比基准缺项",
    "所选缺项",
)
BATCH_HEADERS += (
    "当前待处理类别",
    "已确认变化工序数",
    "变化待确认工序数",
    "工序变化覆盖状态",
    "影响档位",
    "距交期余量（小时）",
    "换设备工序数",
    "是否钉死",
    "仍超期",
    "交期已改",
    "差值归因",
    "调整原因",
) + DELAY_DIAGNOSIS_EXPORT_HEADERS
OPERATION_HEADERS = (
    "批次号",
    "零件名称",
    "工序号",
    "工序名称",
    "分件编号",
    "数量",
    "对比基准开始",
    "所选开始",
    "开始变化（小时）",
    "对比基准结束",
    "所选结束",
    "结束变化（小时）",
    "对比基准设备",
    "所选设备",
    "设备变化",
    "对比基准人员",
    "所选人员",
    "人员变化",
    "对比基准来源",
    "所选来源",
    "来源变化",
    "变化类型",
    "标准准备工时",
    "标准单件工时",
    "执行目标量",
    "剩余数量",
    "标准总工时",
    "工时计算方式",
    "工时状态",
    "排产时保护",
    "对比基准保留原因",
    "所选保留原因",
    "排产时执行状态",
    "排产时已完数量",
    "排产时首次实开",
    "排产时确认完工",
    "对比基准缺项",
    "所选缺项",
)
OPERATION_HEADERS += RUNTIME_OPERATION_HEADERS
OPERATION_HEADERS += (
    "对比基准排产状态",
    "所选排产状态",
    "排产状态变化",
    "对比基准未排说明",
    "所选未排说明",
    "已确认变化项",
    "对比基准供方",
    "所选供方",
    "供方变化",
)
#: 批次影响“当前待处理类别”。页面没有同一格的词（当前状态一格写交付风险与未安排工序数），沿用导出现有写法。
_ATTENTION_LABELS = {"overdue": "预计超期", "deferred": "因缺料暂未安排", "unplanned": "其他未安排"}
#: 工序变化两侧的排产状态：没有安排的一侧取页面的词，已安排的一侧页面直接画出安排，沿用导出现有写法“已安排”。
_ARRANGEMENT_STATE_LABELS = {"arranged": "已安排", **DECISION_ARRANGEMENT_STATE_LABELS}
_CHANGED_FIELD_LABELS = {
    "start": "开工",
    "end": "完工",
    "machine": "设备",
    "operator": "人员",
    "supplier": "供方",
    "source": "来源",
    "status": "排产状态",
}


def _display_number(value, definition):
    # 占用率在算法记录中是比例；总览文件按目录的百分数单位给出数字。
    return percent_number(value) if value is not None and definition["unit"] == "%" else value


def overview_rows(data):
    scope, baseline, identities = data["scope"], data["baseline"], data["export_identities"]
    common = [
        baseline["label"],
        identities["selected_label"],
        identities["recommended_label"],
        local_time_text(scope["range_start"]),
        local_time_text(scope["range_end"]),
    ]
    for candidate in data["candidates"]:
        coverage = candidate["coverage"]
        identity = [
            candidate["label"],
            CANDIDATE_STATUS_LABELS[candidate["status"]],
            STATE_LABELS[coverage["schedulable"]["state"]],
            STATE_LABELS[coverage["delivery"]["state"]],
        ]
        for definition in data["metric_definitions"]:
            metric, delta = candidate["metrics"][definition["key"]], candidate["deltas"][definition["key"]]
            value, subtotal, reference, difference = [
                _display_number(number, definition)
                for number in (metric["value"], metric["known_subtotal"], delta["reference_value"], delta["value"])
            ]
            yield (
                common
                + identity
                + [
                    definition["label"],
                    definition["unit"],
                    METRIC_SCOPE_LABELS[metric["scope"]],
                    METRIC_SOURCE_LABELS[definition["source"]],
                    STATE_LABELS[metric["state"]],
                    value,
                    subtotal,
                    metric["known_count"],
                    metric["unknown_count"],
                    metric["total_count"],
                    reference,
                    difference,
                    *overview_difference_cells(metric, delta),
                ]
            )


def _change_kinds(kinds):
    return "、".join(DECISION_CHANGE_KIND_LABELS[kind] for kind in kinds)


_SINGLE_DETAIL_CSV_IDENTITY_HEADERS = ("对比基准", "所选方案", "推荐方案")
_SINGLE_DETAIL_SECTIONS = frozenset(
    ("batches", "operations", "resources", "resource-days", "preparation", "changeovers")
)


def batch_rows(items, *, baseline_available: bool):
    for row in items:
        before, after = row["before"], row["after"]
        due_issue = row["due_issue"]
        yield [
            row["batch_id"],
            row["part_no"],
            row["part_label"],
            row["quantity"],
            BATCH_PRIORITY_LABELS[row["priority"]],
            row["due_date"],
            DUE_STATE_LABELS[row["due_state"]],
            "无" if due_issue is None else DUE_ISSUE_LABELS[due_issue],
            batch_arrangement(before, baseline_available)[0],
            batch_arrangement(after, True)[0],
            batch_risk_label(before, baseline_available),
            batch_risk_label(after, True),
            batch_finish_label(before),
            batch_finish_label(after),
            local_time_text(before["partial_planned_finish"]),
            local_time_text(after["partial_planned_finish"]),
            row["finish_delta_hours"],
            before["delay_hours"],
            after["delay_hours"],
            row["delay_delta_hours"],
            _change_kinds(row["change_kinds"]),
            after["operation_count"],
            before["scheduled_operation_count"],
            after["scheduled_operation_count"],
            before["unscheduled_operation_count"],
            after["unscheduled_operation_count"],
            before["deferred_operation_count"],
            after["deferred_operation_count"],
            before["ordinary_unscheduled_operation_count"],
            after["ordinary_unscheduled_operation_count"],
            code_issue_text(before["issues"], DELIVERY_ISSUE_LABELS),
            code_issue_text(after["issues"], DELIVERY_ISSUE_LABELS),
            "、".join(_ATTENTION_LABELS[kind] for kind in row["attention_kinds"]) or None,
            row["operation_change_count"],
            row["operation_unknown_count"],
            STATE_LABELS[row["operation_changes_state"]],
            PLAN_IMPACT_COLOR_TIER_LABELS[row["color_tier"]],
            row["slack_hours"],
            row["machine_change_count"],
            boolean_text(row["is_pinned"]),
            boolean_text(row["still_overdue"]),
            boolean_text(row["due_date_changed"]),
            "" if row["attribution_kind"] is None else PLAN_IMPACT_ATTRIBUTION_LABELS[row["attribution_kind"]],
            None if row["reason_code"] is None else PLAN_IMPACT_REASON_LABELS[row["reason_code"]],
            *delay_diagnosis_cells(after["delay_diagnosis"]),
        ]


def _resources(row, kind, codes):
    """Each side's occupied ``kind`` resources with business code + name."""
    return [occupied_resource_display(row[side], kind, codes) for side in ("before", "after")]


def _segment_cells(segment):
    """One side's arrangement: start, end, source and data gaps; a side without an arrangement leaves them empty."""
    if segment is None:
        return None, None, None, None
    return (
        local_time_text(segment["start"]),
        local_time_text(segment["end"]),
        SOURCE_TYPE_LABELS[segment["source"]],
        issue_text(segment["data_gaps"]),
    )


def _retention_text(reason):
    """One side's retention reason cell; a side without an arrangement leaves it empty."""
    return None if reason is None else RETENTION_REASON_LABELS[reason]


def operation_rows(items, *, resource_codes):
    codes = resource_codes
    for row in items:
        before_start, before_end, before_source, before_gaps = _segment_cells(row["before"])
        after_start, after_end, after_source, after_gaps = _segment_cells(row["after"])
        effort, constraints = row["effort"], row["constraints"]
        yield (
            [
                row["batch_label"],
                row["part_label"],
                row["sequence"],
                row["process_label"],
                row["piece_id"],
                row["quantity"],
                before_start,
                after_start,
                row["start_delta_hours"],
                before_end,
                after_end,
                row["end_delta_hours"],
                *_resources(row, "machine", codes),
                boolean_text(row["machine_changed"]),
                *_resources(row, "operator", codes),
                boolean_text(row["operator_changed"]),
                before_source,
                after_source,
                boolean_text(row["source_changed"]),
                _change_kinds(row["change_kinds"]),
                effort["setup_standard_hours"],
                effort["unit_standard_hours"],
                effort["target_quantity"],
                effort["remaining_quantity"],
                effort["standard_total_hours"],
                "归档工序标准×归档执行目标量",
                EFFORT_STATE_LABELS[effort["state"]],
                boolean_text(constraints["protected_at_admission"]),
                _retention_text(constraints["reference_retention_reason"]),
                _retention_text(constraints["selected_retention_reason"]),
                EXECUTION_STATE_TEXT[constraints["execution_state"]],
                constraints["known_completed_quantity"],
                local_time_text(constraints["first_actual_start"]),
                local_time_text(constraints["confirmed_finish"]),
                before_gaps,
                after_gaps,
            ]
            + runtime_operation_values(row)
            + [
                _ARRANGEMENT_STATE_LABELS[row["before_state"]["status"]],
                _ARRANGEMENT_STATE_LABELS[row["after_state"]["status"]],
                boolean_text(row["status_changed"]),
                issue_text(row["before_state"]["reason"]),
                issue_text(row["after_state"]["reason"]),
                "、".join(_CHANGED_FIELD_LABELS[field] for field in row["changed_fields"]) or None,
                *_resources(row, "supplier", codes),
                boolean_text(row["supplier_changed"]),
            ]
        )


def read_decision_export(
    conn, run_ref, section, *, bind_snapshot, require_scope, filter_section=None, fmt="xlsx", **query
):
    """A cold export read of the snapshot its token names. Once the run is found (else 404), before its read model or
    archive loads, ``require_scope`` (``ReadBinding.require_scope_fields``) rejects another read's token by the fields
    and filters the export fixes: a summary binds no filters, a detail tab its requested filters (a process tab's
    ``known_process_filters``). The snapshot admits the filters, binds the token and takes out what the export writes
    (the detail tabs' comparison and preparation rows, the coverage operations' labels and what the overview,
    recommendation, process, changeover and resource tables measure); those tables are projected after it closes."""
    details = ("batches", "operations", "resources", "resource-days", "preparation", "changeovers", "process")
    detail_section = filter_section or (section if section in details else None)
    filters = {
        key: query.pop(key)
        for key in (
            "batch_ref",
            "resource_ref",
            "change_kind",
            "delivery_filter",
            "color_tier",
            "selected_batch_ref",
            "resource_kind",
            "pressure_filter",
            "grain",
            "pressure_threshold",
            "display_start",
            "display_end",
            "bucket_start",
            "bucket_end",
            "machine_ref",
            "allocation_state",
            "work_scope",
            "event_side",
            "process_candidate_ref",
            "objective",
            "sort",
            "order",
        )
        if key in query
    }
    admitted_query = admit_decision_query(**query)
    if filter_section is not None and (
        filter_section not in details or section == "overview" or section in details and filter_section != section
    ):
        reject("invalid_input", "导出筛选页签与当前明细不一致，请重新导出。", 422)
    if filters and detail_section is None:
        reject("invalid_input", "请指定明细筛选页签后导出筛选结果。", 422)
    if detail_section is not None and detail_section != "process" and admitted_query.selected_candidate_ref is None:
        reject("invalid_input", "明细导出需要指定所选方案。", 422)
    active_filters, admitted_resource = (
        _export_filters(detail_section, filters) if detail_section is not None else (None, None)
    )
    focus_window = (
        check_resource_window_bounds((admitted_query.window.start, admitted_query.window.end), admitted_resource)
        if admitted_resource is not None and admitted_query.window is not None
        else None
    )
    store = CandidateStore(conn)
    with store.snapshot():
        store.run(run_ref)
        scope_filters = (
            None
            if active_filters is None
            else known_process_filters(active_filters)
            if detail_section == "process"
            else snapshot_detail_filters(active_filters)
            if detail_section in ("batches", "operations")
            else active_filters
        )
        require_scope(known_decision_fields("run-decision", run_ref, admitted_query), scope_filters)
        source = DecisionSource(store, run_ref, admitted_query=admitted_query)
        needs_full_official = section in ("overview", "all", "recommendation") or (
            fmt == "xlsx" and section in ("resources", "resource-days")
        )
        if admitted_resource is not None and focus_window is None:
            check_resource_window_bounds(source.window_bounds, admitted_resource)
        if detail_section == "process":
            active_filters = resolve_process_filters(source, active_filters)
        process_filters = (
            (
                active_filters
                if detail_section == "process"
                else resolve_process_filters(source, normalize_process_filters())
            )
            if section in ("process", "all")
            else None
        )
        admitted_detail = None
        admitted_machine = None
        selected_resource = None
        if detail_section in ("batches", "operations"):
            admitted_detail = admit_detail_filters(
                source, detail_section, active_filters, preload_full_official=needs_full_official
            )
        elif admitted_resource is not None:
            selected_resource = admit_resource_target(
                source, admitted_resource, preload_full_official=needs_full_official
            )
        elif detail_section in ("preparation", "changeovers"):
            admitted_machine = admit_preparation_filters(
                source, active_filters, preload_full_official=needs_full_official
            )
        elif needs_full_official:
            source.preload_official()
        bound_filters = (
            None
            if active_filters is None
            else snapshot_detail_filters(active_filters)
            if detail_section in ("batches", "operations")
            else active_filters
        )
        snapshot = bind_snapshot(
            decision_snapshot_scope(source)
            if bound_filters is None
            else decision_snapshot_scope(source, filters=bound_filters),
            source.state(),
        )
        # 推荐导出先整侧读各方的交付，总览或摘要随后要的共同排齐批次交付行取自同一份解码，不先窄读再整行重解。
        if section in ("recommendation", "all"):
            materialize_recommendation_export(source)
        if section in ("overview", "all"):
            materialize_overview(source)
        elif section == "recommendation":
            materialize_summary(source)
        scope_op_refs = set()
        if process_filters is not None:
            saved_process = source.saved_process
            _ = source.batch_labels
            scope_op_refs = {
                ref for scope in saved_process["scopes"].values() for ref in scope["scheduled_operation_refs"]
            }
        details = {}
        # 所选页签筛选里每个所选对象准入时交出的那一行（没选为 None），写「比较范围」附页时取它的名称。
        admitted = {}
        for name in ("batches", "operations"):
            if section not in (name, "all"):
                continue
            if name == detail_section and admitted_detail is not None:
                current_admitted = admitted_detail
                admitted["resource_ref"] = admitted_detail.resource
            else:
                batch = admitted_detail.filters["batch_ref"] if admitted_detail is not None else None
                current_admitted = AdmittedDetailFilters(
                    section=name,
                    filters=MappingProxyType(normalize_filters(name, batch_ref=batch)),
                    resource=None,
                )
            details["export_" + name] = decision_export_items(source, current_admitted)
        machine_ref = filters.get("machine_ref") if detail_section in ("preparation", "changeovers") else None
        preparation_filters = {
            name: active_filters
            if name == detail_section
            else normalize_preparation_filters(name, machine_ref=machine_ref)
            for name in ("preparation", "changeovers")
            if section in (name, "all")
        }
        if "preparation" in preparation_filters:
            details["export_preparation"] = preparation_export_items(source, preparation_filters["preparation"])
        if "changeovers" in preparation_filters:
            source.changeovers.materialize_export(preparation_filters["changeovers"])
        if section in ("resources", "resource-days", "all"):
            source.resources.materialize_windows(["reference", source.selected_ref])
        coverage, coverage_wanted_refs = (
            coverage_operation_refs(source)
            if fmt == "xlsx" and section in ("resources", "resource-days", "all")
            else (None, set())
        )
        all_op_refs = coverage_wanted_refs | scope_op_refs
        if all_op_refs:
            source.operation_labels(all_op_refs)
        # 名称只写进 XLSX 的「比较范围」附页；CSV 与没有筛选页签的导出不读。
        batch_names = (
            _filter_batch_names(source, detail_section, active_filters)
            if fmt == "xlsx" and detail_section is not None
            else None
        )
        filter_resource_refs = {
            row["ref"]
            for row in (
                admitted_detail.resource if admitted_detail is not None else None,
                selected_resource,
                admitted_machine,
            )
            if row is not None
        }
        resource_codes = _resolve_export_resource_codes(
            source,
            details=details,
            include_changeovers="changeovers" in preparation_filters,
            include_resources=section in ("resources", "resource-days", "all"),
            extra_refs=filter_resource_refs,
        )
        source.seal()
    # 单格时段导出的时段在读快照外按已读出的归档日历展开（与资源明细 ``resource_details`` 同一处），先于其余投影核对。
    selected_bounds = None
    if admitted_resource is not None and admitted_resource.bucket_window is not None:
        selected_bounds = selected_bucket_bounds(
            source.resources, selected_resource, admitted_resource.filters["grain"], admitted_resource.bucket_window
        )
    data = (
        decision_overview(source)
        if section in ("overview", "all")
        else (decision_summary(source) if section == "recommendation" else _export_context(source))
    )
    data["export_identities"] = _export_identities(source)
    data["export_resource_codes"] = resource_codes
    if section in ("recommendation", "all"):
        data["export_recommendation"] = recommendation_export_records(source, data)
    if process_filters is not None:
        data["export_process"] = process_export_records(
            source, process_filters, include_all_objectives=section == "all"
        )
    if detail_section == "process":
        # 查看过程候选是过程投影解析出的锚点候选。
        admitted["process_candidate_ref"] = data["export_process"]["projected"]["candidate"]
    data.update(details)
    if "changeovers" in preparation_filters:
        data["export_changeovers"] = preparation_export_items(source, preparation_filters["changeovers"])
    _attach_resource_exports(
        source,
        data,
        section,
        detail_section,
        admitted_resource,
        selected_resource,
        selected_bounds,
        resource_codes=resource_codes,
    )
    if coverage is not None:
        data["export_coverage_operations"] = list(
            coverage_operation_rows(source, coverage, source.operation_labels(coverage_wanted_refs))
        )
    if detail_section in ("resources", "resource-days"):
        admitted["resource_ref"] = selected_resource
    if detail_section in ("preparation", "changeovers"):
        admitted["machine_ref"] = admitted_machine
    data["export_filter_section"] = detail_section
    data["export_filters"] = active_filters
    data["export_filter_names"] = (
        None
        if batch_names is None
        else {
            **{
                key: resource_display(row, resource_codes) if key in ("resource_ref", "machine_ref") else row["label"]
                for key, row in admitted.items()
                if row is not None
            },
            **batch_names,
        }
    )
    return data, snapshot


def _filter_batch_names(source, section, filters):
    """「比较范围」附页筛选条件里所选批次在页面上显示的批次号（``batch_labels``，导出选了批次才读这一次）；资源、设备、
    查看过程候选的名称取准入时交出的那一行。"""
    return {
        key: source.batch_labels[filters[key]]
        for key in ("batch_ref", "selected_batch_ref")
        if key in DECISION_FILTER_FIELD_LABELS[section] and filters[key] is not None
    }


def _collect_segment_resource_refs(segment, refs, kinds=("machine", "operator", "supplier")) -> None:
    if segment is None:
        return
    for kind in kinds:
        for res in occupied_resources(segment, kind):
            refs.add(res["ref"])


def _resolve_export_resource_codes(
    source,
    *,
    details: Dict[str, Any],
    include_changeovers: bool,
    include_resources: bool,
    extra_refs=(),
) -> Dict[str, str]:
    """Resolve readable resource business codes once inside the read snapshot before sealing."""
    refs = set(extra_refs)
    if "export_operations" in details:
        for row in details["export_operations"]:
            _collect_segment_resource_refs(row["before"], refs)
            _collect_segment_resource_refs(row["after"], refs)
    if "export_preparation" in details:
        for row in details["export_preparation"]:
            for side in (row["before"], row["after"]):
                if side["arrangement"] is not None:
                    _collect_segment_resource_refs(side["arrangement"], refs, kinds=("machine", "operator"))
                elif side["machine"] is not None:
                    refs.add(side["machine"]["ref"])
    if include_changeovers:
        refs.update(source.archive_machines)
    if include_resources:
        refs.update(item["ref"] for item in source.resource_catalog)
    return source.resource_business_codes(refs) if refs else {}


def _candidate_display(row: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    if row is None:
        return None, None
    role = row["strategy_role"]
    return row["label"], None if role is None else STRATEGY_ROLE_LABELS[role]


def _export_identities(source) -> Dict[str, Optional[str]]:
    """Readable selected and recommended candidate labels/roles shared by full and single-section exports."""
    by_ref = {row["candidate_ref"]: row for row in source.rows}
    selected_label, selected_role = _candidate_display(source.selected)
    rec_ref = source.basis["selected_candidate_ref"]
    recommended_label, recommended_role = _candidate_display(by_ref[rec_ref] if rec_ref is not None else None)
    return {
        "selected_label": selected_label,
        "selected_role": selected_role,
        "recommended_label": recommended_label,
        "recommended_role": recommended_role,
    }


def _attach_resource_exports(
    source,
    data,
    section,
    detail_section,
    admitted_resource: Optional[AdmittedResourceFilters],
    selected_resource: Optional[Dict[str, Any]],
    selected_bounds,
    *,
    resource_codes: Dict[str, str],
):
    if admitted_resource is not None:
        if section in ("resources", "all"):
            resource_filters = (
                admitted_resource.filters
                if detail_section == "resources"
                else {
                    **admitted_resource.filters,
                    "section": "resources",
                    "bucket_start": None,
                    "bucket_end": None,
                    "pressure_filter": "all",
                    "sort": "after_peak_utilization",
                    "order": "desc",
                }
            )
            doc = resource_export_document(
                source,
                resource_filters,
                selected_resource=selected_resource,
                display_window=admitted_resource.display_window,
            )
            doc["resource_codes"] = resource_codes
            data["export_resources"] = [doc]
        if detail_section == "resource-days" and section in ("resource-days", "all"):
            day_doc = resource_export_document(
                source,
                admitted_resource.filters,
                selected_resource=selected_resource,
                selected_bounds=selected_bounds,
                display_window=admitted_resource.display_window,
            )
            day_doc["resource_codes"] = resource_codes
            data["export_resource_days"] = day_doc
    elif section in ("resources", "all"):
        docs = []
        for kind in ("machine", "operator"):
            doc = resource_export_document(
                source,
                admit_resource_filters("resources", resource_kind=kind).filters,
            )
            doc["resource_codes"] = resource_codes
            docs.append(doc)
        data["export_resources"] = docs


def _export_filters(section, filters) -> Tuple[Dict[str, Any], Optional[AdmittedResourceFilters]]:
    # 每个页签收的筛选条件就是「比较范围」附页逐项写出的那些（DECISION_FILTER_FIELD_LABELS）。
    if filters.keys() - DECISION_FILTER_FIELD_LABELS[section].keys():
        reject("invalid_input", "导出条件不适用于当前页签，请重新导出。", 422)
    if section in ("preparation", "changeovers"):
        return normalize_preparation_filters(section, **filters), None
    if section == "process":
        return normalize_process_filters(**filters), None
    if section in ("resources", "resource-days"):
        admitted = admit_resource_filters(section, **filters)
        return admitted.filters, admitted
    return normalize_filters(section, **filters), None


def _export_context(source):
    return {
        "scope": source.scope,
        "baseline": source.baseline,
        "metric_definitions": metric_definitions(),
    }


def write_run_decision_export(data, snapshot, fmt, section="overview"):
    if fmt == "csv" and section in ("recommendation", "process"):
        csv_table = recommendation_csv(data, snapshot) if section == "recommendation" else process_csv(data, snapshot)
        return FileDownload("排产方案对比.csv", "text/csv; charset=utf-8", csv_bytes(*csv_table), len(csv_table[1]))
    tables = {}
    resource_codes = data["export_resource_codes"]
    if section in ("overview", "all"):
        tables["方案总览"] = (HEADERS, list(overview_rows(data)))
    if section in ("batches", "all"):
        tables[DETAIL_TITLES["batches"]] = (
            BATCH_HEADERS,
            list(batch_rows(data["export_batches"], baseline_available=data["baseline"]["state"] == "available")),
        )
    if section in ("operations", "all"):
        tables[DETAIL_TITLES["operations"]] = (
            OPERATION_HEADERS,
            list(operation_rows(data["export_operations"], resource_codes=resource_codes)),
        )
    if section in ("resources", "all"):
        tables[DETAIL_TITLES["resources"]] = (RESOURCE_HEADERS, list(resource_rows(data["export_resources"])))
    if section == "resource-days" or section == "all" and "export_resource_days" in data:
        period_document = data["export_resource_days"]
        tables[PERIOD_TITLES[period_document["filters"]["grain"]]] = (
            RESOURCE_DAY_HEADERS,
            list(resource_day_rows(period_document)),
        )
        if fmt == "xlsx":
            tables["资源冲突"] = (RESOURCE_CONFLICT_HEADERS, list(resource_conflict_rows(data["export_resource_days"])))
    if fmt == "xlsx" and section in ("resources", "resource-days", "all"):
        tables["覆盖工序"] = (COVERAGE_OPERATION_HEADERS, data["export_coverage_operations"])
    if section in ("preparation", "all"):
        tables[DETAIL_TITLES["preparation"]] = (
            PREPARATION_HEADERS,
            list(preparation_rows(data["export_preparation"], resource_codes=resource_codes)),
        )
    if section in ("changeovers", "all"):
        tables[DETAIL_TITLES["changeovers"]] = (
            CHANGEOVER_HEADERS,
            list(changeover_rows(data["export_changeovers"], resource_codes=resource_codes)),
        )
    if section in ("recommendation", "all"):
        tables.update(recommendation_export_tables(data, snapshot))
    if section in ("process", "all"):
        tables.update(process_export_tables(data, snapshot))
    if fmt == "csv":
        headers, rows = next(iter(tables.values()))
        if section in _SINGLE_DETAIL_SECTIONS:
            identities = data["export_identities"]
            prefix = [data["baseline"]["label"], identities["selected_label"], identities["recommended_label"]]
            headers = _SINGLE_DETAIL_CSV_IDENTITY_HEADERS + headers
            rows = [prefix + row for row in rows]
        content = csv_bytes(headers, rows)
    else:
        content = _xlsx(data, snapshot, tables)
    mime = (
        "text/csv; charset=utf-8"
        if fmt == "csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileDownload("排产方案对比." + fmt, mime, content, sum(len(rows) for _, rows in tables.values()))


def csv_bytes(headers, rows):
    with SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b") as buffer:
        text = codecs.getwriter("utf-8-sig")(buffer)
        writer = csv.writer(text, lineterminator="\r\n")
        writer.writerow(headers)
        for row in rows:
            writer.writerow([csv_cell(value) for value in row])
        text.flush()
        buffer.seek(0)
        return buffer.read()


def append_sheet_row(
    sheet,
    row,
    *,
    headers: Optional[Sequence[str]] = None,
    row_number: Optional[int] = None,
):
    from openpyxl.cell import WriteOnlyCell

    cells = []
    for column, value in enumerate(row):
        if headers is not None and row_number is not None:
            if has_invalid_xlsx_text(value):
                reject(
                    "export_format_limit",
                    f"XLSX 第{row_number}行的“{headers[column]}”含超出单元格格式限制的文字，请选择 CSV 导出。",
                    422,
                )
        else:
            validate_xlsx_cell(value)
        cell = WriteOnlyCell(sheet, value=value)
        mark_xlsx_text_cell(cell, value)
        cells.append(cell)
    sheet.append(cells)


def _xlsx(data, snapshot, tables):
    import openpyxl

    wb = openpyxl.Workbook(write_only=True)
    try:
        for title, (headers, rows) in tables.items():
            sheet = wb.create_sheet(title)
            configure_export_sheet(sheet, [24] * len(headers), freeze="D2")
            append_sheet_row(sheet, headers)
            for row in rows:
                append_sheet_row(sheet, row)
        sheet = wb.create_sheet("指标计算方式")
        append_sheet_row(sheet, DEFINITION_HEADERS)
        for row in definition_rows(data):
            append_sheet_row(sheet, row)
        sheet = wb.create_sheet("比较范围")
        for row in scope_rows(data, snapshot):
            append_sheet_row(sheet, row)
        for ws in wb.worksheets:
            preserve_carriage_returns(ws)
        return save_workbook_bytes(wb)
    finally:
        close_write_only_sheets(wb.worksheets)
        wb.close()
