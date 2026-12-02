"""Dashboard analysis projected from an already captured source snapshot."""

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import page
from core.services.capacity.plan_calendar_intervals import wire
from core.services.workbench.facts.resource_pressure import pressure_summary
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION, resource_summary
from core.shared.local_datetime import row_interval

from .downtime import downtime_overlap_count, recorded_time
from .projection import project_pending_material_items


def _pending(facts):
    """待排批次：没有排入当前正式计划（含待料）、也没有报工的批次；已结案的批次必有报工。"""
    rows = facts.pending_batches()
    return {"state": "available", "count": len(rows), "known_count": len(rows), "items": [], "issues": [],
            "basis": "unplanned_unreported_batches"}, rows


def _tasks(facts, *, selected_refs=None, slice_range=None, planned=False):
    refs = facts.raw["analysis_batch_refs"]
    source_tasks = facts.planned_tasks if planned else facts.tasks
    source_rows = facts.planned_task_rows if planned else facts.task_rows
    tasks = source_tasks if slice_range is None else source_tasks[slice_range[0]:slice_range[1]]
    raw_rows = source_rows if slice_range is None else source_rows[slice_range[0]:slice_range[1]]
    result = []
    for task, raw in zip(tasks, raw_rows):
        if selected_refs is not None and task["task_ref"] not in selected_refs:
            continue
        start_dt, end_dt = row_interval(raw)
        result.append({**task, "batch_ref": refs[task["batch_id"]],
                       "machine_label": raw["machine_name"], "operator_label": raw["operator_name"],
                       "source": raw["source"],
                       "span_hours": (end_dt - start_dt).total_seconds() / 3600})
    return result


def _resources(facts, scope, query):
    """资源行、设备与人员分组摘要，以及由两组摘要相加的头条；身份缺口只在分组摘要里按资源类型计一次。"""
    metrics = facts.pressure_metrics
    work_available = metrics.work_available
    result = [{"resource_ref": resource["ref"], "label": resource["label"], "kind": resource["kind"],
               **values, "task_refs": [], "issues": values["window_metrics"]["issues"]}
              for resource, values in metrics.resource_values(query.resource_ref)]
    windows = [row["window_metrics"] for row in result]
    identity_issues = metrics.identity_issues
    summaries = {}
    for kind in ("machine", "operator"):
        summary = resource_summary(
            windows,
            kind=kind,
            identity_issues=identity_issues,
            work_available=work_available,
        )
        if not work_available:
            summary["available_hours"] = summary["known_available_hours"] = summary["denominator_hours"] = None
            summary["issues"] = list(facts.pressure["issues"])
        summaries[kind] = summary
    common = {"metric_version": RESOURCE_METRIC_VERSION, "source": "current_transaction_snapshot",
              "start": scope["range_start"], "end": scope["range_end"], "time_basis": "factory_local",
              "calendar_state": facts.pressure["calendar_state"],
              "cohort_basis": "current_official_plan", "cohort": metrics.cohort,
              **summaries}
    pressure = pressure_summary(summaries.values(),
                                zero_capacity_resources=sum(window["available_hours"] == 0 for window in windows),
                                work_available=work_available)
    return result, common, pressure


def _downtime_record(raw, ref, machine_ref, machine_label, start, end, recorded_at):
    return {"downtime_ref": ref, "machine_ref": machine_ref, "machine_label": machine_label,
            "start": start, "end": end, "reason_code": raw["reason_code"], "reason": raw["reason_detail"],
            "recorded_at": recorded_at, "recorded_at_basis": "local_time"}


def _downtime_overlaps(sources, tasks):
    by_ref = {row["task_ref"]: row for row in tasks}
    overlaps = []
    for source in sources:
        task = by_ref[source["task_ref"]]
        overlaps.append({"task_ref": task["task_ref"], "batch_ref": task["batch_ref"], "batch_id": task["batch_id"],
                         "process_label": task["process_label"], "source": source})
    return overlaps


def _downtime_page_records(facts):
    """Project only the current page's active downtime rows of the plan's machines."""
    if not facts.downtime_page:
        return []
    analysis_machines = facts.analysis_machines
    index = facts.downtime_index()
    records = []
    for raw in facts.downtime_page:
        machine_ref, machine_label = analysis_machines[raw["machine_id"]]
        low, high = row_interval(raw)
        records.append(
            _downtime_record(
                raw,
                raw["ref"],
                machine_ref,
                machine_label,
                wire(low),
                wire(high),
                recorded_time(index, raw),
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
    return [{"source": {key: value for key, value in row["source"].items() if key not in duplicate_task_fields},
             "batch_ref": by_ref[row["source"]["task_ref"]]["batch_ref"]} for row in selected_execution]


def project_dashboard_analysis(facts, *, query):
    pending, pending_batches = _pending(facts)
    section = query.section
    if facts.plan_state != "loaded":
        resources, overlaps, deliveries, execution_rows = [], [], [], []
        downtime_count = overlap_count = execution_count = 0
        # 没有正式计划时待排齐套明细照常读取，其余分区都说明计划为什么读不到。
        result = {"plan": None, "state": facts.plan_state, "time_scope": None, "tasks": [], "resources": [],
                  "downtimes": [], "overlaps": [], "deliveries": [], "execution": [], "pending": pending,
                  "pressure": pressure_summary((), zero_capacity_resources=0, work_available=False),
                  "resource_common": None,
                  "issues": [] if section == "material" else facts.plan_issues}
    else:
        scope = facts.pressure["time_scope"]
        resources, resource_common, pressure = _resources(facts, scope, query)
        downtime_count = facts.downtime_total
        if section == "downtime":
            observations, _state = facts.observations("downtime")
            overlaps = [item["source"] for item in observations if item["source"]["known_overlap_hours"]]
            overlap_count = len(overlaps)
        else:
            overlaps = []
            overlap_count = downtime_overlap_count(facts)
        deliveries = facts.delivery["items"]
        # 只有执行明细分区逐行构造报工观察，取一次、计数和分页切片共用；其余分区只按同一资格口径取条数。
        if section == "actual":
            execution_rows = facts.observations("actual")[0]
            execution_count = len(execution_rows)
        else:
            execution_rows, execution_count = [], facts.execution_count()
        result = {"plan": facts.plan, "state": "available", "time_scope": scope, "tasks": [], "resources": [],
                  "downtimes": [], "overlaps": [], "deliveries": [], "execution": [], "pending": pending,
                  "pressure": pressure, "resource_common": resource_common,
                  "issues": _section_issues(section, facts.pressure["issues"])}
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
            raise WorkbenchCommandRejected("entity_not_found", "所选资源不在当前正式计划范围内，请刷新后重新选择。", 404)
        total = totals["resource_days"] = len(resource["days"])
    elif section == "downtime":
        total = max(totals["overlaps"], totals["downtimes"])
    else:
        total = 0 if section == "overview" else totals[{"delivery": "deliveries", "timeline": "tasks", "actual": "execution",
                                                     "material": "pending", "pressure": "resources"}[section]]
    number = query.number
    if query.locate_batch_ref is not None:
        # 定位到该批第一道设备工序所在页；整批待料、纯外协这类计划内批次没有设备工序，照常返回所请求的页并说明没能定位。
        refs = facts.raw["analysis_batch_refs"] if facts.plan_state == "loaded" else {}
        index = next((index for index, (task, raw) in enumerate(zip(facts.tasks, facts.task_rows))
                      if refs[task["batch_id"]] == query.locate_batch_ref
                      and raw["source"] == "internal" and task["machine_ref"]), None) if facts.plan_state == "loaded" else None
        if index is not None:
            number = index // query.size + 1
        elif not any(row["batch_ref"] == query.locate_batch_ref for row in deliveries):
            raise WorkbenchCommandRejected("entity_not_found", "所选批次不在当前正式计划范围内，请刷新后重新选择。", 404)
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
        result["downtimes"] = _downtime_page_records(facts)
        batches = {task["batch_ref"] for task in result["tasks"]}
        result["deliveries"] = [row for row in deliveries if row["batch_ref"] in batches]
    elif section == "material":
        result["pending"] = {**pending, "items": project_pending_material_items(facts, pending_batches[low:high])}
    elif section == "pressure":
        result["resources"] = resources[low:high]
    elif section == "resource_days":
        result["resources"] = [{**resource, "days": resource["days"][low:high]}]
    result["pagination"] = {key: pagination[key] for key in ("number", "size", "total", "pages")}
    result["pagination"].update(section=section, totals=totals)
    result.update(as_of=facts.now.isoformat(timespec="seconds"), basis="current_official_plan_and_readiness_sources")
    return result
