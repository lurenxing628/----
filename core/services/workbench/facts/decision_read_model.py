"""Pure immutable decision projections from the caller's prepared archive rows."""

from copy import deepcopy
from datetime import datetime
from typing import Any, Dict, List, Optional, overload

from core.models.enums import RUN_RESOURCE_VIEW_VALUES
from core.models.objective import objective_choice_labels
from core.models.workbench_preflight import RunDates, preflight_window
from core.models.workbench_run_receipt import FailedReceipt, PersistedReceipt

from .archived_calendar import CALENDAR_TABLES, ArchivedCalendar, archived_calendar_tables
from .candidate_delivery import captured_actual_operation_ids
from .candidate_facts import RESOURCE_TABLES
from .candidate_projection import candidate_summary, check_disposition_scope
from .candidate_tasks import occupied_segment_details, project_candidate_bundle_tasks
from .changeovers import changeover_projection
from .completion_scope import project_completion_summary
from .decision_baseline import read_decision_baseline
from .decision_candidate import project_candidate_summary
from .decision_delivery import project_decision_delivery, project_unbased_decision_delivery
from .decision_metrics import admission_deferred_refs, project_official_core_metrics
from .decision_preparation import admission_operation_standards, preparation_work_items, project_decision_preparation
from .decision_read_models import (
    ARRANGEMENT_COLUMNS,
    BATCH_MEMBERS,
    OPERATION_MEMBERS,
    Memberships,
    analysis_arrangements,
    build_operation_catalog_rows,
    build_resource_metrics_from_summaries,
    build_side_batch_rows,
    build_side_operation_rows,
    by_operation,
    expand_resource_tasks,
    resource_catalog,
    resource_drill_bounds,
)
from .decision_selection import selection_basis
from .operation_effort_evidence import saved_operation_efforts
from .preparation_projection import ALLOCATIONS
from .resource_calendar import ResourceCalendar
from .resource_intervals import KINDS, resource_cohort
from .resource_pressure import DEFAULT_PRESSURE_THRESHOLD
from .resource_projection import ResourceTaskIndex, resource_summary
from .run_history_projection import failure_reason, scope_summary

#: 这些字段在各层的子树都不含成员字段（受理输入原样保存；交付行、覆盖里的交付汇总、资源视图、上下文资源
#: 与默认换型事件只有单个编号、计数与标签），编码时原样引用、不逐层复制；编码结果只序列化落库，不再改写。
_MEMBERLESS_FIELDS = frozenset(("input", "delivery", "resource_views", "resources", "events"))


class _Members:
    """Append ordered, known membership fields to this model's permanent directories."""

    def __init__(self, saved=None):
        self.value = deepcopy(saved) if saved is not None else {
            "operation_refs": [], "batch_refs": [], "operation_sets": [], "batch_sets": []}
        self.positions = {kind: {ref: index for index, ref in enumerate(self.value[kind + "_refs"])}
                          for kind in ("operation", "batch")}
        self.sets = {kind: {tuple(rows): index for index, rows in enumerate(self.value[kind + "_sets"])}
                     for kind in ("operation", "batch")}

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
    def encode(self, value: Dict[str, Any], parent: Optional[str] = None) -> Dict[str, Any]: ...
    @overload
    def encode(self, value: List[Any], parent: Optional[str] = None) -> List[Any]: ...
    @overload
    def encode(self, value: Any, parent: Optional[str] = None) -> Any: ...

    def encode(self, value: Any, parent: Optional[str] = None) -> Any:
        if type(value) is list:
            return [self.encode(item) for item in value]
        if type(value) is not dict:
            return value
        result = {}
        for field, item in value.items():
            if field in _MEMBERLESS_FIELDS:
                result[field] = item
            elif type(item) is list and (field in OPERATION_MEMBERS or parent == "coverage" and field in ALLOCATIONS):
                result[field] = self.member(item, "operation")
            elif type(item) is list and field in BATCH_MEMBERS:
                result[field] = self.member(item, "batch")
            else:
                result[field] = self.encode(item, field)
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
        batches.append({"batch_ref": ref, "batch_id": batch["batch_id"], "part_no": batch["part_no"],
                        "part_label": facts.related("Parts", batch["part_no"])["part_name"],
                        "quantity": batch["quantity"]})
    return {"scope_summary": dict(scope_summary(settings), run_options=options), "input": settings,
            "run_options": options, "batches": batches, "operation_count": len(disposition),
            "objective_label": objective_choice_labels()[options["primary_objective"]]}


def _calendar(facts):
    """The admitted archive's calendar part, kept in the archive's own positional shape. Its permanent refs are those
    of the resources whose calendars are read (``KINDS``)."""
    source = facts.archive
    tables = {name: source["tables"][name] for name in CALENDAR_TABLES}
    kind = source["columns"]["WorkbenchEntityRefs"].index("kind")
    tables["WorkbenchEntityRefs"] = [row for row in tables["WorkbenchEntityRefs"] if row[kind] in KINDS]
    return {"columns": {name: source["columns"][name] for name in CALENDAR_TABLES}, "tables": tables}


def _resources(facts, tasks):
    resources = {}
    for (kind, key), ref in facts.entity_refs.items():
        if kind not in ("machine", "operator", "supplier"):
            continue
        resources[(kind, ref)] = {"kind": kind, "ref": ref, "saved_id": key,
                                  "label": facts.related(RESOURCE_TABLES[kind], key)["name"]}
    for task in tasks:
        for kind in ("machine", "operator", "supplier"):
            value = task[kind]
            if value is not None and (kind, value["ref"]) not in resources:
                resources[(kind, value["ref"])] = {"kind": kind, "ref": value["ref"], "saved_id": None, "label": value["label"]}
    return [resources[key] for key in sorted(resources)]


def _actual_occupancies(tasks, intervals, actual_op_refs, occupied_by_op):
    if not actual_op_refs:
        return {}
    result = {}
    for task in tasks:
        op_ref = task["operation_ref"]
        if task["source"] != "internal" or op_ref not in actual_op_refs:
            continue
        row_ref = task["row_ref"]
        start, end = intervals[row_ref]
        if start == end:
            result[row_ref] = ()
            continue
        segs = occupied_by_op.get(op_ref)
        result[row_ref] = ((start, end, None, None),) if segs is None else segs
    return result


def _intern_resource(kind, resource, resources, positions):
    if resource is None:
        return None
    key = kind, resource["ref"], resource["label"]
    if key not in positions:
        positions[key] = len(resources)
        resources.append({"kind": kind, "ref": key[1], "label": key[2]})
    return positions[key]


def _arrangements(tasks, actual_occupancies):
    rows, resources, positions = [], [], {}
    for task in tasks:
        res_idx = {
            f"{kind}_resource_index": _intern_resource(kind, task[kind], resources, positions)
            for kind in ("machine", "operator", "supplier")
        }
        rows.append([
            res_idx[field] if field in res_idx
            else task.get(field) if field in ("event_kind", "occupies_resources")
            else task[field]
            for field in ARRANGEMENT_COLUMNS
        ])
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
                if (kind, value["ref"]) not in resources:
                    resources[(kind, value["ref"])] = {"kind": kind, "ref": value["ref"], "label": value["label"]}
    return [resources[key] for key in sorted(resources)]


def _resource_views(tasks, operation_refs, occ_tasks, occ_intervals):
    selected = set(operation_refs)
    result = {}
    for name, phys_rows, occ_rows in (
        (
            "selected_batches",
            [row for row in tasks if row["operation_ref"] in selected],
            [row for row in occ_tasks if row["operation_ref"] in selected],
        ),
        ("full_candidate", tasks, occ_tasks),
    ):
        result[name] = {
            "resources": resource_cohort([occ_rows], task_intervals=[occ_intervals]),
            "arranged_resources": _arranged_resources(phys_rows),
        }
    return result


def _precompute_changeover_side(occupancy, scope_op_refs, start: datetime, end: datetime, *, available: bool):
    """``occupancy`` is ``expand_resource_tasks`` of one side's tasks: its events and window members both follow the
    occupied segments."""
    occ_tasks, occ_intervals = occupancy
    return changeover_projection(occ_tasks, start=start, end=end, work_available=available,
                                 next_operation_refs=scope_op_refs, task_intervals=occ_intervals)


def _eval_resource_side(side_key, tasks_by_view, intervals, actual_refs, available: bool, modes, start: datetime,
                        end: datetime, off_res, cand_res, norm_cals):
    cohorts, side_resources, side_resource_days = {}, [], []
    for view in RUN_RESOURCE_VIEW_VALUES:
        view_tasks = tasks_by_view[view]
        idx = ResourceTaskIndex(view_tasks, start, end, work_available=available,
                                task_intervals=intervals, retain_statistics_values=True,
                                actual_occupancy_refs=actual_refs)
        drill_bounds = {
            ref: [b_low.isoformat(), b_high.isoformat()]
            for ref, (b_low, b_high) in resource_drill_bounds(
                view_tasks, intervals, window_bounds=(idx.low, idx.high)
            ).items()
        }
        w_rows, d_summaries = {}, {}
        for res in off_res[view]:
            ref = res["ref"]
            w_row, periods = idx.window_with_days(res, norm_cals[ref])
            d_summary = idx.day_filter_summary(res, norm_cals[ref], threshold=DEFAULT_PRESSURE_THRESHOLD)
            if d_summary is None:
                raise RuntimeError("default resource window must produce day_filter_summary")
            idx.release(res)
            w_rows[ref] = w_row
            d_summaries[ref] = d_summary
            for period in periods:
                side_resource_days.append({
                    "side_key": side_key,
                    "resource_view": view,
                    "resource_ref": ref,
                    "group_key": period["group_key"],
                    "period": period,
                })
        side_resources.append({
            "side_key": side_key,
            "resource_view": view,
            "window_rows": w_rows,
            "day_filter_summaries": d_summaries,
            "drill_bounds": drill_bounds,
        })
        for mode in modes:
            cohort_res = off_res[view] if mode == "admission_official" else cand_res[view]
            summaries = {kind: resource_summary([w_rows[r["ref"]] for r in cohort_res if r["kind"] == kind], kind=kind,
                         identity_issues=idx.identity_issues, work_available=available)
                         for kind in ("machine", "operator")}
            cohorts[f"{mode}:{view}"] = {"summaries": summaries,
                "metrics": build_resource_metrics_from_summaries(summaries, w_rows, cohort_res, available)}
    return {"cohorts": cohorts, "side_resources": side_resources, "side_resource_days": side_resource_days}


def _precompute_default_resources(run_ref, calendar_archive, context_resources, start: datetime, end: datetime,
                                  official_pack, candidate_packs):
    cand_res, off_res = {}, {}
    for view in RUN_RESOURCE_VIEW_VALUES:
        # 与读取侧 DecisionSource.resource_catalog 同一份目录：同次候选比较只含各候选，正式计划比较再加正式侧。
        pools = [pack["resource_views"][view]["resources"] for pack in candidate_packs]
        cand_res[view] = resource_catalog(pools, context_resources)
        off_res[view] = resource_catalog(pools + [official_pack["resource_views"][view]["resources"]], context_resources)
    all_res = {r["ref"]: r for v in RUN_RESOURCE_VIEW_VALUES for r in off_res[v]}
    archived_cal = ArchivedCalendar(archived_calendar_tables(calendar_archive), source_ref=run_ref)
    norm_cals = {ref: ResourceCalendar(cal["days"])
                 for ref, cal in archived_cal.iter_resources(list(all_res.values()), start, end)}
    out_official = _eval_resource_side("official", official_pack["tasks_by_view"], official_pack["intervals"],
                                       official_pack["actual_refs"], official_pack["available"], ("admission_official",),
                                       start, end, off_res, cand_res, norm_cals)
    out_candidates = {
        pack["candidate_ref"]: _eval_resource_side(pack["candidate_ref"], pack["tasks_by_view"], pack["intervals"],
            pack["actual_refs"], True, ("admission_official", "candidates"),
            start, end, off_res, cand_res, norm_cals)
        for pack in candidate_packs
    }
    return out_official, out_candidates


def _operation_batches(facts, members):
    return [members.position(facts.operation_batch_ref(ref), "batch") for ref in members.value["operation_refs"]]


def _official_projection(run, facts, disposition, official, refs, batch_refs, closed_out_refs, *, dates: RunDates):
    tasks, scope_refs = official["tasks"], frozenset(refs)
    selected = [row for row in tasks if row["operation_ref"] in scope_refs]
    available = official["identity"]["state"] == "available"
    deferred_ids = set(official["deferred_operation_ids"])
    # 待料 id 可能不在这份来源里：只取在场工序的身份。
    official_deferred = {facts.operation_refs[key] for key in deferred_ids if key in facts.operation_refs}
    intervals = official["task_intervals"]
    if available:
        actual_ids = {facts.operations[t["operation_ref"]] for t in selected if t["basis_kind"] == "execution_seed"}
        delivery = project_decision_delivery(facts, selected, batch_refs, deferred_ids=deferred_ids,
                                             intervals=intervals, actual_ids=actual_ids)
    else:
        delivery = project_unbased_decision_delivery(facts, batch_refs)
    values, coverage = project_official_core_metrics(
        tasks, refs, official_deferred & scope_refs, available, delivery, task_intervals=intervals,
        closed_out_refs=closed_out_refs)
    prepared = project_decision_preparation(facts, refs, {}, by_operation(selected), run_ref=run["run_ref"], available=available,
        deferred_refs=official_deferred, official=official,
        closed_out_refs=closed_out_refs)
    work = preparation_work_items(facts, prepared["rows"], disposition, available=available)
    completion = project_completion_summary(delivery, work, available=available, schedulable_coverage=coverage["schedulable"])
    off_actual_op_refs = {t["operation_ref"] for t in tasks if t["source"] == "internal" and t["basis_kind"] == "execution_seed"}
    off_occupied_by_op = {op_ref: facts.execution_occupied_tuples(op_ref) for op_ref in off_actual_op_refs}
    off_actual_occ = _actual_occupancies(tasks, intervals, off_actual_op_refs, off_occupied_by_op)
    occ_tasks, occ_intervals, _ = expand_resource_tasks(tasks, intervals, off_actual_occ)
    return {"identity": official["identity"], "source_states": official["source_states"],
        "operation_refs": sorted({row["operation_ref"] for row in tasks}), "deferred_operation_refs": sorted(official_deferred),
        "core_metrics": values, "coverage": coverage, "preparation": prepared["summary"], "completion": completion,
        "delivery": delivery,
        "resource_views": _resource_views(tasks, refs, occ_tasks, occ_intervals),
        "default_changeovers": _precompute_changeover_side(
            (occ_tasks, occ_intervals), scope_refs, dates.start, dates.end_exclusive, available=available),
    }, _arrangements(tasks, off_actual_occ)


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
    saved_official, official_arrangements = _official_projection(
        run, facts, disposition, official, refs, batch_refs, closed_out_refs, dates=run_input.dates)
    calendar_archive = _calendar(facts)
    off_tasks = official["tasks"]
    context = {"input": run_input.settings, "run_options": capture["run_options"],
        "range_start": range_start, "range_end": range_end,
        "admission_operation_refs": refs, "expected_operation_refs": sorted(scope_op_refs - deferred - closed_out_refs),
        "deferred_operation_refs": sorted(deferred), "official_members": {
            "identity": saved_official["identity"],
            "operation_refs": [ref for ref in saved_official["operation_refs"]
                               if facts.operations[ref] in active_official_op_ids]},
        "resources": _resources(facts, off_tasks)}
    encoded_official, encoded_context = members.encode(saved_official), members.encode(context)
    encoded_context["operation_batch_indices"] = _operation_batches(facts, members)
    return {"context": encoded_context, "memberships": members.value, "calendar": calendar_archive,
            "official": encoded_official, "official_arrangements": official_arrangements}


def prepare_admission_read_model(run, capture, official, *, facts, disposition, active_official_op_ids,
                                 closed_out_op_ids):
    """The run's decision read model row as admission writes it (``ADMISSION_MODEL_FIELDS``)."""
    return {"scope": _admission_scope(capture, facts, disposition),
            **_admission_decision(run, capture, official, facts=facts, disposition=disposition,
                                  active_official_op_ids=active_official_op_ids,
                                  closed_out_op_ids=closed_out_op_ids)}


def _persisted_header(receipt: PersistedReceipt, candidates):
    by_ref = receipt.candidates_by_ref
    manifest = [dict(candidate_ref=row["candidate_ref"], sequence=row["sequence"],
        **{field: by_ref[row["candidate_ref"]][field] for field in ("label", "task_count", "selected")})
        for row in candidates]
    return {"state": receipt.state, "result_persisted": True, "error": None, "candidates": manifest,
        "selection": receipt.selection,
        "summary": {key: value for key, value in receipt.summary.items()
                    if type(value) in (int, float, str, bool) or value is None}}


def failure_header(receipt: FailedReceipt):
    """A failed or interrupted run's header; the rest of its read model stays as admitted."""
    return {"state": receipt.state, "result_persisted": False,
            "error": failure_reason({"state": receipt.state}, {"error": receipt.error}), "candidates": [],
            "selection": None, "summary": {}}


def _build_candidate_bundle(candidate, packet, *, run_ref, facts, refs, scope_op_refs, batch_refs,
                            deferred, deferred_ids, closed_out_ids, actual_ids, occupied_by_op, occupied_details_by_op,
                            operation_scope, disposition, efforts, standards, basis, start: datetime, end: datetime):
    ref, intervals = candidate["candidate_ref"], packet["intervals"]
    tasks = project_candidate_bundle_tasks(packet["raw_tasks"], facts, intervals, occupied_details_by_op)
    delivery = project_decision_delivery(facts, tasks, batch_refs, candidate=candidate,
                                         deferred_ids=deferred_ids, intervals=intervals,
                                         closed_out_ids=closed_out_ids, actual_ids=actual_ids)
    catalog = candidate_summary(candidate, disposition, scheduled_op_ids=packet["scheduled_op_ids"],
                                closed_out_ids=closed_out_ids)
    summary = project_candidate_summary(candidate, tasks, facts, batch_refs, basis, delivery,
                                        operation_scope=operation_scope, catalog=catalog)
    cand_actual_op_refs = {
        facts.operation_refs[t["op_id"]]
        for t in candidate["artifact"]["results"]
        if t["seed_source"] == "execution_fact"
    }
    cand_actual_occ = _actual_occupancies(tasks, intervals, cand_actual_op_refs, occupied_by_op)
    occ_tasks, occ_intervals, occ_actual_refs = expand_resource_tasks(tasks, intervals, cand_actual_occ)
    res_views = _resource_views(tasks, refs, occ_tasks, occ_intervals)
    summary.update(catalog=catalog,
                   scheduled_operation_refs=sorted({row["operation_ref"] for row in tasks}), resource_views=res_views,
                   default_changeovers=_precompute_changeover_side(
                       (occ_tasks, occ_intervals), scope_op_refs, start, end, available=True))
    arranged = by_operation(tasks)
    prepared = project_decision_preparation(facts, refs, efforts, arranged, run_ref=run_ref, available=True,
                                            deferred_refs=deferred, standards=standards,
                                            closed_out_refs=operation_scope[3])
    work = preparation_work_items(facts, prepared["rows"], disposition, available=True)
    completion = project_completion_summary(delivery, work, available=True, schedulable_coverage=summary["coverage"]["schedulable"])
    rem_refs = set(completion["unplanned_operation_refs"]) | set(completion["deferred_operation_refs"])
    cand_side_batches = build_side_batch_rows(ref, batch_refs, scope_op_refs, delivery, tasks, intervals)
    cand_side_ops = build_side_operation_rows(ref, refs, arranged, intervals, prepared["rows"], deferred, rem_refs)
    pack = {"candidate_ref": ref, "resource_views": res_views, "intervals": occ_intervals,
            "actual_refs": occ_actual_refs,
            "tasks_by_view": {"selected_batches": [r for r in occ_tasks if r["operation_ref"] in scope_op_refs], "full_candidate": occ_tasks}}
    raw_model = {"candidate_ref": ref, "summary": summary, "preparation": prepared["summary"],
                 "completion": completion, "arrangements": _arrangements(tasks, cand_actual_occ)}
    return pack, raw_model, cand_side_batches, cand_side_ops


def build_decision_read_models(run, capture, receipt: PersistedReceipt, candidates, prepared_candidates, *, facts,
                               admission, process, disposition):
    """Consume verified rows once; precompute default 4-cohort resources and 3 pagination tables."""
    members, context, expanded = _Members(admission["memberships"]), dict(admission["context"]), Memberships(admission["memberships"])
    refs = expanded.refs(context["admission_operation_refs"], "operation")
    scope_op_refs, deferred = frozenset(refs), frozenset(expanded.refs(context["deferred_operation_refs"], "operation"))
    expected_refs = frozenset(expanded.refs(context["expected_operation_refs"], "operation"))
    run_input = capture["input"]
    batch_refs, disposition = sorted(run_input.settings["batch_refs"]), check_disposition_scope(disposition, expected_refs=refs)
    skipped = {ref for ref in refs if disposition[ref]["status"] == "skipped"} - deferred
    deferred_ids = {facts.operations[ref] for ref in deferred}
    closed_out_refs = scope_op_refs - expected_refs - deferred
    closed_out_ids = frozenset(facts.operations[ref] for ref in closed_out_refs)
    actual_ids = captured_actual_operation_ids(facts)
    cand_occupied_by_op = {
        facts.operation_refs[op_id]: facts.execution_occupied_tuples(facts.operation_refs[op_id])
        for op_id in actual_ids
        if facts.tables["BatchOperations"][op_id]["source"] == "internal"
    }
    cand_occupied_details = {
        op_ref: occupied_segment_details(segs)
        for op_ref, segs in cand_occupied_by_op.items()
        if segs is not None
    }
    operation_scope = (scope_op_refs, deferred, skipped, closed_out_refs)
    efforts = saved_operation_efforts(receipt.operation_effort, identities=facts.operations)
    standards = admission_operation_standards(facts, refs, run["run_ref"])
    basis = selection_basis(receipt.selection, candidates)
    start, end = run_input.dates.start, run_input.dates.end_exclusive

    official_details = read_decision_baseline(capture, facts, disposition)
    off_tasks, off_intervals = official_details["tasks"], official_details["task_intervals"]
    off_avail = official_details["identity"]["state"] == "available"
    # 受理时保存的正式侧：正式待料与完成范围的两组工序是成员索引，正式待料只含本次来源在场的工序
    # （``_official_projection``）；交付行与资源视图不含成员字段，原样复用。
    official = admission["official"]
    off_deferred = frozenset(expanded.refs(official["deferred_operation_refs"], "operation"))
    off_selected = [row for row in off_tasks if row["operation_ref"] in scope_op_refs]
    off_arranged = by_operation(off_selected)
    off_prep = project_decision_preparation(facts, refs, {}, off_arranged, run_ref=run["run_ref"], available=off_avail,
                                            deferred_refs=off_deferred, official=official_details, closed_out_refs=closed_out_refs)
    off_rem = {ref for field in ("unplanned_operation_refs", "deferred_operation_refs")
               for ref in expanded.refs(official["completion"][field], "operation")}
    operation_catalog = build_operation_catalog_rows(facts, refs, disposition)
    catalog_machines_by_ref = {}
    for row in operation_catalog:
        machine_ref = row["saved_machine_ref"]
        if machine_ref is not None and machine_ref not in catalog_machines_by_ref:
            catalog_machines_by_ref[machine_ref] = row["label"]["saved_machine"]["label"]
    catalog_machines = [
        {"machine_ref": machine_ref, "label": label}
        for machine_ref, label in catalog_machines_by_ref.items()
    ]
    side_batches = build_side_batch_rows("official", batch_refs, scope_op_refs, official["delivery"], off_selected, off_intervals)
    side_operations = build_side_operation_rows("official", refs, off_arranged, off_intervals,
                                                off_prep["rows"], off_deferred, off_rem)

    candidate_packs, raw_candidate_models = [], []
    for candidate in candidates:
        pack, raw_model, c_batches, c_ops = _build_candidate_bundle(
            candidate, prepared_candidates[candidate["candidate_ref"]], run_ref=run["run_ref"],
            facts=facts, refs=refs, scope_op_refs=scope_op_refs, batch_refs=batch_refs, deferred=deferred, deferred_ids=deferred_ids,
            closed_out_ids=closed_out_ids, actual_ids=actual_ids, occupied_by_op=cand_occupied_by_op,
            occupied_details_by_op=cand_occupied_details,
            operation_scope=operation_scope, disposition=disposition,
            efforts=efforts, standards=standards, basis=basis, start=start, end=end)
        candidate_packs.append(pack)
        raw_candidate_models.append(raw_model)
        side_batches.extend(c_batches)
        side_operations.extend(c_ops)

    saved_off_tasks, saved_off_intervals, saved_off_actual = analysis_arrangements(admission["official_arrangements"])
    off_occ_tasks, off_occ_intervals, off_occ_actual_refs = expand_resource_tasks(
        saved_off_tasks, saved_off_intervals, saved_off_actual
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
    off_res, cand_res_by_ref = _precompute_default_resources(
        run["run_ref"], admission["calendar"], context["resources"], start, end,
        off_pack, candidate_packs)
    side_resources = off_res["side_resources"]
    side_resource_days = off_res["side_resource_days"]

    updated_official = {**official, "default_resource_cohorts": members.encode(off_res["cohorts"])}
    candidate_models = []
    for item in raw_candidate_models:
        ref = item["candidate_ref"]
        cand_res = cand_res_by_ref[ref]
        candidate_models.append({
            "candidate_ref": ref, "run_ref": run["run_ref"],
            "summary": members.encode({**item["summary"], "default_resource_cohorts": cand_res["cohorts"]}),
            "preparation": members.encode(item["preparation"]), "completion": members.encode(item["completion"]),
            "arrangements": item["arrangements"],
        })
        side_resources.extend(cand_res["side_resources"])
        side_resource_days.extend(cand_res["side_resource_days"])
    context["operation_batch_indices"] = _operation_batches(facts, members)
    return {"run_model": {"header": _persisted_header(receipt, candidates),
                          "context": context, "memberships": members.value,
                          "official": updated_official, "process": process},
            "candidate_models": candidate_models, "side_batches": side_batches,
            "operation_catalog": operation_catalog, "side_operations": side_operations,
            "side_resources": side_resources, "side_resource_days": side_resource_days,
            "catalog_machines": catalog_machines}
