"""Prove at adoption time that the archived admission still matches the live facts."""


from core.models.content import same
from core.models.enums import RetentionReason
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    closeout_exited_and_splits,
    closeout_scope,
    format_split_merged_cycle_message,
)
from core.services.workbench.facts.production_capture import official_baseline
from core.services.workbench.facts.run_input_codec import restore_execution_projections
from core.services.workbench.facts.work_freshness import same_work_scope

from .input import select_scope
from .jobs_facts import closure_projections, occupancy_since, run_execution_projections


def _split_conflicts_from_projections(facts, *, chassis, closeout_by_batch, projections):
    """检查给定闭包执行投影上是否存在合并外协周期分裂。"""
    if not closeout_by_batch:
        return []
    operation_refs = facts.operation_refs
    _projections_by_batch, _already_exited, _candidate_batch_ids, splits = closeout_exited_and_splits(
        facts.capture.table("BatchOperations"),
        operation_refs,
        chassis,
        projections,
        context_verdicts=facts.context_verdicts,
        batches_by_id=facts.capture.index("Batches", "batch_id"),
        closeout_by_batch=closeout_by_batch,
    )
    return [
        {
            "code": MERGED_CYCLE_SPLIT_CODE,
            "message": format_split_merged_cycle_message(split),
            "severity": "blocker",
            "batch_id": split.batch_id,
            "operation_ref": operation_refs[split.members[0][0]],
        }
        for split in splits
    ]


def _live_split_conflicts(facts, *, chassis, closeout_by_batch):
    """检查当前活库完整闭包（候选输入批次 + 当前正式计划在用底盘批次，排除历史已退出批次）是否存在合并外协周期分裂。"""
    if not closeout_by_batch:
        return []
    return _split_conflicts_from_projections(
        facts,
        chassis=chassis,
        closeout_by_batch=closeout_by_batch,
        projections=closure_projections(facts, closeout_by_batch).by_ref,
    )


def _stale(capture, facts, baseline, message):
    chassis = facts.active_chassis_scope(baseline["version"] or 0)
    batch_refs = set(capture["input"].settings["batch_refs"])
    selected = {batch_id for ref, batch_id in facts.capture.batch_ids_by_ref.items() if ref in batch_refs}
    closeout_by_batch = closeout_scope(facts.capture.table("BatchOperations"), selected, chassis.batch_ids)
    conflicts = _live_split_conflicts(facts, chassis=chassis, closeout_by_batch=closeout_by_batch)
    return WorkbenchCommandRejected("snapshot_stale", message, conflicts=conflicts)


_STALE_FACTS_MESSAGE = (
    "排产之后，排产范围、报工记录、设备人员或班表有变化，这次没有采用，正式计划没有改动。请重新排产后再试。"
)


def check_admission_current(capture, archived, *, facts, tasks):
    """``archived`` is ``capture``'s admitted archive and ``facts`` reads this transaction's live production.

    Two-stage freshness check:
    1. Official baseline must match (hard check). If every recorded revision also matches (fast path), restore the
       archived execution projections directly.
    2. Otherwise (slow path), verify ``same_work_scope`` (batches, operations, work fields, withdrawal state,
       external contexts and resource permanent identities), then reload live execution projections in
       this transaction via ``run_execution_projections`` from ``min(run_start, earliest planned task start)`` so
       downstream disposition and constraint checks (including outside actual occupancies) run on live facts.
    """
    baseline = official_baseline(facts.capture)
    if not same(baseline, archived.baseline):
        raise _stale(capture, facts, baseline,
                     "排产时的正式计划已经变了，这次没有采用，正式计划没有改动。请重新做排产检查。")
    batch_refs = capture["input"].settings["batch_refs"]
    try:
        matched = facts.capture.matches_recorded(capture["revisions"])
    except ValueError:
        corrupt()
    if matched:
        projections = restore_execution_projections(archived.execution_archive)
        require_official_baseline(baseline, projections)
        selection = select_scope(facts, batch_refs)
        closeout_by_batch = closeout_scope(
            facts.tables["BatchOperations"],
            (row["batch_id"] for row in selection.raw_batches),
            facts.active_chassis_scope(baseline["version"] or 0).batch_ids,
        )
        return baseline, projections, selection, closeout_by_batch

    assigned_resources = [
        (kind, task[kind + "_id"])
        for task in tasks
        for kind in ("machine", "operator")
        if task[kind + "_id"] is not None
    ]
    if not same_work_scope(
        archived.archived_capture,
        facts.capture,
        batch_refs=batch_refs,
        assigned_resources=assigned_resources,
        ready_check=capture["input"].settings["ready_check"],
    ):
        raise _stale(capture, facts, baseline, _STALE_FACTS_MESSAGE)
    selection = select_scope(facts, batch_refs)
    chassis = facts.active_chassis_scope(baseline["version"] or 0)
    closeout_by_batch = closeout_scope(
        facts.tables["BatchOperations"],
        (row["batch_id"] for row in selection.raw_batches),
        chassis.batch_ids,
    )
    closure = closure_projections(facts, closeout_by_batch)
    split_conflicts = _split_conflicts_from_projections(
        facts, chassis=chassis, closeout_by_batch=closeout_by_batch, projections=closure.by_ref
    )
    if split_conflicts:
        raise WorkbenchCommandRejected("snapshot_stale", _STALE_FACTS_MESSAGE, conflicts=split_conflicts)
    lower_bound = occupancy_since(
        capture["input"].dates.start,
        (
            task["start_time"]
            for task in tasks
            if task["source"] == "internal"
            and task["retention_reason"] != RetentionReason.REPORT_PROTECTED.value
            and task["start_time"] < task["end_time"]
        ),
    )
    projections = run_execution_projections(lower_bound, closure, facts=facts)
    require_official_baseline(baseline, projections)
    return baseline, projections, selection, closeout_by_batch


def require_official_baseline(baseline, projections):
    if not projections.by_ref:
        return
    identity = projections.plan_identity
    if baseline["version"] is None:
        if identity is not None:
            raise CandidateAdoptionBlocked("empty_baseline_inconsistent", "系统里还没有正式计划，但报工记录上挂着计划编号，对不上，不能采用。请联系维护人员核对。")
        return
    if (not isinstance(identity, dict) or identity.get("plan_ref") != baseline["plan_ref"]
            or identity.get("version") != baseline["version"] or identity.get("kind") != "official"
            or identity.get("is_current_official") is not True or identity.get("completeness") != "complete"):
        raise CandidateAdoptionBlocked("baseline_not_current_official", "排产时对照的那份计划已经不是当前正式计划，不能采用。请重新做排产检查。")
