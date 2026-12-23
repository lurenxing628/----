"""Admission reads its facts in a short read transaction, prepares with no transaction open and holds the write lock only
to insert. Query and restart recovery never rerun work."""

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
from core.services.workbench.command_prefetch import run_with_stamp_retry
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
from .preflight import LoadedPreflight, PreparedPreflight
from .preflight_facts import LivePreflightFacts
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
            raise WorkbenchCommandRejected(
                "entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404
            )
        return row


def admit_input_ref(input_ref: Any) -> str:
    if type(input_ref) is not str or not input_ref or len(input_ref) > 256:
        raise WorkbenchCommandRejected(
            "invalid_input", "这份排产检查结果已失效，排产没有开始。请重新做一次排产检查。", 400
        )
    return input_ref


class WorkbenchRunService:
    def __init__(
        self,
        conn,
        *,
        integration_enabled=False,
        input_loader: Callable[..., LoadedPreflight],
        input_resolver: Callable[..., PreparedPreflight],
        input_admitter: Callable[[str], AdmittedPreflightInput],
        context_factory,
        context_admitter,
        clock: Callable[[], datetime],
    ):
        self.conn = conn
        self.repo = WorkbenchRunRepository(conn)
        self.integration_enabled = integration_enabled is True
        self.input_loader = input_loader
        self.input_resolver = input_resolver
        self.input_admitter = input_admitter
        self.context_factory = context_factory
        self.context_admitter = context_admitter
        self.clock = clock

    def _load(
        self, admitted_input: AdmittedPreflightInput, moment: Callable[[], datetime]
    ) -> Tuple[LoadedPreflight, datetime]:
        """第一阶段（短读事务）：先按永久消费拒绝已用过的检查票，在这条首读之后取一次 ``moment``（受理是应用钟，受理时刻与
        物料日同源；授权预览是请求入口取的那一次），再读完续用检查要用的事实；退出即封存。"""
        with LivePreflightFacts.open(self.conn) as facts:
            self._require_unused_input(admitted_input.input_ref)
            now = moment()
            loaded = self.input_loader(self.conn, admitted_input, facts=facts)
        return loaded, now

    def _resolve(
        self, loaded: LoadedPreflight, admitted_input: AdmittedPreflightInput, now: datetime
    ) -> PreparedAdmission:
        """第二阶段，不开事务：重做续用检查，没有阻断再做受理的业务准备。"""
        prepared = self.input_resolver(loaded, admitted_input, material_day=now.date().isoformat(), evaluated_at=now)
        if prepared.blockers:
            return PreparedAdmission(preflight=prepared, business_input=None, issues=())
        return prepare_candidate_admission(prepared=prepared)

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
        ledger = prepared.preflight_facts.ledger
        busy_refs = [
            ref for ref, row in prepared.execution_projections.by_ref.items() if row.execution_state != "unreported"
        ]
        # 忙工序随检查算出的执行范围而定，所在批次取它们执行事实随读的台账工序行：闭包之外的忙工序所在批次切片在同一
        # 标记补读，归档本身不开事务。
        busy_operations = {ref: row["batch_id"] for ref, row in ledger.reader.operation_rows(ledger, busy_refs).items()}
        targets = prepared.preflight_facts.read_at_stamp(
            lambda: prepared.capture.prepare_scoped_archive(
                prepared.run_input.settings["batch_refs"],
                baseline_version=prepared.baseline_version,
                busy_operations=busy_operations,
            )
        )
        archive = prepared.capture.scoped_archive(targets)
        execution_by_ref = {ref: row.to_dict() for ref, row in prepared.execution_projections.by_ref.items()}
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
            admitted_execution=PreparedExecutionArchive(execution_by_ref, prepared.execution_projections.plan_identity),
        )
        dispositions_json = _admitted_fact_text(canonical_json(business.dispositions))
        disposition = index_dispositions(business.dispositions)
        official = read_decision_baseline(capture, facts, disposition)
        head = {
            "run_ref": run_ref,
            "request_key": request_key,
            "input_ref": input_ref,
            "accepted_at": accepted_at,
            "state": "queued",
            "executor_ref": None,
            "started_at": None,
            "finished_at": None,
            "error_json": None,
        }
        read_model = prepare_admission_read_model(
            head,
            capture,
            official,
            facts=facts,
            disposition=disposition,
            active_official_op_ids=business.active_official_op_ids,
            closed_out_op_ids=business.closed_out_op_ids,
        )
        return AdmittedRun(
            run_ref,
            accepted_at,
            canonical_json(prepared.run_input.settings),
            revisions_json,
            conditions_archive_json,
            execution_json,
            dispositions_json,
            encode_admission_read_model(read_model),
            prepare_run_admitted_entry(head=head, accepted=now, baseline=facts.baseline),
        )

    def _reasons(self, admission):
        reasons = [
            *admission.preflight.blockers,
            *(present_reason(item) for item in admission.issues),
        ]
        if not self.integration_enabled:
            reasons.append(
                present_reason(
                    {
                        "code": "run_worker_not_connected",
                        "message": "排产功能尚未开通，这次排产不能开始。请联系维护人员。",
                    }
                )
            )
        return reasons

    def preview(self, admitted_input: AdmittedPreflightInput, *, now: datetime):
        """Separate authorization preview at ``now``, the request's one clock reading; an ordinary preflight never
        authorizes writes. ``admitted_input`` is the already-admitted preflight token. A read at the facts' stamp that
        meets a newer commit reruns the whole check once (``run_with_stamp_retry``)."""
        input_ref = admitted_input.input_ref

        def check() -> PreparedAdmission:
            loaded, _ = self._load(admitted_input, lambda: now)
            return self._resolve(loaded, admitted_input, now)

        admission = run_with_stamp_retry(check)
        prepared = admission.preflight
        settings = prepared.run_input.settings
        reasons = self._reasons(admission)
        context = {
            "write_token": None,
            "expires_at": None,
            "capabilities": {"scheduling.run": False},
            "blocked_reasons": reasons,
        }
        if not reasons:
            # 不可变的 input_ref 已唯一绑定 normalized_input 与检查指纹，写票只绑定 input_ref。
            context = self.context_factory(
                input_ref, ["scheduling.run"], {"input_ref": input_ref}, max_expires_at=admitted_input.expires_at
            )
        return {
            "input_ref": input_ref,
            "normalized_input": settings,
            "write_context": context,
            "run_options": prepared.run_options,
            "calendar_check": prepared.calendar_check,
            "warnings": list(prepared.warnings),
        }

    def accept(self, input_ref, write_token, request_key):
        input_ref = admit_input_ref(input_ref)
        commands = WorkbenchCommandService(self.conn)
        command = {
            "request_key": request_key,
            "action": "scheduling.run",
            "context_ref": input_ref,
            "normalized_input": {"input_ref": input_ref},
        }

        def admit_ticket():
            # 查过永久回执之后、核写票与现场重查之前，检查票先纯内存准入：过期即 409 snapshot_stale。
            admitted_input = self.input_admitter(input_ref)
            ticket = self.context_admitter(write_token, input_ref, "scheduling.run")
            if not self.integration_enabled:
                raise WorkbenchCommandRejected(
                    "run_worker_not_connected", "排产功能尚未开通，这次排产没有开始。请联系维护人员。", 503
                )
            return admitted_input, ticket

        def prefetch(admitted):
            """第一阶段短读事务读完续用检查的事实并封存，第二阶段不开事务做完受理检查与全部准备（含各列编码）；
            返回准备好的写入与读事实时的写入标记。``admitted`` 是 Step 0 准入的检查票与写票。"""
            admitted_input, _ticket = admitted
            loaded, now = self._load(admitted_input, self.clock)
            admission = self._resolve(loaded, admitted_input, now)
            if self._reasons(admission):
                raise WorkbenchCommandRejected(
                    "constraint_conflict", "排产检查还有缺资料的项，这次排产没有开始。请先按上面列出的项补齐。"
                )
            return self._prepare_admission(admission, input_ref, request_key, now), loaded.facts.stamp

        def confirm_in_lock(admitted, facts_changed):
            # 库自第一阶段读事实起未变时，那时核过的 _require_unused_input 仍成立；
            # 若库已变（含并发请求先用掉同一 input_ref），层 ② 永久禁令必须先于层 ③ 核票拒绝 input_already_used。
            _admitted_input, ticket = admitted
            if facts_changed:
                self._require_unused_input(input_ref)
            # 锁内重新准入检查票：等锁期间到期即 409 snapshot_stale。
            self.input_admitter(input_ref)
            ticket.confirm_live()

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
            confirm_in_lock=confirm_in_lock,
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
                raise WorkbenchCommandRejected(
                    "entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404
                )
            return public_job_status(row)
