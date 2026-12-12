"""Rebuild exact input and validate stored rows, not the engine completion flag."""

from datetime import datetime
from typing import Any, Dict

from core.errors import AppError
from core.models.content import StoredJsonCorrupt, same
from core.models.enums import RetentionReason
from core.models.workbench_run_adoption import (
    CandidateAdoptionBlocked,
    CandidateAdoptionEvidence,
    adoption_business_rejection,
)
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.scheduler.execution.execution_ledger_guard import WIP_ETA_EXPIRED_CODE
from core.services.scheduler.run.schedule_payload_contract import arrangement_row
from core.services.workbench.facts.candidate_archive import load_adoption_candidate
from core.services.workbench.facts.candidate_artifact import validated_payload_record
from core.services.workbench.facts.candidate_projection import candidate_origin
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.official_scope_coverage import deferral_wording, deferred_official_reasons
from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope
from core.services.workbench.facts.retention import retention_reason
from core.services.workbench.facts.work_freshness import disposition_semantics
from core.services.workbench.plan.official_persistence import (
    build_task_snapshot,
    build_work_snapshot,
    generation_resource,
)
from core.shared.strict_json import canonical_json

from .candidate_adoption_constraints import (
    CANDIDATE_CONSTRAINT_UNPROVEN,
    require_adoption_schedule_scope,
    validate_adoption_constraints,
)
from .candidate_adoption_storage import check_admission_current
from .compute import derive_card_business_input, prepare_baseline_fill_seeds
from .input import prepare_business_input
from .piece_adoption import validate_piece_adoption
from .preflight_facts import PreflightFacts

_UNREADABLE = "这次排产的记录读不出来或内容对不上，不能采用，正式计划没有改动。请重新排产后再试。"


def _row_from_task(task, refs, prepared, expected_ids):
    """Validate one permanent task against its admission identity and retention reason.

    ``refs`` gives each operation one ref and a candidate keeps each ref once
    (UNIQUE(candidate_ref, operation_ref)), so no operation can be arranged twice. The saved retention reason must be
    the one the rebuilt admission gives by the generation's rule (``facts/retention``).
    """
    op_id = task["op_id"]
    if (task["operation_ref"] != refs.get(op_id)
            or task["retention_reason"] != retention_reason(
                prepared.basis_kind_by_op_id[op_id],
                retention_source=prepared.seeds.retention_source_by_op_id[op_id],
            )
            or op_id not in expected_ids):
        raise CandidateAdoptionBlocked("candidate_artifact_invalid", "候选行、原始工序身份或保留原因记录不一致。")
    return arrangement_row(task)


def _recorded_work(generation_facts, ref, op_id) -> Dict[str, Any]:
    """What one admitted operation records of its work at generation: the archived operation ``ref`` names (it must
    be ``op_id``, ``GenerationFacts.operation``), its batch, its execution target, its type and its supplier."""
    op_archive = generation_facts.operation(ref, op_id)
    op_type = generation_facts.operation_type_labels(op_archive["op_type_id"])
    return {
        "operation": op_archive,
        "batch": generation_facts.related("Batches", op_archive["batch_id"]),
        "execution": generation_facts.execution[ref],
        "quantity_basis": "run_admission",
        "op_type_ref": op_type["process_type_ref"],
        "op_type_label": op_type["process_type_label"],
        "supplier": generation_resource(generation_facts, "supplier", op_archive["supplier_id"]),
    }


def adoption_provenance_and_snapshots(evidence: CandidateAdoptionEvidence):
    """The official provenance and task snapshots a candidate adoption persists, built once after its ticket's
    snapshot is confirmed, from the run archive its check read in the same transaction. Every arranged task records
    its work and resources (``build_task_snapshot``), every operation the stage plan leaves pending for material
    (``deferred_reasons``) its work (``build_work_snapshot``), both from the same generation facts."""
    run, generation_facts, refs = evidence.run, evidence.generation_facts, evidence.operation_refs
    origin = candidate_origin(evidence.candidate, run, generation_facts.baseline)
    base_meta = origin["baseline"]
    provenance = {
        "source_kind": "candidate_adoption",
        "source_ref": evidence.candidate_ref,
        "source_label": origin["source_label"],
        "run_ref": run["run_ref"],
        "draft_ref": None,
        "accepted_at": run["accepted_at"],
        "finished_at": run["finished_at"],
        "algorithm_json": canonical_json(origin["algorithm"]),
        "baseline_version": base_meta["version"],
        "baseline_ref": base_meta["baseline_ref"],
        "baseline_kind": base_meta["kind"],
        "baseline_captured_at": base_meta["captured_at"],
        "baseline_captured_task_count": base_meta["captured_task_count"],
        "operation_effort": evidence.receipt.operation_effort_for(evidence.candidate_ref),
    }
    task_snapshots = {}
    for row in evidence.outcome.validated_payload.schedule_rows:
        task_snapshots[row.op_id] = build_task_snapshot(
            **_recorded_work(generation_facts, refs[row.op_id], row.op_id),
            machine=generation_resource(generation_facts, "machine", row.machine_id),
            operator=generation_resource(generation_facts, "operator", row.operator_id),
        )
    for op_id in evidence.deferred_reasons:
        task_snapshots[op_id] = build_work_snapshot(**_recorded_work(generation_facts, refs[op_id], op_id))
    return provenance, task_snapshots


def _prepare_strategy_card_adoption_input(prepared, *, tasks):
    """候选按原槽保留的底盘工序就是任务账本里 ``baseline_fill`` 的那些：A 卡是扣除暂停让机释放闭包（遇执行硬锚截断）
    后的闭合底盘集合，B 卡是按生成时切点闭合且通过发布复核的子集，复用 B 的 C 继承同一份。把它们恢复成原槽保留种子后走
    同一套采用校验，原槽、身份、执行前序、停机、班次、人机与点见证由采用现场逐槽核对；没有这类保留的普通候选与独立 C 直接
    消费硬底。"""
    baseline_fill = frozenset(
        task["op_id"] for task in tasks if task["retention_reason"] == RetentionReason.BASELINE_FILL.value
    )
    if not baseline_fill:
        return prepared
    plan_rows = prepared.facts.active_chassis_scope(prepared.baseline_version).plan_rows
    bf_seeds = prepare_baseline_fill_seeds(prepared, baseline_fill, plan_rows=plan_rows)
    return derive_card_business_input(prepared, baseline_fill_seeds=bf_seeds)


def _ledger_reconciliation_blocked(details: Dict[str, Any], facts: PreflightFacts) -> CandidateAdoptionBlocked:
    ops_by_id = facts.capture.index("BatchOperations", "id")
    blocked_items = details["blocked_items"]
    conflicts = [
        facts.public_issue(
            {"code": item["code"], "message": item["message"], "severity": "blocker"},
            ops_by_id[item["op_id"]],
        )
        for item in blocked_items
    ]
    first_eta = next((item for item in blocked_items if item["code"] == WIP_ETA_EXPIRED_CODE), None)
    if first_eta is not None:
        return CandidateAdoptionBlocked(WIP_ETA_EXPIRED_CODE, first_eta["message"], conflicts=conflicts)
    return CandidateAdoptionBlocked("candidate_constraint_unproven", CANDIDATE_CONSTRAINT_UNPROVEN, conflicts=conflicts)


def validate_adoption(conn, candidate_ref, *, evaluated_at: datetime) -> CandidateAdoptionEvidence:
    try:
        store = CandidateStore(conn)
        with store.snapshot():
            run, candidate, receipt, scope, tasks, capture, ids, generation_facts, deferred_reasons = (
                load_adoption_candidate(candidate_ref, store=store)
            )
            current_capture = ProductionFactsCapture(conn)
            # 现场只读候选所选批次与当前最新正式计划的活跃闭包：异版时的外协分裂诊断也只看这两部分。
            current_capture.bind_scope(resolve_active_scope(conn, batch_refs=capture["input"].settings["batch_refs"]))
            with PreflightFacts.open(conn, capture=current_capture) as facts:
                baseline, projections, selection, closeout_by_batch = check_admission_current(
                    capture, generation_facts, facts=facts, tasks=tasks
                )
                facts.bind_execution_projections(projections)
                try:
                    prepared = prepare_business_input(
                        capture["input"],
                        projections,
                        facts=facts,
                        selection=selection,
                        evaluated_at=evaluated_at,
                        baseline=baseline,
                        include_efforts=True,
                        closeout_by_batch=closeout_by_batch,
                    )
                except AppError as exc:
                    details = exc.details
                    if isinstance(details, dict) and details.get("reason") == "execution_ledger_requires_reconciliation":
                        raise _ledger_reconciliation_blocked(details, facts) from exc
                    raise
                if not same(disposition_semantics(prepared.dispositions), disposition_semantics(scope)):
                    raise CandidateAdoptionBlocked("candidate_disposition_mismatch", "排产时的工序范围或前后顺序和现在的记录对不上，不能采用。请重新做排产检查。")
                prepared = _prepare_strategy_card_adoption_input(prepared, tasks=tasks)
                # 现场处置与归档处置逐行一致，设置就是受理设置（prepared.settings 即 capture["input"].settings），
                # 归档算出的待料判定就是现场的：快照、正式范围核对与持久化直接用这一份。
                refs = {row["op_id"]: row["operation_ref"] for row in prepared.dispositions}
                rows = [_row_from_task(task, refs, prepared, ids) for task in tasks]
                outcome = validate_adoption_payload(
                    prepared, rows, candidate=candidate, deferred_reasons=deferred_reasons
                )
                snapshot = {
                    "candidate_ref": candidate_ref,
                    "run_ref": candidate["run_ref"],
                    "baseline_ref": baseline["plan_ref"],
                    "baseline_version": baseline["version"],
                }
                return CandidateAdoptionEvidence(
                    candidate_ref,
                    baseline,
                    snapshot,
                    prepared,
                    outcome,
                    deferred_reasons=deferred_reasons,
                    operation_refs=refs,
                    run=run,
                    capture=capture,
                    generation_facts=generation_facts,
                    receipt=receipt,
                    candidate=candidate,
                    tasks=tasks,
                )
    except StoredJsonCorrupt as exc:
        # 只有存档 JSON 读不出来这一种存储失败按“不能采用”提示；存档形状损坏与其他存储失败照常 500。
        raise CandidateAdoptionBlocked("candidate_artifact_invalid", _UNREADABLE) from exc
    except CandidateRunInputError as exc:
        raise CandidateAdoptionBlocked("candidate_constraint_unproven", CANDIDATE_CONSTRAINT_UNPROVEN) from exc
    except AppError as exc:
        # 与试调采用同一条分类：只有业务上的拒绝按“没有通过完整复核”提示，查询失败等存储与系统错误照常 500。
        if not adoption_business_rejection(exc):
            raise
        raise CandidateAdoptionBlocked("candidate_constraint_unproven", CANDIDATE_CONSTRAINT_UNPROVEN) from exc


def validate_adoption_payload(prepared, payload, *, candidate, deferred_reasons):
    """``deferred_reasons`` maps each operation ``prepared`` leaves pending for material to its deferral reason (the
    adoption check's one ``material_deferred_reasons``): the last official plan's operations among them are the
    official scope gaps it names by reason. The payload arranges exactly what ``prepared`` allows, checked once
    (``require_adoption_schedule_scope``): a piece scope inside its proof, any other after its saved record."""
    if prepared.piece_scope is not None:
        outcome = validate_piece_adoption(prepared=prepared, payload=payload)
        _check_artifact_payload(candidate, outcome.validated_payload)
    else:
        outcome = validate_adoption_constraints(prepared, payload)
        _check_artifact_payload(candidate, outcome.validated_payload)
        require_adoption_schedule_scope(prepared, outcome.validated_payload)
    # 有效范围已覆盖底盘批次；上一版正式计划已排的工序若本次按工序齐套转待料，仍不得正式采用。
    deferred_official = deferred_official_reasons(prepared.active_official_op_ids, deferred_reasons)
    if deferred_official:
        cause, remedy = deferral_wording(deferred_official.values())
        raise CandidateAdoptionBlocked(
            "official_scope_not_covered",
            f"上一版正式计划已排的 {len(deferred_official)} 道工序本次{cause}暂未安排，"
            f"这个候选方案只能查看、不能采用，正式计划没有改动。请{remedy}后重新排产。",
        )
    return outcome


def _check_artifact_payload(candidate, payload):
    # 安排明细已在任务账本里逐行核对，这里按存档的同一份键表核对其余验证记录。
    if not same(candidate["artifact"]["validated_payload"], validated_payload_record(payload)):
        raise CandidateAdoptionBlocked("candidate_artifact_invalid", "候选验证记录与明细不一致。")
