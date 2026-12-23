"""Dashboard analysis projected from an already captured source snapshot."""

from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import page
from core.services.material.stage_availability import MaterialReadiness
from core.services.workbench.facts.resource_pressure import pressure_summary
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION
from core.services.workbench.facts.resource_summary import resource_summary
from core.shared.local_datetime import row_interval
from core.shared.strict_json import clone_json

from .calendar_capture import project_resource_days_narrow
from .compact_rows import (
    task_actual_dicts,
    task_downtime_dicts,
    task_to_analysis_dto,
)
from .downtime import build_downtime_observation
from .execution import project_actual_operation
from .material_views import project_batch_material_view
from .projection import project_material_source, project_pending_material_items

if TYPE_CHECKING:
    from .chassis import DashboardPlanChassis


def _pending_view(rows):
    return {
        "state": "available",
        "count": len(rows),
        "known_count": len(rows),
        "items": [],
        "issues": [],
        "basis": "unplanned_unreported_batches",
    }


def _pending(facts):
    """待排批次（``DashboardFacts.pending_batches``）：不在当前正式计划的在用底盘里（含整批待料）、也没有报工的活跃批次；
    已结案的批次必有报工。"""
    rows = facts.pending_batches()
    return _pending_view(rows), rows


def _project_task_rows(refs, source_tasks, source_rows, *, selected_refs=None, slice_range=None):
    tasks = source_tasks if slice_range is None else source_tasks[slice_range[0] : slice_range[1]]
    raw_rows = source_rows if slice_range is None else source_rows[slice_range[0] : slice_range[1]]
    result = []
    for task, raw in zip(tasks, raw_rows):
        if selected_refs is not None and task["task_ref"] not in selected_refs:
            continue
        start_dt, end_dt = row_interval(raw)
        result.append(
            {
                **task,
                "batch_ref": refs[task["batch_id"]],
                "machine_label": raw["machine_label"],
                "operator_label": raw["operator_label"],
                "source": raw["source"],
                "span_hours": (end_dt - start_dt).total_seconds() / 3600,
            }
        )
    return result


def _tasks(facts, *, selected_refs=None, slice_range=None, planned=False):
    refs = facts.raw["analysis_batch_refs"]
    source_tasks = facts.planned_tasks if planned else facts.tasks
    source_rows = facts.planned_task_rows if planned else facts.task_rows
    return _project_task_rows(refs, source_tasks, source_rows, selected_refs=selected_refs, slice_range=slice_range)


def project_resources(facts, scope):
    """资源行、设备与人员分组摘要，以及由两组摘要相加的头条；身份缺口只在分组摘要里按资源类型计一次。资源行不带逐日格，
    逐日明细只测所请求那一页的日子（``ResourcePressureMetrics.resource_days``）。"""
    metrics = facts.pressure_metrics
    result = [
        {
            "resource_ref": resource["ref"],
            "label": resource["label"],
            "kind": resource["kind"],
            **values,
            "days": [],
            "task_refs": [],
            "issues": values["window_metrics"]["issues"],
        }
        for resource, values in metrics.resource_values()
    ]
    windows = [row["window_metrics"] for row in result]
    identity_issues = metrics.identity_issues
    summaries = {
        kind: resource_summary(
            windows,
            kind=kind,
            identity_issues=identity_issues,
            work_available=True,
        )
        for kind in ("machine", "operator")
    }
    common = {
        "metric_version": RESOURCE_METRIC_VERSION,
        "source": "current_transaction_snapshot",
        "start": scope["range_start"],
        "end": scope["range_end"],
        "time_basis": "factory_local",
        "calendar_state": facts.pressure["calendar_state"],
        "cohort_basis": "current_official_plan",
        "cohort": metrics.cohort,
        **summaries,
    }
    pressure = pressure_summary(
        summaries.values(),
        zero_capacity_resources=sum(window["available_hours"] == 0 for window in windows),
        work_available=True,
    )
    return result, common, pressure


def _downtime_record(raw, ref, machine_ref, machine_label, start, end, recorded_at):
    return {
        "downtime_ref": ref,
        "machine_ref": machine_ref,
        "machine_label": machine_label,
        "start": start,
        "end": end,
        "reason_code": raw["reason_code"],
        "reason": raw["reason_detail"],
        "recorded_at": recorded_at,
        "recorded_at_basis": "local_time",
    }


def _downtime_overlaps(sources, tasks):
    by_ref = {row["task_ref"]: row for row in tasks}
    overlaps = []
    for source in sources:
        task = by_ref[source["task_ref"]]
        overlaps.append(
            {
                "task_ref": task["task_ref"],
                "batch_ref": task["batch_ref"],
                "batch_id": task["batch_id"],
                "process_label": task["process_label"],
                "source": source,
            }
        )
    return overlaps


def _downtime_page_records(downtime_page, analysis_machines, recorded_time_fn):
    """Project only the current page's active downtime rows of the plan's machines."""
    if not downtime_page:
        return []
    records = []
    for raw in downtime_page:
        machine_ref, machine_label = analysis_machines[raw["machine_id"]]
        low, high = row_interval(raw)
        records.append(
            _downtime_record(
                raw,
                raw["ref"],
                machine_ref,
                machine_label,
                low.isoformat(),
                high.isoformat(),
                recorded_time_fn(raw),
            )
        )
    return records


def _section_issues(section, pressure_issues):
    """每个分区只带自己读取来源的说明：概览、资源压力与逐日明细带班表来源说明。"""
    if section in ("overview", "pressure", "resource_days"):
        return pressure_issues
    return []


def _project_execution_slice(selected_execution, tasks):
    by_ref = {row["task_ref"]: row for row in tasks}
    # The task already carries identity, label and planned times. Analysis links
    # execution by task_ref; list/detail retain the complete evidence source.
    duplicate_task_fields = {"kind", "plan_ref", "operation_ref", "batch_id", "planned_start", "planned_end"}
    return [
        {
            "source": {key: value for key, value in row["source"].items() if key not in duplicate_task_fields},
            "batch_ref": by_ref[row["source"]["task_ref"]]["batch_ref"],
        }
        for row in selected_execution
    ]


def _project_pending_material_slice(pending_batches, narrow: Mapping[str, Any], as_of):
    if not pending_batches:
        return []
    day = as_of.date().isoformat()
    availability = MaterialReadiness(
        requirements=narrow["BatchMaterials"],
        day_arrival_totals=narrow["day_arrival_totals"],
    )
    by_material = {row["material_id"]: row for row in narrow["Materials"]}
    items = []
    for batch in pending_batches:
        diagnosis = availability.readiness_diagnostics(batch, day)
        status, requirements = project_batch_material_view(batch, availability, by_material, diagnosis)
        source = project_material_source(batch, status, requirements, availability, diagnosis)
        items.append({**source, "part_label": batch["part_name"]})
    return items


def project_dashboard_analysis(facts, *, query):
    pending, pending_batches = _pending(facts)
    section = query.section
    if facts.plan_state != "loaded":
        resources, overlaps, deliveries, execution_rows = [], [], [], []
        downtime_count = overlap_count = execution_count = 0
        # 没有正式计划时待排齐套明细照常读取，其余分区都说明计划为什么读不到。
        result = {
            "plan": None,
            "state": facts.plan_state,
            "time_scope": None,
            "tasks": [],
            "resources": [],
            "downtimes": [],
            "overlaps": [],
            "deliveries": [],
            "execution": [],
            "pending": pending,
            "pressure": pressure_summary((), zero_capacity_resources=0, work_available=False),
            "resource_common": None,
            "issues": [] if section == "material" else facts.plan_issues,
        }
    else:
        scope = facts.pressure["time_scope"]
        resources, resource_common, pressure = project_resources(facts, scope)
        downtime_count = facts.downtime_total
        if section == "downtime":
            observations, _state = facts.observations("downtime")
            overlaps = [item["source"] for item in observations if item["source"]["known_overlap_hours"]]
            overlap_count = len(overlaps)
        else:
            overlaps = []
            overlap_count = facts.downtime_overlap_count()
        deliveries = facts.delivery["items"]
        # 只有执行明细分区逐行构造报工观察，取一次、计数和分页切片共用；其余分区只按同一资格口径取条数。
        if section == "actual":
            execution_rows = facts.observations("actual")[0]
            execution_count = len(execution_rows)
        else:
            execution_rows, execution_count = [], facts.execution_count()
        result = {
            "plan": facts.plan,
            "state": "available",
            "time_scope": scope,
            "tasks": [],
            "resources": [],
            "downtimes": [],
            "overlaps": [],
            "deliveries": [],
            "execution": [],
            "pending": pending,
            "pressure": pressure,
            "resource_common": resource_common,
            "issues": _section_issues(section, facts.pressure["issues"]),
        }
    totals = {
        "tasks": len(facts.tasks) if facts.plan_state == "loaded" else 0,
        "resources": len(resources),
        "downtimes": downtime_count,
        "overlaps": overlap_count,
        "deliveries": len(deliveries),
        "execution": execution_count,
        "pending": pending["known_count"],
        "resource_days": 0,
    }
    if section == "resource_days":
        resource = next((row for row in resources if row["resource_ref"] == query.resource_ref), None)
        if resource is None:
            raise WorkbenchCommandRejected(
                "entity_not_found", "所选资源不在当前正式计划范围内，请刷新后重新选择。", 404
            )
        total = totals["resource_days"] = facts.pressure_metrics.day_count
    elif section == "downtime":
        total = max(totals["overlaps"], totals["downtimes"])
    else:
        total = (
            0
            if section == "overview"
            else totals[
                {
                    "delivery": "deliveries",
                    "timeline": "tasks",
                    "actual": "execution",
                    "material": "pending",
                    "pressure": "resources",
                }[section]
            ]
        )
    number = query.number
    if query.locate_batch_ref is not None:
        # 定位到该批第一道设备工序所在页；整批待料、纯外协这类计划内批次没有设备工序，照常返回所请求的页并说明没能定位。
        refs = facts.raw["analysis_batch_refs"] if facts.plan_state == "loaded" else {}
        index = (
            next(
                (
                    index
                    for index, (task, raw) in enumerate(zip(facts.tasks, facts.task_rows))
                    if refs[task["batch_id"]] == query.locate_batch_ref
                    and raw["source"] == "internal"
                    and task["machine_ref"]
                ),
                None,
            )
            if facts.plan_state == "loaded"
            else None
        )
        if index is not None:
            number = index // query.size + 1
        elif not any(row["batch_ref"] == query.locate_batch_ref for row in deliveries):
            raise WorkbenchCommandRejected(
                "entity_not_found", "所选批次不在当前正式计划范围内，请刷新后重新选择。", 404
            )
        result["located_batch"] = index is not None
    _, pagination = page(range(total), number, query.size, [])
    low, high = (number - 1) * query.size, number * query.size
    if section == "delivery":
        result["deliveries"] = deliveries[low:high]
    elif section == "timeline" and facts.plan_state == "loaded":
        result["tasks"] = _tasks(facts, slice_range=(low, high))
        batches = {task["batch_ref"] for task in result["tasks"]}
        result["deliveries"] = [row for row in deliveries if row["batch_ref"] in batches]
    elif section == "actual" and facts.plan_state == "loaded":
        selected_execution = execution_rows[low:high]
        task_refs = {row["source"]["task_ref"] for row in selected_execution}
        result["tasks"] = _tasks(facts, selected_refs=task_refs, planned=True)
        result["execution"] = _project_execution_slice(selected_execution, result["tasks"])
    elif section == "downtime" and facts.plan_state == "loaded":
        selected_overlaps = overlaps[low:high]
        task_refs = {source["task_ref"] for source in selected_overlaps}
        result["tasks"] = _tasks(facts, selected_refs=task_refs)
        result["overlaps"] = _downtime_overlaps(selected_overlaps, result["tasks"])
        result["downtimes"] = _downtime_page_records(
            facts.downtime_page, facts.analysis_machines, facts.recorded_downtime_time
        )
        batches = {task["batch_ref"] for task in result["tasks"]}
        result["deliveries"] = [row for row in deliveries if row["batch_ref"] in batches]
    elif section == "material":
        result["pending"] = {**pending, "items": project_pending_material_items(facts, pending_batches[low:high])}
    elif section == "pressure":
        result["resources"] = resources[low:high]
    elif section == "resource_days":
        result["resources"] = [
            {
                **resource,
                "days": facts.pressure_metrics.resource_days(resource["kind"], resource["resource_ref"], low, high),
            }
        ]
    result["pagination"] = {key: pagination[key] for key in ("number", "size", "total", "pages")}
    result["pagination"].update(section=section, totals=totals)
    result.update(as_of=facts.now.isoformat(timespec="seconds"), basis="current_official_plan_and_readiness_sources")
    return result


def project_dashboard_analysis_from_chassis(
    chassis: "DashboardPlanChassis",
    *,
    query,
    as_of,
    narrow: Optional[Any] = None,
) -> Dict[str, Any]:
    """Project one analysis section directly from a shared ``DashboardPlanChassis`` plus optional page-narrow facts."""
    pending_batches = chassis.pending_batches
    pending = _pending_view(pending_batches)
    section = query.section
    if chassis.plan_state != "loaded":
        resources = []
        deliveries = []
        downtime_count = overlap_count = execution_count = 0
        result: Dict[str, Any] = {
            "plan": None,
            "state": chassis.plan_state,
            "time_scope": None,
            "tasks": [],
            "resources": [],
            "downtimes": [],
            "overlaps": [],
            "deliveries": [],
            "execution": [],
            "pending": pending,
            "pressure": clone_json(chassis.pressure),
            "resource_common": None,
            "issues": [] if section == "material" else clone_json(list(chassis.plan_issues)),
        }
    else:
        resources = chassis.resources
        downtime_count = chassis.downtime_total
        overlap_count = chassis.downtime_overlap_count
        deliveries = chassis.delivery_items
        execution_count = chassis.planned_basis_count
        result = {
            "plan": clone_json(chassis.plan),
            "state": "available",
            "time_scope": clone_json(chassis.time_scope),
            "tasks": [],
            "resources": [],
            "downtimes": [],
            "overlaps": [],
            "deliveries": [],
            "execution": [],
            "pending": pending,
            "pressure": clone_json(chassis.pressure),
            "resource_common": clone_json(chassis.resource_common),
            "issues": clone_json(_section_issues(section, chassis.pressure_issues)),
        }
    totals = {
        "tasks": len(chassis.tasks) if chassis.plan_state == "loaded" else 0,
        "resources": len(resources),
        "downtimes": downtime_count,
        "overlaps": overlap_count,
        "deliveries": len(deliveries),
        "execution": execution_count,
        "pending": pending["known_count"],
        "resource_days": 0,
    }
    resource = None
    if section == "resource_days":
        resource = chassis.resource_by_ref.get(query.resource_ref)
        if resource is None:
            raise WorkbenchCommandRejected(
                "entity_not_found", "所选资源不在当前正式计划范围内，请刷新后重新选择。", 404
            )
        total = totals["resource_days"] = chassis.resource_day_count
    elif section == "downtime":
        total = max(totals["overlaps"], totals["downtimes"])
    else:
        total = (
            0
            if section == "overview"
            else totals[
                {
                    "delivery": "deliveries",
                    "timeline": "tasks",
                    "actual": "execution",
                    "material": "pending",
                    "pressure": "resources",
                }[section]
            ]
        )
    number = query.number
    if query.locate_batch_ref is not None:
        index = (
            chassis.first_machine_task_index_by_batch_ref.get(query.locate_batch_ref)
            if chassis.plan_state == "loaded"
            else None
        )
        if index is not None:
            number = index // query.size + 1
        elif query.locate_batch_ref not in chassis.plan_batch_refs:
            raise WorkbenchCommandRejected(
                "entity_not_found", "所选批次不在当前正式计划范围内，请刷新后重新选择。", 404
            )
        result["located_batch"] = index is not None
    _, pagination = page(range(total), number, query.size, [])
    low, high = (number - 1) * query.size, number * query.size
    if section == "delivery":
        result["deliveries"] = [clone_json(row) for row in deliveries[low:high]]
    elif section == "timeline" and chassis.plan_state == "loaded":
        plan_ref = chassis.item_plan_ref
        assert plan_ref is not None
        result["tasks"] = [
            task_to_analysis_dto(task, plan_ref=plan_ref, batch_ref=chassis.analysis_batch_refs[task.batch_id])
            for task in chassis.tasks[low:high]
        ]
        batches = {task["batch_ref"] for task in result["tasks"]}
        result["deliveries"] = [clone_json(row) for row in deliveries if row["batch_ref"] in batches]
    elif section == "actual" and chassis.plan_state == "loaded":
        page_tasks = chassis.planned_tasks[low:high]
        if page_tasks:
            plan_ref = chassis.item_plan_ref
            assert plan_ref is not None
            selected_execution = [
                project_actual_operation(narrow, as_of, *task_actual_dicts(task, plan_ref))[0] for task in page_tasks
            ]
            result["tasks"] = [
                task_to_analysis_dto(task, plan_ref=plan_ref, batch_ref=chassis.analysis_batch_refs[task.batch_id])
                for task in page_tasks
            ]
            result["execution"] = _project_execution_slice(selected_execution, result["tasks"])
    elif section == "downtime" and chassis.plan_state == "loaded":
        selected_indices = chassis.downtime_overlap_indices[low:high]
        if selected_indices and chassis.downtime_hits is not None:
            plan_ref = chassis.item_plan_ref
            assert plan_ref is not None
            hits = chassis.downtime_hits
            selected_tasks = [hits.tasks[idx] for idx in selected_indices]
            selected_overlaps = [
                build_downtime_observation(
                    *task_downtime_dicts(task, plan_ref),
                    chassis.machine_by_id,
                    chassis.machine_downtimes,
                    hits.response.task_hits,
                    hits.response.task_overlaps[idx],
                    chassis.machine_downtime_revisions,
                    chassis.recorded_downtime_time,
                )[0]["source"]
                for idx, task in zip(selected_indices, selected_tasks)
            ]
            result["tasks"] = [
                task_to_analysis_dto(task, plan_ref=plan_ref, batch_ref=chassis.analysis_batch_refs[task.batch_id])
                for task in selected_tasks
            ]
            result["overlaps"] = _downtime_overlaps(selected_overlaps, result["tasks"])
            batches = {task["batch_ref"] for task in result["tasks"]}
            result["deliveries"] = [clone_json(row) for row in deliveries if row["batch_ref"] in batches]
        assert narrow is not None
        result["downtimes"] = _downtime_page_records(narrow, chassis.analysis_machines, chassis.recorded_downtime_time)
    elif section == "material":
        assert narrow is not None
        result["pending"] = {
            **pending,
            "items": _project_pending_material_slice(pending_batches[low:high], narrow, as_of),
        }
    elif section == "pressure":
        result["resources"] = [clone_json(row) for row in resources[low:high]]
    elif section == "resource_days":
        assert resource is not None and narrow is not None
        result["resources"] = [
            {
                **clone_json(resource),
                "days": project_resource_days_narrow(narrow),
            }
        ]
    result["pagination"] = {key: pagination[key] for key in ("number", "size", "total", "pages")}
    result["pagination"].update(section=section, totals=totals)
    result.update(as_of=as_of.isoformat(timespec="seconds"), basis="current_official_plan_and_readiness_sources")
    return result
