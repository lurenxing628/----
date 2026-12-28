"""Phase 1 admission: three short reads at one revision stamp -> zero-connection ``PreparedSolveBundle`` -> zero DB writes."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.enums import RunState
from core.models.objective import OBJECTIVE_SPECS
from core.models.schedule_config_runtime_snapshot import default_schedule_config_archive
from core.models.workbench_command import WorkbenchCommandRejected, validate_request_key
from core.models.workbench_run_candidate import MAX_FACT_BYTES
from core.models.workbench_run_job import AdmittedPreflightInput, validate_run_ref
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.facts.archived_ledger_reader import ArchivedLedgerReader, ArchivedLedgerReadScope
from core.services.workbench.facts.decision_read_models import public_job_status
from core.services.workbench.facts.production_capture import NamedTablesArchiveCapture
from core.services.workbench.facts.run_history_projection import scope_summary
from core.shared.strict_json import canonical_json
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .input import PreparedBusinessInput
from .input_admission import PreparedAdmission, prepare_candidate_admission
from .preflight import LoadedPreflight, PreparedPreflight
from .preflight_facts import ArchivedPreflightFacts, LivePreflightFacts
from .preflight_result import present_reason, public_warnings


@dataclass(frozen=True)
class PreparedSolveBundle:
    """Zero-connection handoff from Phase 1 (HTTP thread) to Phase 2/3 (single worker thread)."""

    run_ref: str
    request_key: str
    input_ref: str
    accepted_at: str
    normalized_input_json: str
    execution_json: str
    dispositions_json: str
    named_tables: Mapping[str, List[Dict[str, Any]]]
    revisions: Mapping[str, int]
    schedule_config: Mapping[str, Any]
    run_input: Any
    run_options: Mapping[str, Any]
    execution_by_ref: Mapping[str, Dict[str, Any]]
    execution_plan_identity: Any
    business: PreparedBusinessInput
    public_head: Dict[str, Any]


def admit_fact_text(text: str) -> str:
    """读取时 ``CandidateStore.capture`` 按同一上限核验每份受理原件；超限的原件受理后再也读不出，所以按最终字节数拒绝。"""
    if len(text.encode("utf-8")) > MAX_FACT_BYTES:
        raise WorkbenchCommandRejected(
            "candidate_capacity_exceeded",
            "这次排产涉及的现场资料超过单次保存上限，排产没有开始。请缩小批次范围后重新检查。",
            413,
        )
    return text


def admit_input_ref(input_ref: Any) -> str:
    if type(input_ref) is not str or not input_ref or len(input_ref) > 256:
        raise WorkbenchCommandRejected(
            "invalid_input", "这份排产检查结果已失效，排产没有开始。请重新做一次排产检查。", 400
        )
    return input_ref


def _public_scope(prepared: PreparedPreflight, business: PreparedBusinessInput) -> Dict[str, Any]:
    options = prepared.run_options
    settings = prepared.run_input.settings
    batch_ids_by_ref = prepared.capture.batch_ids_by_ref
    batches_by_id = prepared.capture.index("Batches", "batch_id")
    parts_by_no = prepared.capture.index("Parts", "part_no")
    batches = []
    for ref in settings["batch_refs"]:
        batch = batches_by_id[batch_ids_by_ref[ref]]
        batches.append(
            {
                "batch_ref": ref,
                "batch_id": batch["batch_id"],
                "part_no": batch["part_no"],
                "part_label": parts_by_no[batch["part_no"]]["part_name"],
                "quantity": batch["quantity"],
            }
        )
    return {
        **scope_summary(settings),
        "run_options": options,
        "batches": batches,
        "operation_count": len(business.dispositions),
        "objective_label": OBJECTIVE_SPECS[options["primary_objective"]].choice_label,
    }


def _initial_public_head(run_ref: str, accepted_at: str, scope: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "run_ref": run_ref,
        "job_ref": run_ref,
        "state": RunState.QUEUED.value,
        "candidates": [],
        "result_persisted": False,
        "scope_summary": scope,
        "accepted_at": accepted_at,
        "started_at": None,
        "finished_at": None,
        "receipt_ref": None,
        "error": None,
    }


class WorkbenchRunService:
    def __init__(
        self,
        conn,
        *,
        integration_enabled=False,
        input_loader: Callable[..., LoadedPreflight],
        input_resolver: Callable[..., PreparedPreflight],
        input_admitter: Callable[[str], AdmittedPreflightInput],
        clock: Callable[[], datetime],
        input_consumed: Optional[Callable[[str], bool]] = None,
    ):
        self.conn = conn
        self.repo = WorkbenchRunRepository(conn)
        self.integration_enabled = integration_enabled is True
        self.input_loader = input_loader
        self.input_resolver = input_resolver
        self.input_admitter = input_admitter
        self.clock = clock
        self.input_consumed = input_consumed

    def _load(
        self, admitted_input: AdmittedPreflightInput, moment: Callable[[], datetime]
    ) -> Tuple[LoadedPreflight, datetime]:
        """短读 1：按内存消费集 + 持久表拒绝已用检查票，随后采样时钟并读完预检事实；退出即释放 SHARED 锁。"""
        with LivePreflightFacts.open(self.conn) as facts:
            self._require_unused_input(admitted_input.input_ref)
            now = moment()
            loaded = self.input_loader(self.conn, admitted_input, facts=facts)
        return loaded, now

    def _resolve(
        self, loaded: LoadedPreflight, admitted_input: AdmittedPreflightInput, now: datetime
    ) -> PreparedAdmission:
        """短读 2（由 input_resolver 内 read_at_stamp 触发）与无事务业务准备。"""
        prepared = self.input_resolver(loaded, admitted_input, material_day=now.date().isoformat(), evaluated_at=now)
        if prepared.blockers:
            return PreparedAdmission(preflight=prepared, business_input=None, issues=())
        return prepare_candidate_admission(prepared=prepared)

    def _require_unused_input(self, input_ref: str) -> None:
        if (self.input_consumed is not None and self.input_consumed(input_ref)) or self.repo.input_admitted(input_ref):
            raise WorkbenchCommandRejected(
                "input_already_used", "这份检查结果已经开始过排产，请重新检查后再开始下一次。"
            )

    def _build_bundle(
        self, admission: PreparedAdmission, *, run_ref: str, input_ref: str, request_key: str, now: datetime
    ) -> PreparedSolveBundle:
        prepared = admission.preflight
        business = admission.business_input
        assert business is not None
        accepted_at = now.isoformat(timespec="microseconds")
        ledger = prepared.preflight_facts.ledger
        busy_refs = [
            ref for ref, row in prepared.execution_projections.by_ref.items() if row.execution_state != "unreported"
        ]
        busy_operations = {ref: row["batch_id"] for ref, row in ledger.reader.operation_rows(ledger, busy_refs).items()}
        # 短读 3：同 stamp 补读忙工序批次切片与全量归档表，退出后 100% 脱离 g.db。
        targets = prepared.preflight_facts.read_at_stamp(
            lambda: prepared.capture.prepare_scoped_archive(
                prepared.run_input.settings["batch_refs"],
                baseline_version=prepared.baseline_version,
                busy_operations=busy_operations,
            )
        )
        named_tables = prepared.capture.scoped_named_tables(targets)
        revisions = dict(prepared.capture.revisions)
        schedule_config = default_schedule_config_archive()
        execution_by_ref = {ref: row.to_dict() for ref, row in prepared.execution_projections.by_ref.items()}
        normalized_input_json = admit_fact_text(canonical_json(prepared.run_input.settings))
        execution_json = admit_fact_text(canonical_json(list(execution_by_ref.values())))
        stripped_dispositions = [{k: v for k, v in row.items() if k != "execution"} for row in business.dispositions]
        dispositions_json = admit_fact_text(canonical_json(stripped_dispositions))
        archived_capture = NamedTablesArchiveCapture(named_tables, revisions=revisions, schedule_config=schedule_config)
        archived_facts = ArchivedPreflightFacts(
            ledger=ArchivedLedgerReadScope(reader=ArchivedLedgerReader(archived_capture)),
            capture=archived_capture,
        )
        archived_facts.bind_execution(prepared.execution_projections)
        detached_business = replace(business, facts=archived_facts)
        public_head = _initial_public_head(run_ref, accepted_at, _public_scope(prepared, business))
        return PreparedSolveBundle(
            run_ref=run_ref,
            request_key=request_key,
            input_ref=input_ref,
            accepted_at=accepted_at,
            normalized_input_json=normalized_input_json,
            execution_json=execution_json,
            dispositions_json=dispositions_json,
            named_tables=named_tables,
            revisions=revisions,
            schedule_config=schedule_config,
            run_input=prepared.run_input,
            run_options=prepared.run_options,
            execution_by_ref=execution_by_ref,
            execution_plan_identity=prepared.execution_projections.plan_identity,
            business=detached_business,
            public_head=public_head,
        )

    def _reasons(self, admission: PreparedAdmission) -> List[Dict[str, Any]]:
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

    def preview(self, admitted_input: AdmittedPreflightInput, *, now: datetime) -> Dict[str, Any]:
        """Separate authorization preview at ``now`` without issuing any write token."""
        input_ref = admitted_input.input_ref

        def check() -> PreparedAdmission:
            loaded, _ = self._load(admitted_input, lambda: now)
            return self._resolve(loaded, admitted_input, now)

        admission = run_with_stamp_retry(check)
        prepared = admission.preflight
        reasons = self._reasons(admission)
        return {
            "input_ref": input_ref,
            "normalized_input": prepared.run_input.settings,
            "capabilities": {"scheduling.run": not reasons},
            "blocked_reasons": reasons,
            "run_options": prepared.run_options,
            "calendar_check": prepared.calendar_check,
            "warnings": public_warnings(prepared, blocked=bool(reasons)),
        }

    def prepare_bundle(self, input_ref: str, *, run_ref: str, request_key: str) -> PreparedSolveBundle:
        """Execute Phase 1's three short reads at one revision stamp and hand off a zero-connection bundle."""
        admitted_input = self.input_admitter(input_ref)

        def attempt() -> PreparedSolveBundle:
            loaded, now = self._load(admitted_input, self.clock)
            admission = self._resolve(loaded, admitted_input, now)
            if self._reasons(admission):
                raise WorkbenchCommandRejected(
                    "constraint_conflict", "排产检查还有缺资料的项，这次排产没有开始。请先按上面列出的项补齐。"
                )
            return self._build_bundle(admission, run_ref=run_ref, input_ref=input_ref, request_key=request_key, now=now)

        return run_with_stamp_retry(attempt)

    def accept(self, input_ref: str, request_key: str, *, runtime) -> Dict[str, Any]:
        """Admit a run into the runtime's single in-memory slot with zero SQLite write transactions."""
        input_ref = admit_input_ref(input_ref)
        validate_request_key(request_key)
        if not self.integration_enabled or runtime is None:
            raise WorkbenchCommandRejected(
                "run_worker_not_connected", "排产功能尚未开通，这次排产没有开始。请联系维护人员。", 503
            )
        reservation = runtime.admit_prepare(request_key, input_ref)
        if reservation.replayed:
            return self._accepted(reservation.run_ref, reservation.accept_receipt_ref)
        try:
            bundle = self.prepare_bundle(input_ref, run_ref=reservation.run_ref, request_key=request_key)
            runtime.publish_prepared(reservation.run_ref, bundle)
        except BaseException:
            runtime.abort_prepare(reservation.run_ref)
            raise
        return self._accepted(reservation.run_ref, reservation.accept_receipt_ref)

    @staticmethod
    def _accepted(run_ref: str, receipt_ref: str) -> Dict[str, Any]:
        return {
            "ok": True,
            "result": "accepted",
            "run_ref": run_ref,
            "receipt_ref": receipt_ref,
        }

    def get(self, run_ref: str) -> Dict[str, Any]:
        validate_run_ref(run_ref)
        with TransactionManager(self.conn).transaction():
            row = self.repo.status(run_ref)
            if row is None:
                raise WorkbenchCommandRejected(
                    "entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404
                )
            return public_job_status(row)
