"""One scheduler lock, short claim/result transactions, actual read-only computation."""

from datetime import datetime
from typing import Any, Callable, ContextManager, Dict, Optional, cast

from core.errors import AppError, ErrorCode
from core.infrastructure.transaction import TransactionManager
from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_compute import (
    ArchivedRunOutcome,
    CandidateRunInputError,
    RejectedRunResult,
)
from core.models.workbench_run_receipt import FailedReceipt
from core.services.scheduler.run.optimizer.search_budget import SearchBudgetExhausted
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.decision_read_models import decode_model
from core.services.workbench.facts.plan_impacts import (
    BatchOperationChangeSummary,
    build_published_run_impact_rows,
)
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
from core.services.workbench.facts.run_input_rows import admit_run_dispositions
from core.services.workbench.history_entries.writer import prepare_run_entry_digests
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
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

# 计算子进程只把清洗后的提示带回 AppError，原异常类型和原文放在 internal_details 的这个键里，只进诊断。
CHILD_EXCEPTION = "child_exception"


def failure_diagnostic(exc):
    """诊断记原异常类型和原文；子进程带回的 AppError 用它在子进程里的原样，和线程模式记的一致。"""
    details = exc.internal_details if isinstance(exc, AppError) and isinstance(exc.internal_details, dict) else {}
    carried = details.get(CHILD_EXCEPTION)
    if isinstance(carried, dict) and all(type(carried.get(key)) is str for key in ("exception_type", "message")):
        return {"exception_type": carried["exception_type"], "message": carried["message"]}
    return {"exception_type": type(exc).__name__, "message": str(exc)}


def business_rejection_receipt(exc: Exception) -> Optional[FailedReceipt]:
    """在共同求解出口一次性将确定性业务拒绝定型为 FailedReceipt；非业务异常返回 None 继续上抛。"""
    if isinstance(exc, CandidateRunInputError):
        return FailedReceipt(
            "failed",
            {"code": exc.reason, "message": failure_message(exc.reason, str(exc))},
            {"exception_type": type(exc).__name__, "message": str(exc)},
        )
    if isinstance(exc, SearchBudgetExhausted):
        return FailedReceipt(
            "failed",
            {
                "code": "candidate_time_budget_reached",
                "message": "在当前计算时间内未能生成可用排产方案，这次排产没有完成。请适当增加计算时间或缩小排产范围后重试。",
            },
            {"exception_type": type(exc).__name__, "message": str(exc)},
        )
    if isinstance(exc, AppError):
        held = hold_failure_message(exc)
        if held is not None:
            return FailedReceipt(
                "failed",
                {"code": "candidate_input_invalid", "message": held},
                {"exception_type": type(exc).__name__, "message": str(exc)},
            )
        if exc.code == ErrorCode.SCHEDULE_CONFLICT:
            reason = (
                exc.details["reason"]
                if isinstance(exc.details, dict) and type(exc.details.get("reason")) is str
                else "candidate_input_invalid"
            )
            return FailedReceipt(
                "failed",
                {"code": reason, "message": failure_message(reason, exc.message)},
                {"exception_type": type(exc).__name__, "message": str(exc)},
            )
    return None


def compute_archived_run(row, decision_baseline) -> ArchivedRunOutcome:
    """Compute candidates strictly from the admitted run archive and decision baseline; reads no clock or business DB."""
    raw_execution = read_stored_json(row["execution_json"], list)
    dispositions = admit_run_dispositions(read_stored_json(row["dispositions_json"], list))
    run_input = admitted_run_input(read_stored_json(row["normalized_input_json"], dict))
    captured_facts = read_stored_json(row["conditions_archive_json"], dict)
    prepared_execution = prepare_execution_projections(raw_execution)
    capture = {
        "run_ref": row["run_ref"],
        "input": run_input,
        "execution": raw_execution,
        "facts": captured_facts,
    }
    facts = admit_generation_facts(capture, admitted_execution=prepared_execution)
    projections = restore_execution_projections(prepared_execution)
    try:
        computation = compute_candidate_run(
            run_input,
            projections,
            capture=facts.archived_capture,
            dispositions=dispositions,
            evaluated_at=datetime.fromisoformat(row["accepted_at"]),
        )
    except Exception as exc:
        receipt = business_rejection_receipt(exc)
        if receipt is not None:
            entry_digests = prepare_run_entry_digests(row["run_ref"], capture, facts, receipt, None, None)
            return RejectedRunResult(result_body=receipt, entry_digests=entry_digests)
        raise
    admission = decode_model(decision_baseline, DECISION_BASELINE_FIELDS)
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
                computed = self._compute(row)
            except Exception as exc:
                receipt = FailedReceipt("failed", self._public_error(exc), failure_diagnostic(exc))
                self._record_failure(row, receipt, prepare_terminal_without_results_from_row(row, receipt))
                raise
            if isinstance(computed, RejectedRunResult):
                return self._record_failure(row, computed.result_body, computed.entry_digests)
            written = self._persist(row, computed)
            return {"run_ref": run_ref, **written, "candidates": computed.result_body.candidates}
        finally:
            lock.release()

    def _compute(self, row):
        decision_baseline = self.repo.decision_read_model(row["run_ref"], DECISION_BASELINE_FIELDS)
        if self.compute_runner is not None:
            return self.compute_runner(row, decision_baseline)
        return compute_archived_run(row, decision_baseline)

    def _persist(self, row, prepared):
        candidates, result = prepared.candidates, prepared.result
        run_ref = row["run_ref"]
        with TransactionManager(self.conn).transaction(begin_immediate=True):
            self.results.save(run_ref, candidates)
            self.repo.finish_prepared_decision_read_models(run_ref, prepared.read_models)
            impact_rows = build_published_run_impact_rows(
                prepared.read_models["impact_context"],
                pair_op_summaries=lambda ref_side, sel_side: {
                    batch_ref: BatchOperationChangeSummary(*counts)
                    for batch_ref, counts in self.repo.batch_operation_change_summaries(
                        run_ref, ref_side, sel_side
                    ).items()
                },
                active_op_counts=lambda side: self.repo.active_operation_counts_by_batch(run_ref, side),
            )
            if impact_rows:
                WorkbenchPlanImpactsRepository(self.conn).insert_many(impact_rows)
            return record_run_terminal(
                self.conn,
                run_ref,
                result,
                prepared.result_body,
                self._now(),
                accepted_at=row["accepted_at"],
                started_at=row["started_at"],
                entry_digests=prepared.entry_digests,
            )

    def _public_error(self, exc):
        """未捕获异常给用户看的失败说明；内部异常原文（堆栈、SQL、英文校验）只进 diagnostic。"""
        if isinstance(exc, AppError) and self.app_error_message is not None:
            return {"code": "candidate_input_invalid", "message": self.app_error_message(exc)}
        return {"code": "candidate_computation_failed", "message": COMPUTATION_FAILED}

    def _record_failure(self, row, result: FailedReceipt, entry_digests):
        with TransactionManager(self.conn).transaction(begin_immediate=True):
            written = record_terminal_without_results(
                self.conn, row, result, self._now(), entry_digests=entry_digests
            )
        return {"run_ref": row["run_ref"], **written, "error": result.error, "candidates": []}
