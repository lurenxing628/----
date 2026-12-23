"""Public candidate summaries from persisted artifacts, without inferred costs.

Every artifact read here is either admitted once by ``CandidateStore`` (``candidate_artifact.admit_artifact``)
or built in this run from the same key table, so its keys are indexed directly and its values are used as they are.
"""

from dataclasses import dataclass
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, NoReturn, Sequence

from core.models.scheduler_public_errors import summarize_unscheduled_reasons
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_artifact import BUSINESS_FIELDS
from core.models.workbench_run_candidate import reference
from core.models.workbench_run_receipt import PersistedReceipt
from core.models.workbench_terms import ALGO_MODE_LABELS, SORT_STRATEGY_LABELS

from .candidate_artifact import SHOWN_METRICS_FIELDS
from .candidate_values import corrupt, gap

_SUMMARY_CANDIDATE_FIELDS = tuple(field for field in BUSINESS_FIELDS if field != "evaluations")
_DISPOSITION_STATUSES = frozenset(("eligible", "auto_assign_required", "protected", "skipped"))


def business_candidate_fields(artifact, *, include_evaluations: bool = True):
    """Business facts every candidate of the unified search records."""
    fields = BUSINESS_FIELDS if include_evaluations else _SUMMARY_CANDIDATE_FIELDS
    return {field: artifact[field] for field in fields}


@dataclass(frozen=True)
class AdmittedDispositions:
    """One-shot structural admission of saved disposition rows (``admit_disposition_rows``): the rows as saved, each
    indexed by its unique ``operation_ref`` and by its unique positive integer ``op_id``."""

    rows: List[Dict[str, Any]]
    by_ref: Dict[str, Dict[str, Any]]
    by_id: Dict[int, Dict[str, Any]]


def index_dispositions(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Index controlled in-process disposition rows built during run admission without storage re-admission."""
    return {row["operation_ref"]: row for row in rows}


def _admitted_issue(item) -> bool:
    """One saved issue is a ``{code, message}`` with a non-empty code and a non-blank message."""
    if type(item) is not dict:
        return False
    code, message = item.get("code"), item.get("message")
    return type(code) is str and bool(code) and type(message) is str and bool(message.strip())


def _admitted_issues(issues, *, skipped: bool) -> bool:
    """A saved row's issues are a list of admitted issues (``_admitted_issue``), at least one for a skipped row."""
    return type(issues) is list and not (skipped and not issues) and all(_admitted_issue(item) for item in issues)


def admit_disposition_rows(value, *, on_invalid: Callable[[], NoReturn] = corrupt) -> AdmittedDispositions:
    """Admit the shared structure of saved or admitted disposition rows once: ``op_id`` type and multiplicity are
    proven only here, and the rows are handed on indexed by ``operation_ref`` and by ``op_id``.

    Every admitted issue has a non-empty ``code`` and a non-blank ``message``, and a skipped row names at least one
    issue, so readers join the messages as they are (``candidate_tasks.unplanned_reason``)."""
    by_ref: Dict[str, Dict[str, Any]] = {}
    by_id: Dict[int, Dict[str, Any]] = {}
    for row in value:
        if type(row) is not dict:
            on_invalid()
        try:
            ref = reference(row.get("operation_ref"), stored=True)
        except WorkbenchCommandRejected:
            on_invalid()
        op = row.get("op_id")
        if ref in by_ref or type(op) is not int or op <= 0 or op in by_id:
            on_invalid()
        status = row.get("status")
        if status not in _DISPOSITION_STATUSES:
            on_invalid()
        if not _admitted_issues(row.get("issues"), skipped=status == "skipped"):
            on_invalid()
        by_ref[ref] = row
        by_id[op] = row
    return AdmittedDispositions(rows=value, by_ref=by_ref, by_id=by_id)


def check_disposition_scope(indexed: Dict[str, Dict[str, Any]], *, expected_refs) -> Dict[str, Dict[str, Any]]:
    """Verify already-admitted disposition rows cover exactly ``expected_refs``."""
    if set(indexed) != set(expected_refs):
        corrupt()
    return indexed


def completed_dispositions(value, *, expected_refs) -> Dict[str, Dict[str, Any]]:
    """Dispositions saved with a run's candidate results, indexed by operation.

    They cover exactly the run's admitted operations ``expected_refs``; any other scope is a corrupt archive.
    """
    return check_disposition_scope(admit_disposition_rows(value).by_ref, expected_refs=expected_refs)


def validate_manifest(rows, receipt):
    """The run's candidate rows are exactly the ones its receipt lists; only a persisted receipt lists any, and it
    lists at least one (its state is the run's, ``CandidateStore.receipt``)."""
    if not isinstance(receipt, PersistedReceipt):
        if rows:
            corrupt()
        return
    index = receipt.candidates_by_ref
    if len(index) != len(rows):
        corrupt()
    for row in rows:
        item = index.get(row["candidate_ref"])
        if item is None or item.get("task_count") != row["task_count"]:
            corrupt()


def validate_single_candidate_receipt(candidate: Dict[str, Any], receipt) -> None:
    """Verify ``receipt`` is a persisted receipt whose admitted candidate index matches ``candidate``."""
    if not isinstance(receipt, PersistedReceipt):
        corrupt()
    matched = receipt.candidates_by_ref.get(candidate["candidate_ref"])
    if matched is None or matched.get("task_count") != candidate["task_count"]:
        corrupt()


def scheduled_ids(row):
    """Operations validated for the candidate's permanent task rows, the only arrangement record; the store
    admitted one per task row, each with its engine trace."""
    return set(row["artifact"]["validated_payload"]["scheduled_op_ids"])


def candidate_completeness(row, disposition, *, scheduled_op_ids, closed_out_ids: AbstractSet[int]):
    expected = {
        item["op_id"]
        for item in disposition.values()
        if item["status"] != "skipped" and item["op_id"] not in closed_out_ids
    }
    # Protected baseline rows outside the selected batches may legitimately be retained.
    missing = expected - scheduled_op_ids
    incomplete = bool(row["artifact"]["metrics"]["completion"]["incomplete_batch_ids"])
    return (
        "partial"
        if missing or incomplete or any(item["status"] == "skipped" for item in disposition.values())
        else "complete"
    )


def metrics(artifact):
    raw = artifact["metrics"]
    result = {}
    for key in SHOWN_METRICS_FIELDS:
        if key in ("machine_util_avg", "operator_util_avg") and not raw["util_defined"]:
            result[key] = {"value": None, "reason": gap("metrics." + key, "undefined_metric")}
        else:
            result[key] = {"value": raw[key], "reason": None}
    result["elapsed_seconds"] = {
        "value": None,
        "state": "not_applicable",
        "reason": {"field": "elapsed_seconds", "code": "shared_run_time", "message": "计算用时属于本轮共同优化。"},
    }
    return result


def candidate_state_fields(row, disposition, *, scheduled_op_ids, closed_out_ids: AbstractSet[int]):
    """A saved candidate's one ``status`` and ``completeness``, read by every card and download of it.

    ``completeness`` answers whether the whole candidate arranged its operations (``candidate_completeness``);
    ``status`` follows it, since a saved candidate is always a completed computation.
    """
    completeness = candidate_completeness(
        row, disposition, scheduled_op_ids=scheduled_op_ids, closed_out_ids=closed_out_ids
    )
    return {"status": "partial" if completeness == "partial" else "completed", "completeness": completeness}


def unplanned_reason_summary(
    artifact: Mapping[str, Any],
    disposition: Mapping[str, Mapping[str, Any]],
    *,
    missing_resource_policy: str,
    scheduled_op_ids: AbstractSet[int],
    closed_out_op_ids: AbstractSet[int],
    hard_reason_by_op: Mapping[int, str],
    group_by_op_id: Mapping[int, Any],
) -> Dict[str, Any]:
    """按当前候选已证实的失败明细与跳过处置汇总未排原因，供 partial 方案横幅与快捷调期按钮消费。"""
    return summarize_unscheduled_reasons(
        artifact["summary"]["failure_details"],
        disposition.values(),
        missing_resource_policy=missing_resource_policy,
        scheduled_op_ids=scheduled_op_ids,
        closed_out_op_ids=closed_out_op_ids,
        hard_reason_by_op=hard_reason_by_op,
        group_by_op_id=group_by_op_id,
    )


def candidate_summary(
    row,
    disposition,
    *,
    scheduled_op_ids,
    closed_out_ids: AbstractSet[int],
    unplanned_summary: Dict[str, Any],
):
    """The catalog card written once into the candidate read model."""
    artifact = row["artifact"]
    return {
        "candidate_ref": row["candidate_ref"],
        "run_ref": row["run_ref"],
        "label": artifact["label"],
        "strategy_role": row["strategy_role"],
        "task_count": row["task_count"],
        "metrics": metrics(artifact),
        "unplanned_reason_summary": unplanned_summary,
        **candidate_state_fields(row, disposition, scheduled_op_ids=scheduled_op_ids, closed_out_ids=closed_out_ids),
        **business_candidate_fields(artifact),
    }


def algorithm_facts(artifact, *, business_fields):
    mode, strategy = artifact["algo_mode"], artifact["sort_strategy"]
    return {
        "mode": mode,
        "mode_label": ALGO_MODE_LABELS[mode],
        "strategy": strategy,
        "strategy_label": SORT_STRATEGY_LABELS[strategy],
        **business_fields,
        "primary_objective": artifact["objective_name"],
        "target_objectives": artifact["target_objectives"],
    }


def baseline_capture(baseline, captured_at, *, kind="admission_official"):
    return {
        "baseline_ref": baseline["plan_ref"],
        "version": baseline["version"],
        "kind": kind,
        "captured_at": captured_at,
        "captured_task_count": len(baseline["rows"]),
    }


def candidate_origin(candidate, run, baseline):
    artifact = candidate["artifact"]
    return {
        "source_kind": "candidate_adoption",
        "source_ref": candidate["candidate_ref"],
        "source_label": artifact["label"],
        "run_ref": run["run_ref"],
        "accepted_at": run["accepted_at"],
        "finished_at": run["finished_at"],
        "algorithm": algorithm_facts(
            artifact, business_fields=business_candidate_fields(artifact, include_evaluations=False)
        ),
        "baseline": baseline_capture(baseline, run["accepted_at"]),
    }
