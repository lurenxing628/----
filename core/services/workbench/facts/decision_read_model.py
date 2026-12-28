"""Pure immutable decision projections from the caller's prepared archive rows."""

from copy import deepcopy
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple, overload

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_preflight import preflight_window
from core.models.workbench_run_receipt import PersistedReceipt
from core.shared.local_datetime import datetime_to_us

from .archived_calendar import CALENDAR_TABLES, ArchivedCalendar, captured_calendar_tables
from .candidate_delivery import captured_actual_operation_refs, closed_out_delivery
from .candidate_projection import candidate_summary, check_disposition_scope
from .candidate_tasks import project_candidate_bundle_tasks
from .changeovers import (
    SideOccupancy,
    background_entries_outside,
    encode_actual_background,
    encode_side_occupancy,
    internal_actual_occupancies,
    valid_reported_operation_refs,
)
from .completion_scope import project_completion_summary
from .decision_baseline import read_decision_baseline
from .decision_delivery import admit_decision_delivery, admit_official_delivery, admit_unbased_decision_delivery
from .decision_metrics import admission_deferred_refs, candidate_metrics, project_official_core_metrics
from .decision_preparation import (
    admission_operation_standards,
    admission_standard_efforts,
    preparation_summary_work_items,
    project_decision_preparation_rows,
)
from .decision_read_models import (
    ARRANGEMENT_COLUMNS,
    BATCH_MEMBERS,
    OPERATION_MEMBERS,
    Memberships,
    by_operation,
    expand_resource_tasks,
)
from .decision_side_tables import (
    build_operation_catalog_rows,
    build_side_batch_rows,
    build_side_operation_rows,
    precompute_default_resource_cohorts,
)
from .delay_diagnosis import DelayDiagnosisRequest
from .delay_diagnosis_copy import build_non_kernel_diagnosis
from .delay_diagnosis_sources import (
    closed_out_actual_candidates,
    project_archived_calendar_delivery_and_diagnosis,
    register_run_candidate_delay,
    register_run_official_delay,
    run_delivery_and_diagnosis_frame,
)
from .delivery_projection import DeliveryRequest
from .gantt_graph import frozen_process_relations
from .preflight_dependencies import material_deferred_reasons
from .preparation_projection import preparation_summary
from .resource_intervals import KINDS, resource_cohort
from .run_history_projection import scope_summary
from .run_impacts import RunImpactAdmission

#: 这些字段在各层的子树都不含成员字段（受理输入原样保存；交付行、覆盖里的交付汇总、资源视图与上下文资源
#: 只有单个编号、计数与标签），编码时原样引用、不逐层复制；编码结果只序列化落库，不再改写。
_MEMBERLESS_FIELDS = frozenset(("input", "delivery", "resource_views", "resources"))


class _Members:
    """Append ordered, known membership fields to this model's permanent directories."""

    def __init__(self, saved=None):
        self.value = (
            deepcopy(saved)
            if saved is not None
            else {"operation_refs": [], "batch_refs": [], "operation_sets": [], "batch_sets": []}
        )
        self.positions = {
            kind: {ref: index for index, ref in enumerate(self.value[kind + "_refs"])}
            for kind in ("operation", "batch")
        }
        self.sets = {
            kind: {tuple(rows): index for index, rows in enumerate(self.value[kind + "_sets"])}
            for kind in ("operation", "batch")
        }

    def position(self, ref, kind):
        positions = self.positions[kind]
        if ref not in positions:
            positions[ref] = len(self.value[kind + "_refs"])
            self.value[kind + "_refs"].append(ref)
        return positions[ref]

    def member(self, refs, kind):
        values = tuple(self.position(ref, kind) for ref in refs)
        sets = self.sets[kind]
        if values not in sets:
            sets[values] = len(self.value[kind + "_sets"])
            self.value[kind + "_sets"].append(list(values))
        return {"membership_kind": kind, "membership_index": sets[values]}

    @overload
    def encode(self, value: Dict[str, Any]) -> Dict[str, Any]: ...
    @overload
    def encode(self, value: List[Any]) -> List[Any]: ...
    @overload
    def encode(self, value: Any) -> Any: ...

    def encode(self, value: Any) -> Any:
        if type(value) is list:
            return [self.encode(item) for item in value]
        if type(value) is not dict:
            return value
        result = {}
        for field, item in value.items():
            if field in _MEMBERLESS_FIELDS:
                result[field] = item
            elif type(item) is list and field in OPERATION_MEMBERS:
                result[field] = self.member(item, "operation")
            elif type(item) is list and field in BATCH_MEMBERS:
                result[field] = self.member(item, "batch")
            else:
                result[field] = self.encode(item)
        return result


def _admission_scope(capture, facts, disposition):
    """The small history/status scope. Each selected batch keeps its archived labels and quantity: batch ids and part
    numbers are the archive's keys, part names ``NOT NULL`` with every write entry rejecting a blank one. The admitted
    operations are ``disposition``, which acceptance proved covers every captured operation of the selected batches
    (``AdmissionBaseline``); the objective label names the admitted ``run_options``' primary objective, whose code
    stays there."""
    options, settings = capture["run_options"], capture["input"].settings
    batches = []
    for ref in settings["batch_refs"]:
        batch = facts.related("Batches", facts.batch_id(ref))
        batches.append(
            {
                "batch_ref": ref,
                "batch_id": batch["batch_id"],
                "part_no": batch["part_no"],
                "part_label": facts.related("Parts", batch["part_no"])["part_name"],
                "quantity": batch["quantity"],
            }
        )
    return {
        "scope_summary": dict(scope_summary(settings), run_options=options),
        "input": settings,
        "run_options": options,
        "batches": batches,
        "operation_count": len(disposition),
        "objective_label": OBJECTIVE_SPECS[options["primary_objective"]].choice_label,
    }


def _calendar(facts):
    """The admitted archive's calendar part, kept in the archive's own positional shape. Its permanent refs are those
    of the resources whose calendars are read (``KINDS``)."""
    source = facts.archive
    tables = {name: source["tables"][name] for name in CALENDAR_TABLES}
    kind = source["columns"]["WorkbenchEntityRefs"].index("kind")
    tables["WorkbenchEntityRefs"] = [row for row in tables["WorkbenchEntityRefs"] if row[kind] in KINDS]
    return {"columns": {name: source["columns"][name] for name in CALENDAR_TABLES}, "tables": tables}


def _resources(facts):
    return [
        {"kind": kind, "ref": ref, "saved_id": key}
        for kind, ref, key in sorted(
            (kind, ref, key) for (kind, key), ref in facts.entity_refs.items() if kind in KINDS
        )
    ]


def _frozen_occupancies(tasks, segments_by_row):
    """The official side's actual occupancies: each internal execution seed (point seeds get empty tuple)
    and any internal planned row carrying frozen historical segments (strictly ``role == 'actual'``)."""
    result = {}
    for task in tasks:
        if task["source"] != "internal":
            continue
        actual = tuple(
            (seg.start, seg.end, seg.machine, seg.operator)
            for seg in segments_by_row[task["row_ref"]]
            if seg.role == "actual"
        )
        if task["basis_kind"] == "execution_seed" or actual:
            result[task["row_ref"]] = actual
    return result


def _actual_occupancies(tasks, intervals, execution_seed_op_refs, history_op_refs, occupied_by_op):
    """The candidate side's historical actual occupancies: internal execution-fact seeds (point seeds get empty tuple)
    plus WIP continuation and paused remainder tasks carrying positive historical segments."""
    if not history_op_refs:
        return {}
    result = {}
    for task in tasks:
        op_ref = task["operation_ref"]
        if task["source"] != "internal" or op_ref not in history_op_refs:
            continue
        if op_ref in execution_seed_op_refs:
            start, end = intervals[task["row_ref"]]
            result[task["row_ref"]] = () if start == end else occupied_by_op[op_ref]
        else:
            segs = occupied_by_op.get(op_ref)
            if segs:
                result[task["row_ref"]] = segs
    return result


def _intern_resource(kind, resource, resources, positions):
    if resource is None:
        return None
    key = kind, resource["ref"], resource["label"]
    if key not in positions:
        positions[key] = len(resources)
        resources.append({"kind": kind, "ref": key[1], "label": key[2]})
    return positions[key]


_RESOURCE_COLUMNS = {
    "machine_resource_index": 0,
    "operator_resource_index": 1,
    "supplier_resource_index": 2,
}
_OPTIONAL_ARRANGEMENT_COLUMNS = frozenset(("event_kind", "occupies_resources"))


def _arrangement_row_plan(columns):
    """Precompute positional column slots from ``ARRANGEMENT_COLUMNS`` so row packing avoids per-row dicts and branches."""
    direct = []
    resource = []
    optional = []
    for index, field in enumerate(columns):
        slot = _RESOURCE_COLUMNS.get(field)
        if slot is not None:
            resource.append((index, slot))
        elif field in _OPTIONAL_ARRANGEMENT_COLUMNS:
            optional.append((index, field))
        else:
            direct.append((index, field))
    return len(columns), tuple(direct), tuple(resource), tuple(optional)


_ARRANGEMENT_ROW_PLAN = _arrangement_row_plan(ARRANGEMENT_COLUMNS)


def _arrangements(tasks, actual_occupancies):
    width, direct_cols, resource_cols, optional_cols = _ARRANGEMENT_ROW_PLAN
    rows, resources, positions = [], [], {}
    for task in tasks:
        res_indices = (
            _intern_resource("machine", task["machine"], resources, positions),
            _intern_resource("operator", task["operator"], resources, positions),
            _intern_resource("supplier", task["supplier"], resources, positions),
        )
        row = [None] * width
        for index, field in direct_cols:
            row[index] = task[field]
        for index, slot in resource_cols:
            row[index] = res_indices[slot]
        for index, field in optional_cols:
            row[index] = task.get(field)
        rows.append(row)
    encoded_actual = {
        row_ref: [
            [
                seg_start.isoformat(),
                seg_end.isoformat(),
                _intern_resource("machine", machine, resources, positions),
                _intern_resource("operator", operator, resources, positions),
            ]
            for seg_start, seg_end, machine, operator in segs
        ]
        for row_ref, segs in actual_occupancies.items()
    }
    return {
        "columns": list(ARRANGEMENT_COLUMNS),
        "rows": rows,
        "resource_values": resources,
        "actual_occupancies": encoded_actual,
    }


def _arranged_resources(rows):
    """Every resource the arrangements occupy: each row's own and those its occupied segments ran on."""
    resources = {}
    for task in rows:
        for kind in ("machine", "operator", "supplier"):
            value = task[kind]
            if value is not None:
                resources[(kind, value["ref"])] = {"kind": kind, "ref": value["ref"], "label": value["label"]}
        for segment in task["occupied_segments"]:
            for kind in ("machine", "operator"):
                value = segment[kind]
                if value is not None and (kind, value["ref"]) not in resources:
                    resources[(kind, value["ref"])] = {"kind": kind, "ref": value["ref"], "label": value["label"]}
    return [resources[key] for key in sorted(resources)]


def _resource_views(selected_tasks, tasks, selected_occ_tasks, occ_tasks, occ_intervals):
    result = {}
    for name, phys_rows, occ_rows in (
        ("selected_batches", selected_tasks, selected_occ_tasks),
        ("full_candidate", tasks, occ_tasks),
    ):
        result[name] = {
            "resources": resource_cohort([occ_rows], task_intervals=[occ_intervals]),
            "arranged_resources": _arranged_resources(phys_rows),
        }
    return result


def _operation_batches(facts, members):
    return [members.position(facts.member_batch_ref(ref), "batch") for ref in members.value["operation_refs"]]


def _official_projection(run, facts, disposition, official, refs, batch_refs, closed_out_refs):
    tasks, scope_refs = official["tasks"], frozenset(refs)
    selected = [row for row in tasks if row["operation_ref"] in scope_refs]
    available = official["identity"]["state"] == "available"
    official_deferred = frozenset(official["deferred_operation_refs"])
    intervals = official["task_intervals"]
    request = DeliveryRequest()
    indices = (
        admit_official_delivery(
            request, facts, tasks, batch_refs, admitted_batch_refs=frozenset(batch_refs), intervals=intervals
        )
        if available
        else admit_unbased_decision_delivery(request, facts, batch_refs)
    )
    group = request.summary(indices)
    if available:
        diag_request = DelayDiagnosisRequest()
        register_run_official_delay(
            diag_request,
            facts=facts,
            official_details=official,
            batch_indices=dict(zip(batch_refs, indices)),
        )
        projected, diag_proj = project_archived_calendar_delivery_and_diagnosis(
            request, diag_request, facts=facts, source_ref=run["run_ref"]
        )
        delivery = []
        for idx in indices:
            row = projected.row(idx)
            row["delay_diagnosis"] = diag_proj.stored(idx)
            delivery.append(row)
    else:
        projected = request.project()
        delivery = []
        for idx in indices:
            row = projected.row(idx)
            row["delay_diagnosis"] = build_non_kernel_diagnosis(row, basis="run_admission")
            delivery.append(row)
    values, coverage = project_official_core_metrics(
        selected,
        refs,
        official_deferred,
        available,
        delivery,
        projected.summary(group),
        task_intervals=intervals,
        closed_out_refs=closed_out_refs,
    )
    prepared = project_decision_preparation_rows(
        facts,
        refs,
        {},
        by_operation(selected),
        run_ref=run["run_ref"],
        available=available,
        deferred_refs=official_deferred,
        official=official,
        closed_out_refs=closed_out_refs,
    )
    work = preparation_summary_work_items(facts, prepared, disposition, available=available)
    completion = project_completion_summary(
        delivery, work, available=available, schedulable_coverage=coverage["schedulable"]
    )
    off_segments = official["segments_by_row"]
    off_actual_occ = _frozen_occupancies(tasks, off_segments)
    occ_tasks, occ_intervals, _ = expand_resource_tasks(tasks, off_segments)
    selected_occ = [row for row in occ_tasks if row["operation_ref"] in scope_refs]
    # 正式参照的换型只看这一版自己的安排，不补发布后才报完的实绩。
    occupancy = encode_side_occupancy(occ_tasks, occ_intervals, intervals, ())
    return (
        {
            "identity": official["identity"],
            "operation_refs": sorted({row["operation_ref"] for row in tasks}),
            "deferred_operation_refs": sorted(official_deferred),
            "core_metrics": values,
            "coverage": coverage,
            "preparation": preparation_summary(prepared, available=available, include_coverage=False),
            "completion": completion,
            "delivery": delivery,
            "resource_views": _resource_views(selected, tasks, selected_occ, occ_tasks, occ_intervals),
        },
        _arrangements(tasks, off_actual_occ),
        occupancy,
    )


def _admission_decision(run, capture, official, *, facts, disposition, active_official_op_ids, closed_out_op_ids):
    """Project the actual admission baseline once; callers own source resolution and pass the already-admitted
    ``disposition`` mapping (``completed_dispositions``). The admitted input's date range (``capture["input"].dates``)
    bounds every internal metric; only the context's public ``range_start/range_end`` are its text.
    ``active_official_op_ids`` is the admitted run's active official scope
    (``PreparedBusinessInput.active_official_op_ids``): formal coverage counts it, the same scope adoption requires,
    while the official arrangements stay whole for comparison."""
    run_input = capture["input"]
    refs = sorted(disposition)
    deferred = admission_deferred_refs(facts, run_input.settings, refs, disposition)
    closed_out_refs = frozenset(ref for ref in refs if facts.operations[ref] in closed_out_op_ids)
    batch_refs = sorted(run_input.settings["batch_refs"])
    scope_op_refs = frozenset(refs)
    members = _Members()
    for ref in refs:
        members.position(ref, "operation")
    for ref in batch_refs:
        members.position(ref, "batch")
    range_start, range_end = preflight_window(run_input.dates)
    saved_official, official_arrangements, official_occupancy = _official_projection(
        run, facts, disposition, official, refs, batch_refs, closed_out_refs
    )
    calendar_archive = _calendar(facts)
    # 在用底盘的活跃工序都在本次归档里（ProductionFactsCapture.scoped_archive 保留底盘批次的全部工序）。
    active_official_refs = {facts.operation_refs[op_id] for op_id in active_official_op_ids}
    context = {
        "input": run_input.settings,
        "run_options": capture["run_options"],
        "range_start": range_start,
        "range_end": range_end,
        "admission_operation_refs": refs,
        "expected_operation_refs": sorted(scope_op_refs - deferred - closed_out_refs),
        "deferred_operation_refs": sorted(deferred),
        "official_members": {
            "identity": saved_official["identity"],
            "operation_refs": [ref for ref in saved_official["operation_refs"] if ref in active_official_refs],
        },
        "resources": _resources(facts),
    }
    encoded_official, encoded_context = members.encode(saved_official), members.encode(context)
    encoded_context["operation_batch_indices"] = _operation_batches(facts, members)
    return {
        "context": encoded_context,
        "memberships": members.value,
        "calendar": calendar_archive,
        "official": encoded_official,
        "official_arrangements": official_arrangements,
        "official_occupancy": official_occupancy,
    }


def prepare_admission_read_model(
    run, capture, official, *, facts, disposition, active_official_op_ids, closed_out_op_ids
):
    """The run's decision read model row as admission writes it (``ADMISSION_MODEL_FIELDS``)."""
    return {
        "scope": _admission_scope(capture, facts, disposition),
        **_admission_decision(
            run,
            capture,
            official,
            facts=facts,
            disposition=disposition,
            active_official_op_ids=active_official_op_ids,
            closed_out_op_ids=closed_out_op_ids,
        ),
    }


def _persisted_header(receipt: PersistedReceipt, candidates):
    by_ref = receipt.candidates_by_ref
    manifest = [
        dict(
            candidate_ref=row["candidate_ref"],
            sequence=row["sequence"],
            strategy_role=row["strategy_role"],
            **{field: by_ref[row["candidate_ref"]][field] for field in ("label", "task_count", "selected")},
        )
        for row in candidates
    ]
    return {
        "state": receipt.state,
        "result_persisted": True,
        "error": None,
        "candidates": manifest,
        "selection": receipt.selection,
    }


def _build_candidate_bundle(
    candidate,
    packet,
    tasks,
    segments_by_row,
    delivery,
    delivery_summary,
    *,
    run_ref,
    facts,
    refs,
    scope_op_refs,
    batch_refs,
    deferred,
    closed_out_ids,
    occupied_by_op,
    background,
    operation_scope,
    disposition,
    efforts,
    standards,
    selection,
):
    ref, intervals = candidate["candidate_ref"], packet["intervals"]
    catalog = candidate_summary(
        candidate,
        disposition,
        scheduled_op_ids=packet["scheduled_op_ids"],
        closed_out_ids=closed_out_ids,
        unplanned_summary=packet["unplanned_reason_summary"],
    )
    arranged = by_operation(tasks)
    coverage, metrics = candidate_metrics(
        candidate,
        arranged,
        facts,
        batch_refs,
        saved=catalog["metrics"],
        delivery_items=delivery,
        delivery_summary=delivery_summary,
        operation_scope=operation_scope,
    )
    roles = ["recommended"] if ref == selection["selected_candidate_ref"] else []
    execution_seed_op_refs = {
        facts.operation_refs[t["op_id"]]
        for t in candidate["artifact"]["results"]
        if t["seed_source"] == "execution_fact"
    }
    history_op_refs = (
        execution_seed_op_refs
        | {
            facts.operation_refs[t["op_id"]]
            for t in candidate["artifact"]["results"]
            if t["seed_source"] == "wip_continuation"
        }
        | {op_ref for op_ref, row in disposition.items() if row.get("execution_disposition") == "paused"}
    )
    cand_actual_occ = _actual_occupancies(tasks, intervals, execution_seed_op_refs, history_op_refs, occupied_by_op)
    occ_tasks, occ_intervals, occ_actual_refs = expand_resource_tasks(tasks, segments_by_row)
    selected_tasks = [row for row in tasks if row["operation_ref"] in scope_op_refs]
    selected_occ_tasks = [row for row in occ_tasks if row["operation_ref"] in scope_op_refs]
    res_views = _resource_views(selected_tasks, tasks, selected_occ_tasks, occ_tasks, occ_intervals)
    summary = {
        **catalog,
        "coverage": coverage,
        "metrics": metrics,
        "selection_role": roles + catalog["representative_objectives"],
        "catalog": catalog,
        "scheduled_operation_refs": sorted(arranged),
        "resource_views": res_views,
    }
    # 换型补入候选没有排程行的归档有效实绩（含结案与未排余段的暂停历史段）作前序；容量占用仍只由已排任务提供。
    occupancy = encode_side_occupancy(
        occ_tasks, occ_intervals, intervals, background_entries_outside(background, arranged.keys())
    )
    prepared = project_decision_preparation_rows(
        facts,
        refs,
        efforts,
        arranged,
        run_ref=run_ref,
        available=True,
        deferred_refs=deferred,
        standards=standards,
        closed_out_refs=operation_scope[3],
    )
    work = preparation_summary_work_items(facts, prepared, disposition, available=True)
    completion = project_completion_summary(
        delivery, work, available=True, schedulable_coverage=summary["coverage"]["schedulable"]
    )
    rem_refs = {*completion["unplanned_operation_refs"], *completion["deferred_operation_refs"]}
    cand_side_batches = build_side_batch_rows(ref, batch_refs, delivery, selected_tasks, intervals)
    cand_side_ops = build_side_operation_rows(ref, refs, arranged, intervals, prepared, deferred, rem_refs)
    pack = {
        "candidate_ref": ref,
        "resource_views": res_views,
        "intervals": occ_intervals,
        "actual_refs": occ_actual_refs,
        "tasks_by_view": {"selected_batches": selected_occ_tasks, "full_candidate": occ_tasks},
    }
    raw_model = {
        "candidate_ref": ref,
        "summary": summary,
        "preparation": preparation_summary(prepared, include_coverage=False),
        "completion": completion,
        "arrangements": _arrangements(tasks, cand_actual_occ),
        "occupancy": occupancy,
    }
    return pack, raw_model, cand_side_batches, cand_side_ops


def _remap_row_refs(value: Any, row_ref_map: Dict[str, str]) -> Any:
    """Remap canonical candidate ``row_ref``s inside a stored delay diagnosis to a sibling candidate's own ``row_ref``s."""
    if type(value) is str:
        return row_ref_map.get(value, value)
    if type(value) is list:
        return [_remap_row_refs(item, row_ref_map) for item in value]
    if type(value) is dict:
        return {k: _remap_row_refs(v, row_ref_map) for k, v in value.items()}
    return value


def build_decision_read_models(
    run,
    capture,
    receipt: PersistedReceipt,
    candidates,
    prepared_candidates,
    *,
    facts,
    admission,
    process,
    disposition,
    original_infeasible_batch_refs,
):
    """Consume verified rows once; precompute the default resource cohorts and the batch, operation and catalog
    machine pagination rows."""
    members, context, expanded = (
        _Members(admission["memberships"]),
        dict(admission["context"]),
        Memberships(admission["memberships"]),
    )
    refs = expanded.refs(context["admission_operation_refs"], "operation")
    scope_op_refs, deferred = frozenset(refs), frozenset(expanded.refs(context["deferred_operation_refs"], "operation"))
    expected_refs = frozenset(expanded.refs(context["expected_operation_refs"], "operation"))
    run_input = capture["input"]
    batch_refs, disposition = (
        sorted(run_input.settings["batch_refs"]),
        check_disposition_scope(disposition, expected_refs=refs),
    )
    skipped = {ref for ref in refs if disposition[ref]["status"] == "skipped"} - deferred
    closed_out_refs = scope_op_refs - expected_refs - deferred
    closed_out_ids = frozenset(facts.operations[ref] for ref in closed_out_refs)
    actual_refs = captured_actual_operation_refs(facts)
    cand_occupied_by_op = internal_actual_occupancies(facts, valid_reported_operation_refs(facts))
    background = encode_actual_background(facts, cand_occupied_by_op)
    # 实占展示明细只给候选排程行（各候选已排工序）；完整实占照旧留给未排工序作换型前序。
    cand_history_refs = frozenset(cand_occupied_by_op) & {
        facts.operation_refs[op_id] for packet in prepared_candidates.values() for op_id in packet["scheduled_op_ids"]
    }
    operation_scope = (scope_op_refs, deferred, skipped, closed_out_refs)
    standard_efforts = admission_standard_efforts(facts, refs)
    standards = admission_operation_standards(standard_efforts, run["run_ref"])
    start, end = run_input.dates.start, run_input.dates.end_exclusive

    official_details = read_decision_baseline(capture, facts, disposition)
    off_tasks, off_intervals = official_details["tasks"], official_details["task_intervals"]
    off_avail = official_details["identity"]["state"] == "available"
    # 受理时保存的正式侧：正式待料与完成范围的两组工序是成员索引，正式待料是基线版本自有的待料工序
    # （``_official_projection``）；交付行与资源视图不含成员字段，原样复用。
    official = admission["official"]
    off_deferred = frozenset(expanded.refs(official["deferred_operation_refs"], "operation"))
    off_selected = [row for row in off_tasks if row["operation_ref"] in scope_op_refs]
    off_arranged = by_operation(off_selected)
    off_prep_rows = project_decision_preparation_rows(
        facts,
        refs,
        {},
        off_arranged,
        run_ref=run["run_ref"],
        available=off_avail,
        deferred_refs=off_deferred,
        official=official_details,
        closed_out_refs=closed_out_refs,
    )
    off_rem = {
        ref
        for field in ("unplanned_operation_refs", "deferred_operation_refs")
        for ref in expanded.refs(official["completion"][field], "operation")
    }
    operation_catalog = build_operation_catalog_rows(facts, refs, disposition, standard_efforts=standard_efforts)
    catalog_machines_by_ref = {}
    for row in operation_catalog:
        machine_ref = row["saved_machine_ref"]
        if machine_ref is not None and machine_ref not in catalog_machines_by_ref:
            catalog_machines_by_ref[machine_ref] = row["label"]["saved_machine"]["label"]
    catalog_machines = [
        {"machine_ref": machine_ref, "label": label} for machine_ref, label in catalog_machines_by_ref.items()
    ]
    side_batches = build_side_batch_rows("official", batch_refs, official["delivery"], off_selected, off_intervals)
    side_operations = build_side_operation_rows(
        "official", refs, off_arranged, off_intervals, off_prep_rows, off_deferred, off_rem
    )

    # 整轮交付与超期核对一帧（按 SourceIdx 隔离各候选）：各候选批次、只在基线版本里的批次与正式侧保存的交付行，连同影响账单全部配对。
    request, diag_request, admitted, closed_out = (
        DeliveryRequest(),
        DelayDiagnosisRequest(),
        [],
        closed_out_delivery(facts, closed_out_refs),
    )
    closed_out_actuals_by_batch = closed_out_actual_candidates(facts, closed_out)
    archived_cal = ArchivedCalendar(captured_calendar_tables(facts.archived_capture), source_ref=run["run_ref"])
    key_by_ref = facts.archived_capture.entity_keys_by_ref
    defer_reason_by_op_id = material_deferred_reasons(disposition.values(), run_input.settings)
    anchor_us = datetime_to_us(run_input.dates.start)
    relations = frozen_process_relations(facts.tables["BatchOperations"], facts.operation_refs)
    efforts_by_cand: Dict[str, Dict[str, Any]] = {}
    canonical_by_side: Dict[str, str] = {}
    canonical_delivery: Dict[str, Tuple[List[int], int]] = {}
    canonical_rows_by_op: Dict[str, Dict[str, str]] = {}
    for candidate in candidates:
        cand_ref = candidate["candidate_ref"]
        packet = prepared_candidates[cand_ref]
        canonical_ref = packet.get("canonical_ref") or cand_ref
        canonical_by_side[cand_ref] = canonical_ref
        tasks, segments_by_row = project_candidate_bundle_tasks(
            packet["raw_tasks"], facts, packet["intervals"], cand_history_refs
        )
        cand_efforts = {item["operation_ref"]: item for item in receipt.operation_effort["by_candidate"][cand_ref]}
        efforts_by_cand[cand_ref] = cand_efforts
        if canonical_ref not in canonical_delivery:
            indices = admit_decision_delivery(
                request,
                facts,
                tasks,
                batch_refs,
                deferred_refs=deferred,
                incomplete_batch_ids=frozenset(candidate["artifact"]["metrics"]["completion"]["incomplete_batch_ids"]),
                intervals=packet["intervals"],
                closed_out=closed_out,
                actual_refs=actual_refs,
            )
            register_run_candidate_delay(
                diag_request,
                facts=facts,
                settings=run_input.settings,
                anchor_us=anchor_us,
                tasks=tasks,
                intervals=packet["intervals"],
                segments_by_row=segments_by_row,
                batch_indices=dict(zip(batch_refs, indices)),
                disposition=disposition,
                deferred_refs=deferred,
                actual_refs=actual_refs,
                closed_out_refs=closed_out_refs,
                closed_out_actuals_by_batch=closed_out_actuals_by_batch,
                occupied_by_op=cand_occupied_by_op,
                efforts_by_op=cand_efforts,
                relations=relations,
                key_by_ref=key_by_ref,
                defer_reason_by_op_id=defer_reason_by_op_id,
            )
            group = request.summary(indices)
            canonical_delivery[canonical_ref] = (indices, group)
            canonical_rows_by_op[canonical_ref] = {task["operation_ref"]: task["row_ref"] for task in tasks}
        else:
            indices, group = canonical_delivery[canonical_ref]
        admitted.append((candidate, packet, tasks, segments_by_row, indices, group))
    impacts = RunImpactAdmission(
        request,
        facts,
        batch_refs=batch_refs,
        official_available=off_avail,
        official_rows=official["delivery"],
        candidate_indices={candidate["candidate_ref"]: indices for candidate, _, _, _, indices, _group in admitted},
        canonical_by_side=canonical_by_side,
    )
    delivery, diagnosis = run_delivery_and_diagnosis_frame(
        request, diag_request, calendar_encoder=archived_cal.calendar_encoder()
    )

    candidate_packs, raw_candidate_models = [], []
    for candidate, packet, tasks, segments_by_row, indices, group in admitted:
        cand_ref = candidate["candidate_ref"]
        canonical_ref = canonical_by_side[cand_ref]
        row_ref_map: Optional[Dict[str, str]] = None
        if cand_ref != canonical_ref:
            canon_rows = canonical_rows_by_op[canonical_ref]
            row_ref_map = {
                canon_rows[task["operation_ref"]]: task["row_ref"]
                for task in tasks
                if task["operation_ref"] in canon_rows
            }
        cand_delivery_rows = []
        for idx in indices:
            row = delivery.row(idx)
            stored_diag = diagnosis.stored(idx)
            row["delay_diagnosis"] = _remap_row_refs(stored_diag, row_ref_map) if row_ref_map else stored_diag
            cand_delivery_rows.append(row)
        pack, raw_model, c_batches, c_ops = _build_candidate_bundle(
            candidate,
            packet,
            tasks,
            segments_by_row,
            cand_delivery_rows,
            delivery.summary(group),
            run_ref=run["run_ref"],
            facts=facts,
            refs=refs,
            scope_op_refs=scope_op_refs,
            batch_refs=batch_refs,
            deferred=deferred,
            closed_out_ids=closed_out_ids,
            occupied_by_op=cand_occupied_by_op,
            background=background,
            operation_scope=operation_scope,
            disposition=disposition,
            efforts=efforts_by_cand[cand_ref],
            standards=standards,
            selection=receipt.selection,
        )
        candidate_packs.append(pack)
        raw_candidate_models.append(raw_model)
        side_batches.extend(c_batches)
        side_operations.extend(c_ops)

    # 受理时保存的正式侧紧凑占用就是这一版全部安排的资源占用段（``_official_projection``），全时段切出即整份。
    off_occ_tasks, off_occ_intervals, off_occ_actual_refs = SideOccupancy(admission["official_occupancy"]).occupancy(
        datetime.min, datetime.max
    )
    off_pack = {
        "resource_views": official["resource_views"],
        "intervals": off_occ_intervals,
        "actual_refs": off_occ_actual_refs,
        "available": off_avail,
        "tasks_by_view": {
            "selected_batches": [row for row in off_occ_tasks if row["operation_ref"] in scope_op_refs],
            "full_candidate": off_occ_tasks,
        },
    }
    off_cohorts, cand_cohorts_by_ref = precompute_default_resource_cohorts(
        archived_cal,
        context["resources"],
        start,
        end,
        off_pack,
        candidate_packs,
        canonical_by_side=canonical_by_side,
    )

    updated_official = {**official, "default_resource_cohorts": members.encode(off_cohorts)}
    candidate_models = []
    for item in raw_candidate_models:
        ref = item["candidate_ref"]
        candidate_models.append(
            {
                "candidate_ref": ref,
                "run_ref": run["run_ref"],
                "summary": members.encode({**item["summary"], "default_resource_cohorts": cand_cohorts_by_ref[ref]}),
                "preparation": members.encode(item["preparation"]),
                "completion": members.encode(item["completion"]),
                "arrangements": item["arrangements"],
                "occupancy": item["occupancy"],
            }
        )
    context["operation_batch_indices"] = _operation_batches(facts, members)
    impact_context = impacts.context(
        delivery,
        official_plan_ref=official_details["identity"]["plan_ref"],
        side_batches=side_batches,
        candidates=candidates,
        original_infeasible_batch_refs=original_infeasible_batch_refs,
    )
    return {
        "run_model": {
            "header": _persisted_header(receipt, candidates),
            "context": context,
            "memberships": members.value,
            "official": updated_official,
            "process": process,
            "actual_background": background,
        },
        "candidate_models": candidate_models,
        "side_batches": side_batches,
        "operation_catalog": operation_catalog,
        "side_operations": side_operations,
        "catalog_machines": catalog_machines,
        "impact_context": impact_context,
    }
