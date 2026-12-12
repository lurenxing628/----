"""Admission prepares in a read snapshot and holds the write lock only to insert. Query and restart recovery never
rerun work."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_command import (
    WorkbenchCommandOutcome,
    WorkbenchCommandRejected,
)
from core.models.workbench_run_candidate import MAX_FACT_BYTES
from core.models.workbench_run_job import AdmittedPreflightInput, validate_run_ref
from core.services.workbench.command_prefetch import FactsChanged, write_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.candidate_projection import index_dispositions
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.decision_read_model import prepare_admission_read_model
from core.services.workbench.facts.decision_read_models import public_job_status
from core.services.workbench.facts.run_input_codec import PreparedExecutionArchive
from core.services.workbench.history_entries.writer import insert_admitted_run_entry, prepare_run_admitted_entry
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.workbench_run_repo import WorkbenchRunRepository, encode_admission_read_model

from .input_admission import PreparedAdmission, prepare_candidate_admission
from .preflight import PreparedPreflight
from .preflight_facts import PreflightFacts
from .preflight_result import present_reason


@dataclass(frozen=True)
class AdmittedRun:
    """One checked preflight's new run, prepared outside the write lock: its identity and every stored column
    already encoded (the job row, the admission read model and the history entry)."""
    run_ref: str
    accepted_at: str
    normalized_input_json: str
    revisions_json: str
    conditions_archive_json: str
    execution_json: str
    dispositions_json: str
    encoded_read_model: Tuple[str, ...]
    history_row: Tuple[Any, ...]


def _admitted_fact_text(text):
    """读取时 ``CandidateStore.capture`` 按同一上限核验每份受理原件；超限的原件受理后再也读不出，所以受理前就按最终字节数拒绝。"""
    if len(text.encode("utf-8")) > MAX_FACT_BYTES:
        raise WorkbenchCommandRejected(
            "candidate_capacity_exceeded",
            "这次排产涉及的现场资料超过单次保存上限，排产没有开始。请缩小批次范围后重新检查。",
            413,
        )
    return text


def read_run_head(conn, run_ref):
    """The run head on a fresh read; ``run_ref`` is a dispatched run the host admitted."""
    with TransactionManager(conn).transaction():
        row = WorkbenchRunRepository(conn).head(run_ref)
        if row is None:
            raise WorkbenchCommandRejected("entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404)
        return row


def admit_input_ref(input_ref: Any) -> str:
    if type(input_ref) is not str or not input_ref or len(input_ref) > 256:
        raise WorkbenchCommandRejected("invalid_input", "这份排产检查结果已失效，排产没有开始。请重新做一次排产检查。", 400)
    return input_ref


class WorkbenchRunService:
    def __init__(self, conn, *, integration_enabled=False,
                 input_resolver: Callable[..., PreparedPreflight],
                 input_admitter: Callable[[str], AdmittedPreflightInput],
                 context_factory,
                 context_admitter, clock: Callable[[], datetime]):
        self.conn = conn
        self.repo = WorkbenchRunRepository(conn)
        self.integration_enabled = integration_enabled is True
        self.input_resolver = input_resolver
        self.input_admitter = input_admitter
        self.context_factory = context_factory
        self.context_admitter = context_admitter
        self.clock = clock

    def _resolve(self, admitted_input: AdmittedPreflightInput, now: datetime) -> PreparedAdmission:
        with PreflightFacts.open(self.conn) as facts:
            prepared = self.input_resolver(
                self.conn, admitted_input, facts=facts, material_day=now.date().isoformat(), evaluated_at=now
            )
            if not prepared.data["blockers"]:
                admission = prepare_candidate_admission(prepared=prepared)
            else:
                admission = PreparedAdmission(preflight=prepared, business_input=None, issues=())
            return admission

    def _require_unused_input(self, input_ref: str) -> None:
        """永久消费事实先于现场重查：同一张已开始过排产的检查结果，预览与提交都在这里按同一原因拒绝。"""
        if self.repo.input_admitted(input_ref):
            raise WorkbenchCommandRejected(
                "input_already_used", "这份检查结果已经开始过排产，请重新检查后再开始下一次。"
            )

    def _prepare_admission(self, admission, input_ref, request_key, now: datetime):
        prepared = admission.preflight
        business = admission.business_input
        run_ref = new_ref()
        accepted_at = now.isoformat(timespec="microseconds")
        revisions = prepared.capture.revisions_record()
        busy_refs = [
            ref
            for ref, row in prepared.execution_projections.by_ref.items()
            if row.execution_state != "unreported"
        ]
        archive = prepared.capture.scoped_archive(
            prepared.run_input.settings["batch_refs"],
            baseline_version=prepared.baseline["version"],
            busy_operation_refs=busy_refs,
        )
        execution_by_ref = {
            ref: row.to_dict() for ref, row in prepared.execution_projections.by_ref.items()
        }
        execution = list(execution_by_ref.values())
        revisions_json = content_text(revisions)
        conditions_archive_json = _admitted_fact_text(content_text(archive))
        execution_json = _admitted_fact_text(canonical_json(execution))
        capture = {
            "run_ref": run_ref,
            "input": prepared.run_input,
            "revisions": revisions,
            "facts": archive,
            "execution": execution,
            "run_options": prepared.run_options,
        }
        facts = GenerationFacts(
            capture,
            admitted_execution=PreparedExecutionArchive(
                execution_by_ref, prepared.execution_projections.plan_identity
            ),
        )
        dispositions_json = _admitted_fact_text(canonical_json(business.dispositions))
        disposition = index_dispositions(business.dispositions)
        official = read_decision_baseline(capture, facts, disposition)
        head = {"run_ref": run_ref, "request_key": request_key, "input_ref": input_ref,
                "accepted_at": accepted_at, "state": "queued",
                "executor_ref": None, "started_at": None, "finished_at": None,
                "error_json": None}
        read_model = prepare_admission_read_model(head, capture, official, facts=facts, disposition=disposition,
                                                  active_official_op_ids=business.active_official_op_ids,
                                                  closed_out_op_ids=business.closed_out_op_ids)
        return AdmittedRun(
            run_ref, accepted_at, canonical_json(prepared.run_input.settings),
            revisions_json, conditions_archive_json, execution_json, dispositions_json,
            encode_admission_read_model(read_model),
            prepare_run_admitted_entry(head=head, accepted=now, baseline=facts.baseline),
        )

    def _reasons(self, admission):
        reasons = [
            *admission.preflight.data["blockers"],
            *(present_reason(item) for item in admission.issues),
        ]
        if not self.integration_enabled:
            reasons.append(present_reason({
                "code": "run_worker_not_connected",
                "message": "排产功能尚未开通，这次排产不能开始。请联系维护人员。",
            }))
        return reasons

    def preview(self, admitted_input: AdmittedPreflightInput, *, now: datetime):
        """Separate authorization preview at ``now``, the request's one clock reading; an ordinary preflight never
        authorizes writes. ``admitted_input`` is the already-admitted preflight token."""
        input_ref = admitted_input.input_ref
        with TransactionManager(self.conn).transaction():
            self._require_unused_input(input_ref)
            admission = self._resolve(admitted_input, now)
            prepared = admission.preflight
            settings, data = prepared.run_input.settings, prepared.data
            reasons = self._reasons(admission)
            context = {"write_token": None, "expires_at": None,
                       "capabilities": {"scheduling.run": False}, "blocked_reasons": reasons}
            if not reasons:
                # 不可变的 input_ref 已唯一绑定 normalized_input 与检查指纹，写票只绑定 input_ref。
                context = self.context_factory(
                    input_ref, ["scheduling.run"], {"input_ref": input_ref}, max_expires_at=admitted_input.expires_at
                )
            return {"input_ref": input_ref, "normalized_input": settings, "write_context": context,
                    "run_options": prepared.run_options,
                    "calendar_check": data["calendar_check"], "warnings": data["warnings"]}

    def accept(self, input_ref, write_token, request_key):
        input_ref = admit_input_ref(input_ref)
        commands = WorkbenchCommandService(self.conn)
        command = {"request_key": request_key, "action": "scheduling.run", "context_ref": input_ref,
                   "normalized_input": {"input_ref": input_ref}}
        # One moment admits this run: its preflight material day and its accepted_at.
        moment = []

        def prepare_from_input(admitted_input: AdmittedPreflightInput) -> AdmittedRun:
            if not moment:
                moment.append(self.clock())
            now = moment[0]
            admission = self._resolve(admitted_input, now)
            if self._reasons(admission):
                raise WorkbenchCommandRejected("constraint_conflict", "排产检查还有缺资料的项，这次排产没有开始。请先按上面列出的项补齐。")
            return self._prepare_admission(admission, input_ref, request_key, now)

        def admit_ticket():
            # 查过永久回执之后、核写票与现场重查之前，检查票先纯内存准入：过期即 409 snapshot_stale。
            admitted_input = self.input_admitter(input_ref)
            ticket = self.context_admitter(write_token, input_ref, "scheduling.run")
            if not self.integration_enabled:
                raise WorkbenchCommandRejected("run_worker_not_connected", "排产功能尚未开通，这次排产没有开始。请联系维护人员。", 503)
            return admitted_input, ticket

        def prefetch(admitted):
            """锁外在读快照里做完受理检查与全部准备（含各列编码）并记下库版本；``admitted`` 是 Step 0 准入的检查票与写票。"""
            admitted_input, _ticket = admitted
            with TransactionManager(self.conn).transaction():
                self._require_unused_input(input_ref)
                return prepare_from_input(admitted_input), write_stamp(self.conn)

        def guard(prefetched, admitted):
            # 库自锁外读快照起未变时，prefetch 刚过的 _require_unused_input 仍成立；
            # 若库已变（含并发请求先用掉同一 input_ref），层 ② 永久禁令必须先于层 ③ 核票拒绝 input_already_used。
            _prefetched_input, ticket = admitted
            unchanged = write_stamp(self.conn) == prefetched.stamp
            if not unchanged:
                self._require_unused_input(input_ref)
            # 锁内重新准入检查票：等锁期间到期即 409 snapshot_stale。
            admitted_input = self.input_admitter(input_ref)
            ticket.confirm_live()
            if unchanged:
                return prefetched.value
            if not prefetched.final:
                raise FactsChanged()
            return prepare_from_input(admitted_input)

        def mutate(admitted_run):
            ref = self.repo.insert(
                request_key=request_key,
                input_ref=input_ref,
                normalized_input_json=admitted_run.normalized_input_json,
                revisions_json=admitted_run.revisions_json,
                conditions_archive_json=admitted_run.conditions_archive_json,
                execution_json=admitted_run.execution_json,
                dispositions_json=admitted_run.dispositions_json,
                now=admitted_run.accepted_at,
                run_ref=admitted_run.run_ref,
            )
            self.repo.insert_admission_read_model(ref, admitted_run.encoded_read_model)
            insert_admitted_run_entry(self.conn, admitted_run.history_row)
            return WorkbenchCommandOutcome("committed", {"run_ref": ref})

        result = commands.execute_prefetched(
            **command,
            admit_ticket=admit_ticket,
            prefetch=prefetch,
            guard=guard,
            mutate=mutate,
        )
        return self._accepted(result)

    @staticmethod
    def _accepted(result):
        return {
            "ok": True,
            "result": "accepted",
            "run_ref": result["data"]["run_ref"],
            "receipt_ref": result["receipt_ref"],
            "replayed": result["replayed"],
        }

    def get(self, run_ref):
        validate_run_ref(run_ref)
        with TransactionManager(self.conn).transaction():
            row = self.repo.status(run_ref)
            if row is None:
                raise WorkbenchCommandRejected("entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404)
            return public_job_status(row)
