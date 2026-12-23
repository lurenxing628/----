"""Read the immutable admission and candidate evidence without installing anything."""

from core.models.workbench_run_adoption import CandidateAdoptionBlocked

from .candidate_projection import candidate_completeness, scheduled_ids
from .candidate_read_source import load_saved_candidate
from .preflight_dependencies import material_deferred_reasons, unadoptable_skipped_batches


def read_adoption_candidate(candidate_ref, *, store):
    """In the caller's read snapshot, read what a candidate adoption proves of the candidate itself: its record and
    its run's saved archive (``load_saved_candidate``) and the run's saved dispositions (read into ``store``, which
    ``saved.disposition`` admits on its first read). The proof itself reads nothing more (``prove_adoption_scope``);
    the candidate's saved arrangements are read only once the live official plan is proven the admitted one
    (``candidate_adoption_storage.read_admission_facts``)."""
    saved, candidate = load_saved_candidate(store, candidate_ref)
    store.dispositions(saved.run_ref)
    return saved, candidate


def prove_adoption_scope(saved, candidate):
    """The candidate's proven scope over what ``read_adoption_candidate`` read, reading nothing more: the adoption's
    read snapshot proves it before reading any live fact (``load_adoption``), so a defect of the candidate itself is
    reported before staleness. It is the run's admitted dispositions, the op ids the candidate must arrange and
    ``deferred_reasons``, the archive's one ``material_deferred_reasons`` (its dispositions under its admitted
    settings), which the proof reads by op id."""
    scope = saved.disposition
    deferred_reasons = material_deferred_reasons(scope.values(), saved.capture["input"].settings)
    ids = require_candidate_scope(
        candidate,
        scope,
        deferred_reasons.keys(),
        scheduled_op_ids=scheduled_ids(candidate),
        closed_out_ids=saved.closed_out_op_ids,
    )
    return scope, ids, deferred_reasons


def require_candidate_scope(candidate, scope, deferred, *, scheduled_op_ids, closed_out_ids):
    """Prove this candidate's scope; a comparison sibling may have exhausted its budget. ``deferred`` are the op ids
    the archive's dispositions leave pending for material (``material_deferred_reasons``). The candidate's run saved
    results (``load_saved_candidate`` admits only a persisted receipt), so only its own completeness is proven here.

    A batch with a skipped operation outside ``deferred`` blocks adoption by name even beside a deferred material
    wait, a material wait under the strict material strategy included: the preflight warns about the same batches
    (``unadoptable_skipped_batches``)."""
    skipped = sorted(unadoptable_skipped_batches(scope.values(), deferred))
    if skipped:
        raise CandidateAdoptionBlocked(
            "candidate_incomplete", _skipped_message(candidate, scope, skipped, closed_out_ids, scheduled_op_ids)
        )
    if (
        not deferred
        and candidate_completeness(candidate, scope, scheduled_op_ids=scheduled_op_ids, closed_out_ids=closed_out_ids)
        != "complete"
    ):
        raise CandidateAdoptionBlocked(
            "candidate_incomplete",
            "这个候选方案有工序没排上，或者缺少完整结果，不能采用。请到「排产记录」查看原因，处理后重新排产。",
        )
    if not scheduled_op_ids or scheduled_op_ids != {row["op_id"] for row in scope.values()} - deferred - closed_out_ids:
        raise CandidateAdoptionBlocked(
            "candidate_scope_incomplete", "这个候选方案没有排全排产时选定的工序，不能采用。请重新排产后再试。"
        )
    _require_complete_summary(candidate["artifact"], scheduled_op_ids)
    return scheduled_op_ids


def _skipped_message(candidate, scope, skipped, closed_out, scheduled_op_ids):
    """按没排完的原因说出路：有工序本次跳过、且不符合按工序齐套暂缓条件的批次（``skipped``，严格齐套下等料的也算）
    挡住采用，要先按跳过原因补齐资料或调整排产范围；按工序齐套暂缓的等料工序可留待以后排，不挡采用。"""
    names = "、".join(skipped[:5]) + (" 等" if len(skipped) > 5 else "")
    message = (
        f"这次排产以下批次有工序本次跳过，且不符合按工序齐套暂缓条件（{names}），结果只能查看、不能采用。"
        "请先按跳过原因补齐资料或调整排产范围后重新排产。"
    )
    if _unscheduled_beyond_skipped(candidate, scope, closed_out, scheduled_op_ids):
        message += "另外，这个方案里还有别的工序没排上，处理好跳过的批次后还要到「排产记录」查看原因。"
    return message


def _unscheduled_beyond_skipped(candidate, scope, closed_out, scheduled_op_ids):
    """跳过批次之外同时还有的没排完原因（与 candidate_summary 判“不完整”同一口径），只处理跳过批次不够时一并说清。
    排产结果的 incomplete_batch_ids 本来就含跳过的批次（合法待料的批次也算），只有跳过批次以外的才算另一个原因。"""
    skipped = {row["batch_id"] for row in scope.values() if row["status"] == "skipped"}
    expected = {row["op_id"] for row in scope.values() if row["status"] != "skipped"} - closed_out
    if expected - scheduled_op_ids:
        return True
    return any(
        batch_id not in skipped for batch_id in candidate["artifact"]["metrics"]["completion"]["incomplete_batch_ids"]
    )


def _require_complete_summary(artifact, ids):
    """The decode succeeded and scheduled exactly the proven operations; the store admitted the summary's shape
    (candidate_artifact.admit_artifact)."""
    summary = artifact["summary"]
    if (
        not summary["success"]
        or summary["failed_ops"] != 0
        or summary["total_ops"] != len(ids)
        or summary["scheduled_ops"] != len(ids)
    ):
        raise CandidateAdoptionBlocked(
            "candidate_unproven", "这个候选方案里有没排上的工序，或者缺少完整结果，不能采用。请重新排产后再试。"
        )
