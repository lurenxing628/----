"""One scheduler lock, short claim/result transactions, actual read-only computation."""

from datetime import datetime
from typing import Any, Callable, ContextManager, Dict, cast

from core.errors import AppError
from core.infrastructure.transaction import TransactionManager
from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_run_receipt import FailedReceipt
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.decision_read_models import decode_model
from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope
from core.services.workbench.facts.run_history_projection import (
    COMPUTATION_FAILED,
    admitted_run_input,
    failure_message,
    hold_failure_message,
)
from core.services.workbench.facts.run_input_codec import (
    prepare_execution_projections,
    restore_execution_projections,
)
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.run_input_rows import admit_run_dispositions
from data.repositories.workbench_run_repo import DECISION_BASELINE_FIELDS, WorkbenchRunRepository
from data.repositories.workbench_run_result_repo import WorkbenchRunResultRepository

from .compute import compute_candidate_run
from .result_preparation import prepare_run_result
from .terminal import (
    prepare_terminal_without_results_from_row,
    record_run_terminal,
    record_terminal_without_results,
)
from .worker_claim import claim_run
from .worker_snapshot import computation_database

# 计算子进程只把清洗后的提示带回 AppError，原异常类型和原文放在 internal_details 的这个键里，只进诊断。
CHILD_EXCEPTION = "child_exception"
_FACTS_CHANGED = "排产之后现场数据有变化，这次的候选方案没有保存。请重新做一次排产检查。"


def failure_diagnostic(exc):
    """诊断记原异常类型和原文；子进程带回的 AppError 用它在子进程里的原样，和线程模式记的一致。"""
    details = exc.internal_details if isinstance(exc, AppError) and isinstance(exc.internal_details, dict) else {}
    carried = details.get(CHILD_EXCEPTION)
    if isinstance(carried, dict) and all(type(carried.get(key)) is str for key in ("exception_type", "message")):
        return {"exception_type": carried["exception_type"], "message": carried["message"]}
    return {"exception_type": type(exc).__name__, "message": str(exc)}


def _check_facts(row, capture):
    """Verify the run's recorded revisions and schema match this snapshot."""
    recorded = read_stored_json(row["revisions_json"], dict)
    try:
        matched = capture.matches_recorded(recorded)
    except ValueError:
        corrupt()
    if not matched:
        raise WorkbenchCommandRejected("snapshot_stale", _FACTS_CHANGED)
    return recorded


def compute_owned_snapshot(snapshot, row):
    """Consume the caller's isolated database without copying it again; computation reads no clock.

    Solves strictly from ``WorkbenchRunJobs`` (``row``) first; only after solving succeeds does it read the
    five comparison baseline columns from ``WorkbenchRunDecisionReadModels`` to build the decision read models.
    """
    with candidate_read_snapshot(snapshot):
        current_capture = ProductionFactsCapture(snapshot)
        recorded = _check_facts(row, current_capture)
        raw_execution = read_stored_json(row["execution_json"], list)
        dispositions = admit_run_dispositions(read_stored_json(row["dispositions_json"], list))
        run_input = admitted_run_input(read_stored_json(row["normalized_input_json"], dict))
        # 计算只读所选批次与最新正式计划的活跃闭包；范围外报工的工序行由台账快照按编号读。
        current_capture.bind_scope(resolve_active_scope(snapshot, batch_refs=run_input.settings["batch_refs"]))
        captured_facts = read_stored_json(row["conditions_archive_json"], dict)
        prepared_execution = prepare_execution_projections(raw_execution)
        projections = restore_execution_projections(prepared_execution)
        computation = compute_candidate_run(snapshot, run_input, projections, capture=current_capture,
                                            dispositions=dispositions)
        admission = decode_model(
            WorkbenchRunRepository(snapshot).decision_read_model(row["run_ref"], DECISION_BASELINE_FIELDS),
            DECISION_BASELINE_FIELDS,
        )
        capture = {
            "run_ref": row["run_ref"],
            "input": run_input,
            "execution": raw_execution,
            "revisions": recorded,
            "facts": captured_facts,
        }
        facts = admit_generation_facts(capture, admitted_execution=prepared_execution)
        return prepare_run_result(
            computation, run=row, capture=capture, admission=admission, facts=facts, disposition=dispositions.by_ref
        )


class WorkbenchRunWorker:
    def __init__(self, conn, *, clock: Callable[[], datetime], compute_runner=None, app_error_message=None):
        self.conn = conn
        self.clock = clock
        self.repo = WorkbenchRunRepository(conn)
        self.results = WorkbenchRunResultRepository(conn)
        self.compute_runner = compute_runner
        # AppError 给用户看的提示由宿主传入的 web 层清洗函数给出；没传时按计算失败处理，不外露原文。
        self.app_error_message = app_error_message

    def _now(self):
        return self.clock().isoformat(timespec="microseconds")

    def execute(self, run_ref, *, admit_claim: ContextManager[bool]):
        """Claim, compute and persist one run under the scheduler lock.

        ``admit_claim`` is held across the short claim transaction only, which reads the run head; when it
        yields False the host has stopped admitting claims, the run stays queued and nothing is returned.
        The claimed run's admitted archive is read after the barrier, never inside it.
        """
        if self.conn.in_transaction:
            raise RuntimeError("Run worker must own its connection's transactions")
        lock = RUN_SCHEDULE_LOCK
        if not lock.acquire(blocking=False):
            raise WorkbenchCommandRejected("scheduling_busy", "已经有一次排产在跑，这次没有重复计算。请等它结束后再看。")
        try:
            with admit_claim as admitted:
                if not admitted:
                    return None
                existing = claim_run(self.conn, run_ref, self._now)
            if existing is not None:
                return existing
            row = cast(Dict[str, Any], self.repo.get(run_ref))
            try:
                prepared_result = self._compute(row)
            except Exception as exc:
                self._record_failure(row, exc)
                raise
            written = self._persist(row, prepared_result)
            return {"run_ref": run_ref, **written, "candidates": prepared_result.result_body.candidates}
        finally:
            lock.release()

    def _compute(self, row):
        if self.compute_runner is not None:
            return self.compute_runner(self.conn, row)
        with computation_database(self.conn) as snapshot:
            return compute_owned_snapshot(snapshot, row)

    def _persist(self, row, prepared):
        candidates, result = prepared.candidates, prepared.result
        try:
            with TransactionManager(self.conn).transaction(begin_immediate=True):
                _check_facts(row, ProductionFactsCapture(self.conn))
                self.results.save(row["run_ref"], candidates)
                self.repo.finish_prepared_decision_read_models(row["run_ref"], prepared.read_models)
                written = record_run_terminal(
                    self.conn,
                    row["run_ref"],
                    result,
                    prepared.result_body,
                    self._now(),
                    accepted_at=row["accepted_at"],
                    started_at=row["started_at"],
                    entry_digests=prepared.entry_digests,
                )
            return written
        except WorkbenchCommandRejected as exc:
            self._record_failure(row, exc)
            raise

    def _public_error(self, exc):
        """这次失败的确定原因，原样给用户；内部异常的原文（堆栈、SQL、英文校验）只进 diagnostic。"""
        if isinstance(exc, WorkbenchCommandRejected) and exc.code == "snapshot_stale":
            return {"code": exc.code, "message": str(exc)}
        if isinstance(exc, CandidateRunInputError):
            return {"code": exc.reason, "message": failure_message(exc.reason, str(exc))}
        held = hold_failure_message(exc) if isinstance(exc, AppError) else None
        if held is not None:
            return {"code": "candidate_input_invalid", "message": held}
        if isinstance(exc, AppError) and self.app_error_message is not None:
            return {"code": "candidate_input_invalid", "message": self.app_error_message(exc)}
        return {"code": "candidate_computation_failed", "message": COMPUTATION_FAILED}

    def _record_failure(self, row, exc):
        result = FailedReceipt("failed", self._public_error(exc), failure_diagnostic(exc))
        entry_digests = prepare_terminal_without_results_from_row(row, result)
        with TransactionManager(self.conn).transaction(begin_immediate=True):
            record_terminal_without_results(
                self.conn, row, result, self._now(), entry_digests=entry_digests
            )
