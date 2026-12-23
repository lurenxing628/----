"""Rebuild exact input and validate stored rows, not the engine completion flag."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, Iterator, List, Mapping, Union

from core.errors import AppError
from core.models.content import StoredJsonCorrupt, same
from core.models.enums import RetentionReason
from core.models.schedule_arrangement import arrangement_row
from core.models.workbench_run_adoption import (
    CandidateAdoptionBlocked,
    CandidateAdoptionEvidence,
    adoption_business_rejection,
)
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.execution.execution_ledger_guard import WIP_ETA_EXPIRED_CODE
from core.services.workbench.facts.candidate_archive import prove_adoption_scope, read_adoption_candidate
from core.services.workbench.facts.candidate_artifact import validated_payload_record
from core.services.workbench.facts.candidate_projection import candidate_origin
from core.services.workbench.facts.candidate_read_source import SavedRun
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.official_scope_coverage import deferral_wording, deferred_official_reasons
from core.services.workbench.facts.plan_closeout import OfficialScopeResult
from core.services.workbench.facts.production_capture import resolve_active_scope
from core.services.workbench.facts.retention import retention_reason
from core.services.workbench.facts.work_freshness import disposition_semantics
from core.services.workbench.facts.zero_duration import PointEventError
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
from .candidate_adoption_storage import AdmissionReads, StaleAdmission, check_admission_current, read_admission_facts
from .card_business import derive_card_business_input, prepare_baseline_fill_seeds
from .input import SelectedScope, prepare_business_input
from .piece_adoption import validate_piece_adoption
from .preflight_facts import LivePreflightFacts

_UNREADABLE = "这次排产的记录读不出来或内容对不上，不能采用，正式计划没有改动。请重新排产后再试。"


def _row_from_task(task, refs, prepared, expected_ids):
    """Validate one permanent task against its admission identity and retention reason.

    ``refs`` gives each operation one ref and a candidate keeps each ref once
    (UNIQUE(candidate_ref, operation_ref)), so no operation can be arranged twice. The saved retention reason must be
    the one the rebuilt admission gives by the generation's rule (``facts/retention``).
    """
    op_id = task["op_id"]
    if (
        task["operation_ref"] != refs.get(op_id)
        or task["retention_reason"]
        != retention_reason(
            prepared.basis_kind_by_op_id[op_id],
            retention_source=prepared.seeds.retention_source_by_op_id[op_id],
        )
        or op_id not in expected_ids
    ):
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
    for row in evidence.payload.schedule_rows:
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


def _ledger_reconciliation_blocked(details: Dict[str, Any], facts: LivePreflightFacts) -> CandidateAdoptionBlocked:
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


@dataclass(frozen=True)
class LoadedAdoption:
    """一次候选采用在一个短读事务里读完的事实（``load_adoption``）：候选记录、它的排产存档（``saved``，含已读进候选存储
    的处置原始行）、保存的安排（只在现场正式计划就是受理时的那份时才读，判为过期的为空）、通过候选自身范围证明
    （``prove_adoption_scope``）得到的存档处置（``scope``）、要排的工序（``ids``）与待料判定（``deferred_reasons``）、
    现场事实与新鲜度复核在读事务里判出的结论和读完的现场事实（``admission``），以及首读之后取的那一次应用钟；之后都不开
    事务在它们上面计算。"""

    candidate_ref: str
    saved: SavedRun
    candidate: Dict[str, Any]
    tasks: List[Dict[str, Any]]
    scope: Mapping[str, Any]
    ids: AbstractSet[int]
    deferred_reasons: Dict[int, str]
    facts: LivePreflightFacts
    admission: Union[StaleAdmission, AdmissionReads]
    evaluated_at: datetime


@dataclass(frozen=True)
class AdmittedAdoption:
    """通过新鲜度复核的一次候选采用（``admit_loaded_adoption``）：现场正式计划、绑定到现场事实的执行投影、所选范围与按这份
    投影判定一次的正式范围（整批结案与合并外协分裂）。"""

    loaded: LoadedAdoption
    baseline: Dict[str, Any]
    projections: AdmittedExecutionProjections
    selection: SelectedScope
    official_scope: OfficialScopeResult

    @property
    def snapshot(self) -> Dict[str, Any]:
        """采用写票绑定的事实：候选、它的排产与现场当前正式计划。"""
        return {
            "candidate_ref": self.loaded.candidate_ref,
            "run_ref": self.loaded.candidate["run_ref"],
            "baseline_ref": self.baseline["plan_ref"],
            "baseline_version": self.baseline["version"],
        }


@contextmanager
def _adoption_rejections() -> Iterator[None]:
    try:
        yield
    except StoredJsonCorrupt as exc:
        # 只有存档 JSON 读不出来这一种存储失败按“不能采用”提示；存档形状损坏与其他存储失败照常 500。
        raise CandidateAdoptionBlocked("candidate_artifact_invalid", _UNREADABLE) from exc
    except (CandidateRunInputError, PointEventError) as exc:
        raise CandidateAdoptionBlocked("candidate_constraint_unproven", CANDIDATE_CONSTRAINT_UNPROVEN) from exc
    except AppError as exc:
        # 与试调采用同一条分类：只有业务上的拒绝按“没有通过完整复核”提示，查询失败等存储与系统错误照常 500。
        if not adoption_business_rejection(exc):
            raise
        raise CandidateAdoptionBlocked("candidate_constraint_unproven", CANDIDATE_CONSTRAINT_UNPROVEN) from exc


def load_adoption(conn, candidate_ref, *, clock: Callable[[], datetime]) -> LoadedAdoption:
    """第一阶段，一个短读事务：读候选存档（``read_adoption_candidate``），在这条首读之后取一次 ``clock``；先证候选自身的
    范围（``prove_adoption_scope``，只读候选存档，候选自身的缺陷先于过期报出，不读保存的安排与任何现场事实），再在现场
    事实的读快照里绑定活跃闭包（``LivePreflightFacts.bind_scope``），按现场判新鲜度并只读之后的复核还要读的现场事实与
    保存的安排（``read_admission_facts``）；无论怎样退出都封存。"""
    with _adoption_rejections():
        store = CandidateStore(conn)
        with store.snapshot():
            saved, candidate = read_adoption_candidate(candidate_ref, store=store)
            evaluated_at = clock()
            scope, ids, deferred_reasons = prove_adoption_scope(saved, candidate)
            with LivePreflightFacts.open(conn) as facts:
                # 现场只读候选所选批次与当前最新正式计划的活跃闭包：异版时的外协分裂诊断也只看这两部分。
                facts.bind_scope(resolve_active_scope(conn, batch_refs=saved.capture["input"].settings["batch_refs"]))
                admission, tasks = read_admission_facts(
                    saved.capture, saved.facts, facts=facts, load_tasks=lambda: store.tasks(candidate_ref)
                )
    return LoadedAdoption(
        candidate_ref, saved, candidate, tasks, scope, ids, deferred_reasons, facts, admission, evaluated_at
    )


def admit_loaded_adoption(loaded: LoadedAdoption) -> AdmittedAdoption:
    """第二阶段第一步，不开事务：兑现第一阶段的新鲜度结论，复核结案闭包、合并外协分裂与范围外保护
    （``check_admission_current``），通过后把执行投影绑定到现场事实。采用预览与提交共用；提交在它通过之后才核写票快照，
    过期的合法旧票照常按过期报出。"""
    saved = loaded.saved
    with _adoption_rejections():
        baseline, projections, selection, official_scope = check_admission_current(
            saved.capture, saved.facts, loaded.admission, facts=loaded.facts
        )
    loaded.facts.bind_execution(projections)
    return AdmittedAdoption(loaded, baseline, projections, selection, official_scope)


def validate_admitted_adoption(admitted: AdmittedAdoption) -> CandidateAdoptionEvidence:
    """第二阶段，不开 SQLite 事务：按受理输入在读完的现场事实上重建业务准备，逐行复核候选安排。"""
    loaded = admitted.loaded
    saved = loaded.saved
    with _adoption_rejections():
        facts = loaded.facts
        try:
            prepared = prepare_business_input(
                saved.capture["input"],
                admitted.projections,
                facts=facts,
                selection=admitted.selection,
                evaluated_at=loaded.evaluated_at,
                baseline_version=admitted.baseline["version"],
                admitted_official_scope=admitted.official_scope,
            )
        except AppError as exc:
            details = exc.details
            if isinstance(details, dict) and details.get("reason") == "execution_ledger_requires_reconciliation":
                raise _ledger_reconciliation_blocked(details, facts) from exc
            raise
        if not same(disposition_semantics(prepared.dispositions), disposition_semantics(loaded.scope)):
            raise CandidateAdoptionBlocked(
                "candidate_disposition_mismatch",
                "排产时的工序范围或前后顺序和现在的记录对不上，不能采用。请重新做排产检查。",
            )
        prepared = _prepare_strategy_card_adoption_input(prepared, tasks=loaded.tasks)
        # 现场处置与归档处置逐行一致，设置就是受理设置（prepared.settings 即 capture["input"].settings），
        # 归档算出的待料判定就是现场的：快照、正式范围核对与持久化直接用这一份。
        refs = {row["op_id"]: row["operation_ref"] for row in prepared.dispositions}
        rows = [_row_from_task(task, refs, prepared, loaded.ids) for task in loaded.tasks]
        payload = validate_adoption_payload(
            prepared, rows, candidate=loaded.candidate, deferred_reasons=loaded.deferred_reasons
        )
        return CandidateAdoptionEvidence(
            loaded.candidate_ref,
            admitted.baseline,
            admitted.snapshot,
            prepared,
            payload,
            deferred_reasons=loaded.deferred_reasons,
            operation_refs=refs,
            run=saved.run,
            capture=saved.capture,
            generation_facts=saved.facts,
            receipt=saved.persisted,
            candidate=loaded.candidate,
            tasks=loaded.tasks,
        )


def validate_adoption(conn, candidate_ref, *, clock: Callable[[], datetime]) -> CandidateAdoptionEvidence:
    """采用预览的完整复核：第一阶段短读事务读完事实（``load_adoption``），第二阶段不开事务复核新鲜度
    （``admit_loaded_adoption``）与完整业务（``validate_admitted_adoption``）。"""
    return validate_admitted_adoption(admit_loaded_adoption(load_adoption(conn, candidate_ref, clock=clock)))


def validate_adoption_payload(prepared, rows, *, candidate, deferred_reasons):
    """``deferred_reasons`` maps each operation ``prepared`` leaves pending for material to its deferral reason (the
    adoption check's one ``material_deferred_reasons``): the last official plan's operations among them are the
    official scope gaps it names by reason. ``rows`` are the candidate's saved arrangements; the validated payload
    arranges exactly what ``prepared`` allows, checked once
    (``require_adoption_schedule_scope``): a piece scope inside its proof, any other after its saved record."""
    if prepared.piece_scope is not None:
        payload = validate_piece_adoption(prepared=prepared, payload=rows)
        _check_artifact_payload(candidate, payload.scheduled_op_ids)
    else:
        payload = validate_adoption_constraints(prepared, rows)
        _check_artifact_payload(candidate, payload.scheduled_op_ids)
        require_adoption_schedule_scope(prepared, payload)
    # 有效范围已覆盖底盘批次；上一版正式计划已排的工序若本次按工序齐套转待料，仍不得正式采用。
    deferred_official = deferred_official_reasons(prepared.active_official_op_ids, deferred_reasons)
    if deferred_official:
        cause, remedy = deferral_wording(deferred_official.values())
        raise CandidateAdoptionBlocked(
            "official_scope_not_covered",
            f"上一版正式计划已排的 {len(deferred_official)} 道工序本次{cause}暂未安排，"
            f"这个候选方案只能查看、不能采用，正式计划没有改动。请{remedy}后重新排产。",
        )
    return payload


def _check_artifact_payload(candidate, scheduled_op_ids):
    # 安排明细已在任务账本里逐行核对，这里按存档的同一份记录核对验证出的已排工序。
    if not same(candidate["artifact"]["validated_payload"], validated_payload_record(scheduled_op_ids)):
        raise CandidateAdoptionBlocked("candidate_artifact_invalid", "候选验证记录与明细不一致。")
