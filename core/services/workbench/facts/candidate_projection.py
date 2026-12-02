"""Public candidate summaries from persisted artifacts, without inferred costs.

Every artifact read here is either admitted once by ``CandidateStore`` (``candidate_artifact.admit_artifact``)
or built in this run from the same key table, so its keys are indexed directly and its values are used as they are.
"""

from dataclasses import dataclass
from typing import AbstractSet, Any, Callable, Dict, List, Sequence

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_candidate import reference
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.scheduler.config.config_field_spec import choice_label_map_for
from core.services.scheduler.run.schedule_candidate_plan import BUSINESS_FIELDS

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
    """One-shot structural admission of a run's saved disposition rows, indexed by ``operation_ref``."""

    rows: List[Dict[str, Any]]
    by_ref: Dict[str, Dict[str, Any]]


def index_dispositions(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Index controlled in-process disposition rows built during run admission without storage re-admission."""
    return {row["operation_ref"]: row for row in rows}


def admit_disposition_rows(value, *, on_invalid: Callable[[], Any] = corrupt) -> Dict[str, Dict[str, Any]]:
    """Admit the shared structure of saved or admitted disposition rows and index them by ``operation_ref``."""
    result, ids = {}, set()
    for row in value:
        if type(row) is not dict:
            on_invalid()
        try:
            ref = reference(row.get("operation_ref"), stored=True)
        except WorkbenchCommandRejected:
            on_invalid()
        op = row.get("op_id")
        if ref in result or type(op) is not int or op <= 0 or op in ids:
            on_invalid()
        if row.get("status") not in _DISPOSITION_STATUSES:
            on_invalid()
        issues = row.get("issues")
        if type(issues) is not list or any(
            type(item) is not dict or type(item.get("code")) is not str or not item["code"]
            for item in issues
        ):
            on_invalid()
        result[ref] = row
        ids.add(op)
    return result


def check_disposition_scope(indexed: Dict[str, Dict[str, Any]], *, expected_refs) -> Dict[str, Dict[str, Any]]:
    """Verify already-admitted disposition rows cover exactly ``expected_refs``."""
    if set(indexed) != set(expected_refs):
        corrupt()
    return indexed


def completed_dispositions(value, *, expected_refs) -> Dict[str, Dict[str, Any]]:
    """Dispositions saved with a run's candidate results, indexed by operation.

    They cover exactly the run's admitted operations ``expected_refs``; any other scope is a corrupt archive.
    """
    return check_disposition_scope(admit_disposition_rows(value), expected_refs=expected_refs)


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
    return "partial" if missing or incomplete or any(item["status"] == "skipped" for item in disposition.values()) else "complete"


def metrics(artifact):
    raw = artifact["metrics"]
    result = {}
    for key in SHOWN_METRICS_FIELDS:
        if key in ("machine_util_avg", "operator_util_avg") and not raw["util_defined"]:
            result[key] = {"value": None, "reason": gap("metrics." + key, "undefined_metric")}
        else:
            result[key] = {"value": raw[key], "reason": None}
    result["elapsed_seconds"] = {"value": None, "state": "not_applicable",
        "reason": {"field": "elapsed_seconds", "code": "shared_run_time", "message": "计算用时属于本轮共同优化。"}}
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


def candidate_summary(row, disposition, *, scheduled_op_ids, closed_out_ids: AbstractSet[int]):
    """The catalog card."""
    artifact = row["artifact"]
    return {"candidate_ref": row["candidate_ref"], "run_ref": row["run_ref"], "label": artifact["label"],
            "task_count": row["task_count"], "metrics": metrics(artifact),
            **candidate_state_fields(row, disposition, scheduled_op_ids=scheduled_op_ids, closed_out_ids=closed_out_ids),
            **business_candidate_fields(artifact)}


def algorithm_facts(artifact, *, business_fields):
    mode, strategy = artifact["algo_mode"], artifact["sort_strategy"]
    return {"mode": mode, "mode_label": choice_label_map_for("algo_mode")[mode],
            "strategy": strategy, "strategy_label": choice_label_map_for("sort_strategy")[strategy],
            **business_fields,
            "primary_objective": artifact["objective_name"], "target_objectives": artifact["target_objectives"]}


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
    return {"source_kind": "candidate_adoption", "source_ref": candidate["candidate_ref"],
            "source_label": artifact["label"],
            "run_ref": run["run_ref"], "accepted_at": run["accepted_at"], "finished_at": run["finished_at"],
            "algorithm": algorithm_facts(artifact, business_fields=business_candidate_fields(artifact, include_evaluations=False)),
            "baseline": baseline_capture(baseline, run["accepted_at"])}
