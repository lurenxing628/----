"""Prove at adoption time that the archived admission still matches the live facts."""


from core.models.content import same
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

from .input import select_scope
from .jobs_facts import closure_projections


def _live_split_conflicts(facts, *, prev_version, latest_plan_rows, closeout_by_batch):
    """检查当前活库完整闭包（候选输入批次 + 当前正式计划批次，排除历史已退出批次）是否存在合并外协周期分裂。"""
    if not closeout_by_batch:
        return []
    operation_refs, projections = facts.operation_refs, closure_projections(facts, closeout_by_batch).by_ref
    _projections_by_batch, _already_exited, _candidate_batch_ids, splits = closeout_exited_and_splits(
        facts.capture.table("BatchOperations"),
        operation_refs,
        latest_plan_rows,
        projections,
        prev_version=prev_version,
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


def _stale(capture, facts, baseline, message):
    prev_version = baseline["version"] or 0
    latest_plan_rows = facts.latest_plan_rows(prev_version)
    batch_refs = set(capture["input"].settings["batch_refs"])
    selected = {
        row["entity_key"]
        for row in facts.capture.table("WorkbenchEntityRefs")
        if row["kind"] == "batch" and row["ref"] in batch_refs
    }
    closeout_by_batch = closeout_scope(facts.capture.table("BatchOperations"), selected, latest_plan_rows)
    conflicts = _live_split_conflicts(
        facts, prev_version=prev_version, latest_plan_rows=latest_plan_rows, closeout_by_batch=closeout_by_batch
    )
    return WorkbenchCommandRejected("snapshot_stale", message, conflicts=conflicts)


def check_admission_current(capture, archived, *, facts):
    """``archived`` is ``capture``'s admitted archive and ``facts`` reads this transaction's live production.

    The admission's official plan must still be production's, and every ``PREFLIGHT_SOURCE_KEYS`` revision it
    recorded must still hold. The admitted execution projections read only tables those revisions cover (the
    execution ledger, the plan identities, the batches, their operations and the official plan), so they are the
    live ones and are restored from the archive, as the worker restores them."""
    baseline = official_baseline(facts.capture)
    if not same(baseline, archived.baseline):
        raise _stale(capture, facts, baseline,
                     "排产时的正式计划已经变了，这次没有采用，正式计划没有改动。请重新做排产检查。")
    try:
        matched = facts.capture.matches_recorded(capture["revisions"])
    except ValueError:
        corrupt()
    if not matched:
        raise _stale(capture, facts, baseline,
                     "排产之后，排产范围、报工记录、设备人员或班表有变化，这次没有采用，正式计划没有改动。请重新排产后再试。")
    projections = restore_execution_projections(archived.execution_archive)
    require_official_baseline(baseline, projections)
    selection = select_scope(facts, capture["input"].settings["batch_refs"])
    prev_version = baseline["version"] or 0
    closeout_by_batch = closeout_scope(
        facts.tables["BatchOperations"],
        (row["batch_id"] for row in selection.raw_batches),
        facts.latest_plan_rows(prev_version),
    )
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
