"""One scheduler lock, short claim/result transactions, actual read-only computation."""

import logging
import sqlite3
import time
from datetime import datetime
from typing import Any, Callable, ContextManager, Dict, NamedTuple, TypeVar, Union, cast

from core.errors import AppError
from core.infrastructure.database import is_sqlite_lock
from core.infrastructure.kernel_session import KernelClosedError
from core.infrastructure.solve_host import SolveHost
from core.infrastructure.transaction import TransactionManager
from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_compute import (
    CandidateRunComputation,
    CandidateRunInputError,
    PreparedRunResult,
)
from core.models.workbench_run_receipt import FailedReceipt
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.facts.candidate_facts import GenerationFacts, admit_generation_facts
from core.services.workbench.facts.candidate_store import decode_capture_row
from core.services.workbench.facts.decision_read_models import decode_model
from core.services.workbench.facts.run_history_projection import COMPUTATION_FAILED, business_failure
from core.services.workbench.facts.run_input_codec import restore_execution_projections
from core.services.workbench.facts.run_input_rows import admit_run_dispositions
from core.shared.app_error_messages import user_visible_app_error_message
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from data.repositories.workbench_run_repo import DECISION_BASELINE_FIELDS, WorkbenchRunRepository
from data.repositories.workbench_run_result_repo import WorkbenchRunResultRepository

from .compute import compute_candidate_run
from .result_preparation import prepare_run_result
from .terminal import (
    PreparedTerminal,
    prepare_run_terminal,
    prepare_terminal_without_results,
    record_run_terminal,
    record_terminal_without_results,
)
from .worker_claim import claim_run
from .worker_recovery import INTERRUPTED_RECEIPT

_LOGGER = logging.getLogger(__name__)
_LOCK_RETRY_MAX = 12
_T = TypeVar("_T")


def failure_diagnostic(exc: Exception) -> Dict[str, str]:
    """诊断只记原异常类型和原文，不进给用户看的失败说明。"""
    return {"exception_type": type(exc).__name__, "message": str(exc)}


class ArchivedRunComputation(NamedTuple):
    """A solved run: its candidate computation and the admitted operation dispositions it ran on, by permanent ref."""

    computation: CandidateRunComputation
    disposition: Dict[str, Dict[str, Any]]


def compute_archived_run(
    row, capture, facts: GenerationFacts, *, solve_host: SolveHost
) -> Union[ArchivedRunComputation, FailedReceipt]:
    """Solve strictly from the run archive the worker admitted once (``capture`` with its ``facts``); reads no clock
    or database. A deterministic business rejection is the failed receipt the run ends with."""
    dispositions = admit_run_dispositions(read_stored_json(row["dispositions_json"], list))
    projections = restore_execution_projections(facts.execution_archive)
    try:
        computation = compute_candidate_run(
            capture["input"],
            projections,
            capture=facts.archived_capture,
            dispositions=dispositions,
            evaluated_at=datetime.fromisoformat(row["accepted_at"]),
            run_ref=row["run_ref"],
            solve_host=solve_host,
        )
    except (CandidateRunInputError, AppError) as exc:
        error = business_failure(exc)
        if error is None:
            raise
        return FailedReceipt("failed", error, failure_diagnostic(exc))
    return ArchivedRunComputation(computation, dispositions.by_ref)


class WorkbenchRunWorker:
    def __init__(self, conn, *, clock: Callable[[], datetime], solve_host: SolveHost):
        self.conn = conn
        self.clock = clock
        self.solve_host = solve_host
        self.repo = WorkbenchRunRepository(conn)
        self.results = WorkbenchRunResultRepository(conn)

    def _now(self):
        return self.clock().isoformat(timespec="microseconds")

    def execute(self, run_ref, *, admit_claim: ContextManager[bool]):
        """Claim, compute and persist one run under the scheduler lock.

        ``admit_claim`` is held across the short claim transaction only, which reads the run head; when it
        yields False the host has stopped admitting claims, the run stays queued and nothing is returned.
        The claimed run's archive is read and admitted once after the barrier, never inside it; its computation and
        whichever end it reaches (results, business rejection, interruption or failure) all use that admission. Only a
        solved run reads its admitted decision baseline to build its results; a failure while building them ends the
        run failed like one during the solve. Each end takes its one finish time and is encoded before its write
        transaction opens.
        """
        if self.conn.in_transaction:
            raise RuntimeError("Run worker must own its connection's transactions")
        lock = RUN_SCHEDULE_LOCK
        if not lock.acquire(blocking=False):
            raise WorkbenchCommandRejected(
                "scheduling_busy", "已经有一次排产在跑，这次没有重复计算。请等它结束后再看。"
            )
        try:
            with admit_claim as admitted:
                if not admitted:
                    return None
                existing = claim_run(self.conn, run_ref, self._now)
            if existing is not None:
                return existing
            row = self._retry_sqlite_lock(run_ref, "read_archive", lambda: cast(Dict[str, Any], self.repo.get(run_ref)))
            capture = decode_capture_row(run_ref, row)
            facts = admit_generation_facts(capture)
            try:
                computed = self._compute(row, capture, facts)
            except KernelClosedError:
                # 宿主停机在交付分界前打断了求解：仍持有排产锁，就在这里一步落成中断，不放锁再等重启恢复。
                return self._record_failure(row, capture, facts, INTERRUPTED_RECEIPT)
            except Exception as exc:
                self._record_failure(
                    row, capture, facts, FailedReceipt("failed", self._public_error(exc), failure_diagnostic(exc))
                )
                raise
            if isinstance(computed, FailedReceipt):
                return self._record_failure(row, capture, facts, computed)
            written = self._persist(
                computed, prepare_run_terminal(row, computed.result_body, computed.entry_digests, self._now())
            )
            return {"run_ref": run_ref, **written, "candidates": computed.result_body.candidates}
        finally:
            lock.release()

    def _retry_sqlite_lock(self, run_ref: str, stage: str, operation: Callable[[], _T]) -> _T:
        """已认领任务在读归档、读决策基线或落库终态遇瞬时 SQLite 锁忙时，仅重跑该最小阶段，绝不重算求解。"""
        attempt = 0
        while True:
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock(exc) or attempt >= _LOCK_RETRY_MAX:
                    raise
                attempt += 1
                backoff = min(0.5, 0.05 * attempt)
                _LOGGER.warning(
                    "Workbench run %s busy; retrying after %.2fs: run_ref=%s attempt=%s",
                    stage,
                    backoff,
                    run_ref,
                    attempt,
                )
                time.sleep(backoff)

    def _compute(self, row, capture, facts: GenerationFacts) -> Union[PreparedRunResult, FailedReceipt]:
        solved = compute_archived_run(row, capture, facts, solve_host=self.solve_host)
        if isinstance(solved, FailedReceipt):
            return solved
        baseline_row = self._retry_sqlite_lock(
            row["run_ref"],
            "read_decision_baseline",
            lambda: self.repo.decision_read_model(row["run_ref"], DECISION_BASELINE_FIELDS),
        )
        admission = decode_model(baseline_row, DECISION_BASELINE_FIELDS)
        return prepare_run_result(
            solved.computation,
            run=row,
            capture=capture,
            admission=admission,
            facts=facts,
            disposition=solved.disposition,
        )

    def _persist(self, prepared: PreparedRunResult, terminal: PreparedTerminal):
        run_ref = terminal.run_ref

        def _write():
            with TransactionManager(self.conn).transaction(begin_immediate=True):
                self.results.save(run_ref, prepared.candidates)
                self.repo.finish_prepared_decision_read_models(run_ref, prepared.read_models)
                WorkbenchPlanImpactsRepository(self.conn).insert_encoded(prepared.encoded_impacts)
                return record_run_terminal(self.conn, terminal)

        return self._retry_sqlite_lock(run_ref, "persist_result", _write)

    def _public_error(self, exc):
        """未捕获异常给用户看的失败说明；内部异常原文（堆栈、SQL、英文校验）只进 diagnostic。"""
        if isinstance(exc, AppError):
            return {"code": "candidate_input_invalid", "message": user_visible_app_error_message(exc)}
        return {"code": "candidate_computation_failed", "message": COMPUTATION_FAILED}

    def _record_failure(self, row, capture, facts: GenerationFacts, result: FailedReceipt):
        failed = prepare_terminal_without_results(row, capture, facts, result, self._now())

        def _write():
            with TransactionManager(self.conn).transaction(begin_immediate=True):
                return record_terminal_without_results(self.conn, failed)

        written = self._retry_sqlite_lock(row["run_ref"], "record_failure", _write)
        return {"run_ref": row["run_ref"], **written, "error": result.error, "candidates": []}
