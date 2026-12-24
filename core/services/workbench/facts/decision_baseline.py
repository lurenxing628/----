"""An admission's latest official plan arrangements for its permanent operations."""

from typing import Any, Dict, cast

from core.models.enums import AdoptionSourceKind
from core.models.workbench_run_candidate import reference

from .candidate_baseline import AdmissionBaseline


def _official_source(admission, version):
    # 版本 version 就是归档 ScheduleHistory 的最新一版（official_baseline_and_history），头行已一次定位；
    # plan_ref 与 source_kind 值域均由表 CHECK 约束在写侧保证、原值在读快照捕获，validate_production_archive 核对结构、列集、行宽与修订。
    history = cast(Dict[str, Any], admission.facts.baseline_history)
    source_kind = history["source_kind"]
    candidate_ref = None
    run_ref = None
    scenario_ref = None
    draft_ref = None
    if source_kind == AdoptionSourceKind.CANDIDATE_ADOPTION.value:
        candidate_ref = reference(history["source_ref"], stored=True)
        run_ref = reference(history["run_ref"], stored=True)
    else:
        scenario_ref = reference(history["source_ref"], stored=True)
        if history["draft_ref"] is not None:
            draft_ref = reference(history["draft_ref"], stored=True)
    return {
        "version": version,
        "plan_ref": admission.baseline["plan_ref"],
        "source_kind": source_kind,
        "source_candidate_ref": candidate_ref,
        "source_run_ref": run_ref,
        "source_scenario_ref": scenario_ref,
        "source_draft_ref": draft_ref,
        "history_record": history,
    }


def _task(admission, row, plan_ref):
    labels = admission.facts.baseline_operation_labels(row)
    segment = admission.segment(row)
    execution = labels["execution_at_generation"]
    if execution is not None:
        saved = admission.facts.execution[row["operation_ref"]]
        execution = {
            **execution,
            **{
                key: saved[key]
                for key in (
                    "first_actual_start",
                    "confirmed_finish",
                    "unknown_record_count",
                    "records_complete",
                    "quantity_complete",
                    "completion_basis",
                )
            },
        }
    return {
        **labels,
        **segment,
        "execution_at_generation": execution,
        # retention_reason 值域由表 CHECK 约束在写侧保证、原值在读快照捕获；validate_production_archive 负责归档结构、列集、行宽与修订。
        "retention_reason": row["retention_reason"],
        "plan_ref": plan_ref,
        "task_ref": row["task_ref"],
        "official_version": row["version"],
        "basis_kind": row["basis_kind"],
    }


def _effort_source(source):
    value = {"plan_ref": source["plan_ref"], "version": source["version"]}
    if source["source_kind"] == AdoptionSourceKind.CANDIDATE_ADOPTION.value:
        return {
            **value,
            "kind": "run",
            "run_ref": source["source_run_ref"],
            "candidate_ref": source["source_candidate_ref"],
        }
    return {**value, "kind": "trial", "scenario_ref": source["source_scenario_ref"]}


def _official_identity(admission):
    baseline, version = admission.baseline, admission.baseline["version"]
    return {
        "kind": "admission_official",
        "baseline_ref": baseline["plan_ref"],
        "plan_ref": baseline["plan_ref"],
        "version": version,
        "label": "排产时的正式计划 v" + str(version) if version is not None else "排产时无正式计划",
        "state": "available" if version is not None else "absent",
        "source_candidate_ref": None,
        "source_run_ref": None,
    }


def _operation_standard(row, evidence_source, *, remaining_quantity):
    """The work standard the baseline version froze for one operation it answers for, from its ``Schedule`` or
    ``ScheduleDeferredOperations`` row: its source, standard work (microseconds), target quantity and the
    ``remaining_quantity`` it froze. A deferred operation was never arranged, so it froze none (None)."""
    return {
        "operation": {"source": row["source"], "setup_us": row["setup_us"], "unit_us": row["unit_us"]},
        "execution": {"target_quantity": row["quantity"], "remaining_quantity": remaining_quantity},
        "evidence_source": evidence_source,
    }


def read_decision_baseline(capture, facts, disposition):
    """Project a verified admission directly from the baseline version's own archive: its ScheduleHistory, Schedule,
    ScheduleVersionBatches and ScheduleDeferredOperations."""
    admission = AdmissionBaseline(capture, facts, disposition)
    version = admission.baseline["version"]
    identity = _official_identity(admission)
    if version is None:
        return {
            "identity": identity,
            "tasks": [],
            "task_intervals": {},
            "segments_by_row": {},
            "source_states": [],
            "deferred_operation_refs": [],
            "operation_efforts": {},
            "operation_standards": {},
        }
    # 基线版本自身的排程行已由 AdmissionBaseline 按工序永久编号绑好（admission.by_operation）；待料工序是这一版自有的
    # ScheduleDeferredOperations（版本归档，按工序永久编号）。两条采用写入口都只把准入放行的工序写成排程行、把等料跳过的
    # 工序写成待料工序，两者互斥。
    source = _official_source(admission, version)
    deferred = admission.facts.baseline_archive.deferred
    efforts = admission.facts.history_documents(source["history_record"]).operation_effort
    effort_source = _effort_source(source)
    effort_by_ref, standards_by_ref, tasks = {}, {}, []
    for ref, row in admission.by_operation.items():
        effort = None if efforts is None else efforts.get(ref)
        if effort is not None:
            effort_by_ref[ref] = {
                "effort": effort,
                "evidence_source": effort_source,
                "batch_id": row["batch_id"],
                "piece_id": row["piece_id"],
            }
        standards_by_ref[ref] = _operation_standard(row, effort_source, remaining_quantity=row["remaining_quantity"])
        tasks.append(_task(admission, row, source["plan_ref"]))
    for ref, row in deferred.items():
        standards_by_ref[ref] = _operation_standard(row, effort_source, remaining_quantity=None)
    tasks.sort(key=lambda row: (row["operation_ref"], row["row_ref"]))
    identity.update(
        {
            "source_candidate_ref": source["source_candidate_ref"],
            "source_run_ref": source["source_run_ref"],
        }
    )
    source_state = {
        "plan_ref": source["plan_ref"],
        "version": version,
        "source_kind": "workbench_" + source["source_kind"],
        "source_candidate_ref": source["source_candidate_ref"],
        "source_run_ref": source["source_run_ref"],
        "source_scenario_ref": source["source_scenario_ref"],
        "source_draft_ref": source["source_draft_ref"],
    }
    return {
        "identity": identity,
        "tasks": tasks,
        "task_intervals": admission.segment_intervals,
        "segments_by_row": admission.segments_by_row,
        "source_states": [source_state],
        "deferred_operation_refs": sorted(deferred),
        "operation_efforts": effort_by_ref,
        "operation_standards": standards_by_ref,
    }
