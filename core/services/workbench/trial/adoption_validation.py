"""Revalidate exact saved arrangements against current production in one snapshot."""

from __future__ import annotations

from core.errors import AppError, ValidationError
from core.models.content import StoredJsonCorrupt, same
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_trial_adoption import AdoptionConflict, TrialAdoptionBlocked, TrialAdoptionEvidence
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench.facts.candidate_projection import baseline_capture
from core.services.workbench.facts.plan_closeout import MERGED_CYCLE_SPLIT_CODE, format_split_merged_cycle_message
from core.services.workbench.facts.preflight_dependencies import material_deferred_ids
from core.services.workbench.facts.production_capture import official_baseline
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.run_input_rows import batch_ready_date
from core.services.workbench.facts.trial_origin import OfficialTrialSource
from core.services.workbench.facts.trial_scenario_archive import (
    bind_verified_scenario,
    load_scenario_scalar_header,
    saved_scenario_scope_complete,
    scenario_issue_refs,
    schedule_rows,
)
from core.services.workbench.plan.official_persistence import (
    NO_RESOURCE,
    AdoptedResource,
    archived_resources,
    build_task_snapshot,
    generation_resource,
)
from core.services.workbench.run.candidate_adoption_constraints import bind_validated_schedule_outcome
from core.services.workbench.run.candidate_adoption_storage import require_official_baseline
from core.services.workbench.run.candidate_adoption_validation import require_official_scope
from core.services.workbench.run.input import (
    SelectedScope,
    prepare_business_input,
    selected_rows,
    selection_piece_scope,
)
from core.services.workbench.run.jobs_facts import closure_projections
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository

from .facts import live_context, saved_capture, stored_trial_scope, trial_source_state
from .materials import run_window
from .preparation import ScenarioLabels, new_slot
from .validation import TrialValidator

_BASELINE_STALE = "正式计划已更新，请基于当前正式计划重新试调。"
_INPUT_UNPROVEN = (
    "scenario_constraint_unproven",
    "试调方案的排产输入没有通过核对，正式计划没有改变。请回到试调列表重新预检。",
)
# 采用复核原样保留的安排：试调核对已按同一口径保护；仍对不上时说清楚原因，不让人反复重新预检。
_INPUT_PROBLEMS = {
    "all_operations_frozen": (
        "scenario_nothing_to_adopt",
        "试调方案里的工序都按来源排产的不重排时段原样保留，和当前正式计划一样，没有可以采用的调整，正式计划没有改变。",
    ),
}


def validate_trial_adoption(conn, scenario_ref):
    try:
        with candidate_read_snapshot(conn):
            try:
                repo, scalar_header = load_scenario_scalar_header(conn, scenario_ref)
                # 正式计划换了版本就不必读取方案大 JSON、把准入文档拉进 Python、读草稿行、活表和台账：单条 SQL 核对
                # 基准版本，异版直接提示重新试调，同版直接复用本次读出的草稿头与标量头，只按主键补读方案 JSON 正文列。
                latest_version = WorkbenchActiveScopeRepository(conn).latest_version()
                draft_header = repo.draft_header_if_baseline_matches(scalar_header["draft_ref"], latest_version)
                if draft_header is None:
                    raise TrialAdoptionBlocked("snapshot_stale", _BASELINE_STALE)
                header = {**scalar_header, **repo.scenario_archives(scenario_ref)}
                scenario = bind_verified_scenario(repo, header, draft_header=draft_header)
            except StoredJsonCorrupt as exc:
                # 已保存方案的存档读不出来，按“不能采用”提示；活表（日历等）读不出来照常 500。
                raise TrialAdoptionBlocked("trial_snapshot_invalid", "试调数据读不出来，正式计划没有改变。请刷新后重试。") from exc
            admission = scenario.head["admission"]
            source_state = trial_source_state(conn)
            capture, facts_unchanged = saved_capture(conn, admission, source_state)
            capture.bind_scope(stored_trial_scope(conn, scenario.origin, latest_version))
            baseline = official_baseline(capture)
            if not same(admission["baseline"], baseline):
                raise TrialAdoptionBlocked("snapshot_stale", _BASELINE_STALE)
            with ledger_read_snapshot(conn) as ledger:
                live = live_context(
                    conn,
                    scenario.origin,
                    capture,
                    ledger=ledger,
                    source_state=source_state,
                    baseline=baseline,
                    facts_unchanged=facts_unchanged,
                )
                return _checked_adoption(conn, scenario_ref, scenario, live)
    except CandidateAdoptionBlocked as exc:
        if exc.code == "official_scope_not_covered":
            raise TrialAdoptionBlocked(
                exc.code,
                "试调方案没有覆盖当前正式计划的全部工序。请将相关批次一起排产后再试调。",
            ) from exc
        raise TrialAdoptionBlocked(
            exc.code,
            "试调方案没有通过采用前的核对，正式计划没有改变。请回到试调列表重新预检。",
        ) from exc
    except TrialAdoptionBlocked:
        raise
    except WorkbenchCommandRejected as exc:
        if exc.code != "trial_snapshot_invalid":
            raise
        raise TrialAdoptionBlocked(exc.code, str(exc)) from exc
    except CandidateRunInputError as exc:
        raise TrialAdoptionBlocked(*_INPUT_PROBLEMS.get(exc.reason, _INPUT_UNPROVEN)) from exc
    except (ValidationError, AppError) as exc:
        raise TrialAdoptionBlocked(
            "scenario_constraint_unproven",
            "试调方案的现场数据、编号或约束资料不完整，没有执行正式采用。",
        ) from exc


def _checked_adoption(conn, scenario_ref, scenario, live):
    """The scenario rechecked against this transaction's live context, or the reasons it cannot be adopted."""
    rows, admission = scenario.rows, scenario.head["admission"]
    _original_work(rows, scenario.origin, live)
    splits = live["official_scope"].split_merged_cycles
    if not saved_scenario_scope_complete(scenario):
        lead = AdoptionConflict("scenario_scope_incomplete", "试调方案没有覆盖原来的全部范围，不能正式采用。")
        raise TrialAdoptionBlocked(lead.code, lead.message, [lead, *_split_conflicts(splits, rows)])
    # 准入记下的正式计划已在 validate_trial_adoption 与本事务的正式计划核对一致（不一致已直接拒绝），复核不再重比基准。
    evaluation = _scenario_validator(admission, rows, live).evaluate_for_adoption()
    # 试调批次的分裂已由执行锚报进核对结果；当前正式计划里试调以外批次的分裂只在这里补上。
    other_splits = _split_conflicts(
        [split for split in splits if split.batch_id not in live["trial_batch_ids"]], rows
    )
    if not same(admission["execution"], live["execution"]):
        lead = AdoptionConflict("snapshot_stale", "建草稿之后现场数据变了，请重新核对这份试调方案。")
        outdated = [
            AdoptionConflict.of_issue(item)
            for item in evaluation.issues
            if item["code"] in ("scenario_execution_anchor_outdated", MERGED_CYCLE_SPLIT_CODE)
        ]
        raise TrialAdoptionBlocked(lead.code, lead.message, [lead, *outdated, *other_splits])
    if evaluation.issues:
        raise TrialAdoptionBlocked(
            "scenario_constraint_unproven",
            "试调方案没有通过当前的完整核对，正式计划没有改变。",
            [*(AdoptionConflict.of_issue(item) for item in evaluation.issues), *other_splits],
        )
    return _build_trial_adoption_evidence(
        conn, scenario_ref=scenario_ref, scenario=scenario, live=live, evaluation=evaluation
    )


def _split_conflicts(splits, rows):
    """合并外协周期分裂的公开冲突：带批次，组内第一道落在试调行里的工序给出 ``task_ref``。"""
    if not splits:
        return []
    task_refs = {row["original"]["operation"]["id"]: row["task_ref"] for row in rows}
    return [
        AdoptionConflict(
            MERGED_CYCLE_SPLIT_CODE,
            format_split_merged_cycle_message(split),
            batch_id=split.batch_id,
            task_ref=next((task_refs[op_id] for op_id, *_ in split.members if op_id in task_refs), None),
        )
        for split in splits
    ]


def _resource(index, kind, key):
    """One resource of an adoption's ``(kind, key)`` index of trial-stored refs and names; a task without one
    (``key`` empty) has none."""
    if not key:
        return NO_RESOURCE
    ref, name = index[(kind, key)]
    return AdoptedResource(ref, name)


class _AdoptionResources:
    """The resources a scenario's adopted tasks record.

    A new slot is arranged on machines and operators saved with the scenario (``scenario_resources_snapshot``, every
    one with its ref); any other arrangement on its draft's archived ones. A supplier is the source's: an official
    plan source's recorded supplier while the operation keeps it, otherwise the draft archive's; a candidate
    source's generation facts. Each name is the one its source saved at that time: the resource and file inputs
    admitted it when it was entered, and the trial copied it as it was.
    """

    def __init__(self, scenario):
        self.source = scenario.origin.source
        self.draft = archived_resources(scenario.origin.tables)
        self.saved = {
            (kind, row["business_code"]): (row["ref"], row["label"])
            for kind, bucket in (("machine", "machines"), ("operator", "operators"))
            for row in scenario.resources[bucket]
        }

    def assigned(self, row, kind, key):
        return _resource(self.saved if new_slot(row) else self.draft, kind, key)

    def supplier(self, row):
        key = row["original"]["operation"]["supplier_id"]
        if not isinstance(self.source, OfficialTrialSource):
            return generation_resource(self.source.facts, "supplier", key)
        recorded = self.source.document["suppliers"][row["operation_ref"]]
        if key and key == recorded["supplier_id"]:
            return AdoptedResource(recorded["ref"], recorded["label"])
        return _resource(self.draft, "supplier", key)


def _provenance_and_snapshots(scenario_ref, scenario, outcome):
    saved, head, rows = scenario.saved, scenario.head, scenario.rows
    admission = head["admission"]
    base_meta = baseline_capture(admission["baseline"], head["created_at"], kind="trial_creation_official")
    provenance = {
        "source_kind": "trial_adoption",
        "source_ref": scenario_ref,
        "source_label": saved["name"],
        "run_ref": None,
        "draft_ref": head["draft_ref"],
        "accepted_at": head["created_at"],
        "finished_at": saved["saved_at"],
        "algorithm_json": None,
        "baseline_version": base_meta["version"],
        "baseline_ref": base_meta["baseline_ref"],
        "baseline_kind": base_meta["kind"],
        "baseline_captured_at": base_meta["captured_at"],
        "baseline_captured_task_count": base_meta["captured_task_count"],
        "operation_effort": saved["operation_effort"],
    }
    labels = ScenarioLabels(scenario.origin, scenario.resources)
    resources = _AdoptionResources(scenario)
    rows_by_op_id = {item["original"]["operation"]["id"]: item for item in rows}
    task_snapshots = {}
    for sched_row in outcome.validated_payload.schedule_rows:
        trial_row = rows_by_op_id[sched_row.op_id]
        orig = trial_row["original"]
        # 试调存下的工种名可以没有：来源正式计划的任务本就没记，或保存场景前删掉了新槽位的工种。
        op_type_ref, op_type_label = labels.operation_type(trial_row, current=True)
        task_snapshots[sched_row.op_id] = build_task_snapshot(
            operation=orig["operation"],
            batch=orig["batch"],
            execution=admission["execution"][trial_row["operation_ref"]],
            quantity_basis="trial_creation",
            op_type_ref=op_type_ref,
            op_type_label=op_type_label,
            machine=resources.assigned(trial_row, "machine", sched_row.machine_id),
            operator=resources.assigned(trial_row, "operator", sched_row.operator_id),
            supplier=resources.supplier(trial_row),
        )
    return provenance, task_snapshots


def _build_trial_adoption_evidence(conn, *, scenario_ref, scenario, live, evaluation):
    head, rows = scenario.head, scenario.rows
    facts = live["preflight_facts"]
    # 结案闭包与它的执行投影都已由 live_context 读出，这里零次台账读取。
    projections = closure_projections(facts, live["closeout_by_batch"])
    require_official_baseline(live["baseline"], projections)
    try:
        raw_batches, operations = selected_rows(facts, evaluation.run_input.settings["batch_refs"])
        # 试调核对已从覆盖来源全部批次的各行建出整份分件前后关系时直接用它；否则按所选范围建一次。
        piece_scope = (
            evaluation.piece_scope
            if evaluation.piece_scope is not None
            and len(scenario.origin.batches) == len({row["original"]["batch_ref"] for row in rows})
            else selection_piece_scope(raw_batches, operations)
        )
        ready_dates = {
            row["batch_id"]: (
                evaluation.batch_ready_dates[row["batch_id"]].admission_pair
                if row["batch_id"] in evaluation.batch_ready_dates
                else batch_ready_date(row)
            )
            for row in raw_batches
        }
        prepared = prepare_business_input(
            conn,
            evaluation.run_input,
            projections,
            facts=facts,
            selection=SelectedScope(raw_batches, operations, piece_scope),
            config_snapshot=facts.configuration(),
            baseline=live["baseline"],
            held=evaluation.held,
            include_efforts=False,
            include_outside_occupancies=False,
            admitted_official_scope=live["official_scope"],
            ready_dates=ready_dates,
            readiness_end_for=evaluation.readiness_end_for,
        )
    except CandidateRunInputError as exc:
        if exc.reason == MERGED_CYCLE_SPLIT_CODE:
            conflicts = _split_conflicts(live["official_scope"].split_merged_cycles, rows)
            raise TrialAdoptionBlocked(exc.reason, str(exc), conflicts) from exc
        if exc.reason == "no_eligible_operations":
            closed_ops = scenario.origin.closed_out_op_ids
            has_active = any(
                row["original"]["operation"]["id"] not in closed_ops for row in rows
            ) or any(not member["closed_out"] for member in scenario.origin.unarranged.values())
            message = (
                "试调方案里的工序均已按实绩固定或因缺料暂缓，没有需要调整采用的工序，正式计划没有改变。"
                if has_active
                else "试调方案里的批次均已整批完工结案，没有需要写入新正式计划的工序，正式计划没有改变。"
            )
            raise TrialAdoptionBlocked("no_eligible_operations", message) from exc
        raise
    active_rows = [
        row for row in rows if row["original"]["operation"]["batch_id"] not in prepared.closed_out_batch_ids
    ]
    _complete_scope(active_rows, prepared)
    intervals = evaluation.trial_intervals
    outcome = bind_validated_schedule_outcome(
        prepared,
        schedule_rows(active_rows, intervals["current_by_row"]),
        proven_points=intervals["current_points_by_op"],
    )
    scheduled_op_ids = outcome.validated_payload.scheduled_op_ids
    if scheduled_op_ids != prepared.allowed_op_ids:
        raise TrialAdoptionBlocked("scenario_scope_incomplete", "试调方案没有覆盖所选批次的全部工序，正式计划没有改变。")
    require_official_scope(prepared.active_official_op_ids, scheduled_op_ids)
    binding = {
        "scenario_ref": scenario_ref,
        "draft_ref": head["draft_ref"],
        "scenario_revision": head["scenario_revision"],
        "baseline_ref": live["baseline"]["plan_ref"],
        "baseline_version": live["baseline"]["version"],
    }
    snapshot = {
        "binding": binding,
        "revisions": live["revisions"],
    }
    provenance, task_snapshots = _provenance_and_snapshots(
        scenario_ref,
        scenario,
        outcome,
    )
    return TrialAdoptionEvidence(
        scenario=scenario,
        baseline=live["baseline"],
        snapshot=snapshot,
        prepared=prepared,
        outcome=outcome,
        run_window=run_window(scenario.origin.source),
        provenance=provenance,
        task_snapshots=task_snapshots,
    )


def _scenario_validator(admission, rows, live):
    """The draft's base issues name its draft tasks; the scenario's validator reads them under its own tasks."""
    mapping = {row["draft_task_ref"]: row["task_ref"] for row in rows}
    return TrialValidator(dict(admission, base_issues=scenario_issue_refs(admission["base_issues"], mapping)), rows, live)


# 决定排产与工作契约的批次、工序字段；名称、备注与录入时间只作展示和审计，改了不算方案原工作变了。
_BATCH_WORK_FIELDS = ("batch_id", "part_no", "quantity", "due_date", "priority", "ready_status", "ready_date")
_OP_WORK_FIELDS = (
    "id", "op_code", "batch_id", "piece_id", "seq", "op_type_id", "op_type_name", "source", "machine_id", "operator_id",
    "supplier_id", "setup_hours", "unit_hours", "ext_days",
)


def _same_work(saved, current, fields):
    return current is not None and same([saved[key] for key in fields], [current[key] for key in fields])


def _original_work(rows, origin, live):
    """Every original member the scenario still answers for, arranged or not (a closed-out one has left the plan),
    is still the live one: the same operation work under the same permanent ref, in the same batch work under its
    ref (``_BATCH_WORK_FIELDS``, ``_OP_WORK_FIELDS``)."""
    capture = live["capture"]
    ops = capture.index("BatchOperations", "id")
    batches = capture.index("Batches", "batch_id")
    facts = live["preflight_facts"]
    refs, op_refs = facts.refs, facts.operation_refs
    members = [
        (row["original"]["operation"], row["operation_ref"], row["original"]["batch"], row["original"]["batch_ref"])
        for row in rows
    ]
    members.extend(
        (member["operation"], ref, member["batch"], member["batch_ref"])
        for ref, member in origin.unarranged.items()
        if not member["closed_out"]
    )
    for op, op_ref, batch, batch_ref in members:
        if (
            not _same_work(op, ops.get(op["id"]), _OP_WORK_FIELDS)
            or op_refs.get(op["id"]) != op_ref
            or not _same_work(batch, batches.get(batch["batch_id"]), _BATCH_WORK_FIELDS)
            or refs.get(("batch", batch["batch_id"])) != batch_ref
        ):
            raise TrialAdoptionBlocked("scenario_work_changed", "试调方案里的工序、数量、工时或批次和当前资料不一致。")
    for row in rows:
        for kind in ("machine", "operator"):
            current = row["current"]
            key, ref = current[kind + "_id"], current[kind + "_ref"]
            if (key is None) != (ref is None) or (key is not None and refs.get((kind, key)) != ref):
                raise TrialAdoptionBlocked("scenario_resource_identity_changed", "试调方案中的设备或人员已删除或被替换。")


def _complete_scope(rows, prepared):
    saved = {row["operation_ref"]: row for row in rows}
    deferred = material_deferred_ids(prepared.dispositions, prepared.settings)
    expected = [
        item
        for item in prepared.dispositions
        if item["op_id"] not in deferred and item["op_id"] not in prepared.closed_out_op_ids
    ]
    if set(saved) != {item["operation_ref"] for item in expected}:
        raise TrialAdoptionBlocked("scenario_scope_incomplete", "试调方案未覆盖批次的全部工序，无法正式采用。")
    for item in expected:
        original = saved[item["operation_ref"]]["original"]
        if (
            original["operation"]["id"] != item["op_id"]
            or original["predecessor_operation_refs"] != item["predecessor_refs"]
        ):
            raise TrialAdoptionBlocked("scenario_dependency_changed", "试调方案里的工序或前后序和当前工艺不一致。")
