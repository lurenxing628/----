"""Phase 2 unlocked Go solve + full encoding, then Phase 3 single ``BEGIN IMMEDIATE`` write (0 DB writes on failure)."""

import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from core.errors import AppError
from core.infrastructure.database import get_connection, is_sqlite_lock
from core.infrastructure.kernel_session import KernelClosedError
from core.infrastructure.solve_host import SolveHost
from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.enums import RunState
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_compute import CandidateRunInputError, PreparedRunResult
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.candidate_projection import index_dispositions
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.decision_read_model import prepare_admission_read_model
from core.services.workbench.facts.production_capture import encode_scoped_archive
from core.services.workbench.facts.run_history_projection import COMPUTATION_FAILED, business_failure
from core.services.workbench.facts.run_input_codec import PreparedExecutionArchive
from core.shared.app_error_messages import user_visible_app_error_message
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from data.repositories.workbench_run_result_repo import WorkbenchRunResultRepository

from .compute import compute_prepared_run
from .jobs import PreparedSolveBundle, admit_fact_text
from .result_preparation import prepare_run_result
from .terminal import INTERRUPTED_ERROR, PreparedTerminal, prepare_run_terminal, record_run_terminal

_LOGGER = logging.getLogger(__name__)
_PERSIST_BUSY_MAX_RETRIES = 6


@dataclass(frozen=True)
class RunExecutionOutcome:
    """Terminal result returned to ``WorkbenchRunRuntime`` after Phase 2 + Phase 3 settle."""

    run_ref: str
    state: str
    public_head: Dict[str, Any]
    error: Optional[Dict[str, str]]
    batch_count: int
    elapsed_s: float
    result_persisted: bool


class WorkbenchRunWorker:
    def __init__(self, db_path: str, *, clock: Callable[[], datetime], solve_host: SolveHost):
        self.db_path = db_path
        self.clock = clock
        self.solve_host = solve_host

    def _now(self) -> str:
        return self.clock().isoformat(timespec="microseconds")

    def execute_bundle(
        self,
        bundle: PreparedSolveBundle,
        *,
        on_started: Optional[Callable[[str], None]] = None,
        on_persisting: Optional[Callable[[], None]] = None,
    ) -> RunExecutionOutcome:
        """Execute Phase 2 (0 SQLite locks/connections) and Phase 3 (single ``BEGIN IMMEDIATE`` on success)."""
        started_mono = time.monotonic()
        started_at = self._now()
        batch_count = len(bundle.public_head["scope_summary"]["batches"])
        if on_started is not None:
            on_started(started_at)
        try:
            computation = compute_prepared_run(bundle.business, run_ref=bundle.run_ref, solve_host=self.solve_host)
        except KernelClosedError:
            return self._failure_outcome(
                bundle,
                state=RunState.INTERRUPTED.value,
                started_at=started_at,
                error=INTERRUPTED_ERROR,
                batch_count=batch_count,
                elapsed_s=time.monotonic() - started_mono,
            )
        except (CandidateRunInputError, AppError) as exc:
            error = business_failure(exc)
            if error is None:
                _LOGGER.exception("Workbench run compute failed: run_ref=%s", bundle.run_ref)
                error = self._public_error(exc)
            return self._failure_outcome(
                bundle,
                state=RunState.FAILED.value,
                started_at=started_at,
                error=error,
                batch_count=batch_count,
                elapsed_s=time.monotonic() - started_mono,
            )
        except Exception as exc:
            _LOGGER.exception("Workbench run compute failed unexpectedly: run_ref=%s", bundle.run_ref)
            return self._failure_outcome(
                bundle,
                state=RunState.FAILED.value,
                started_at=started_at,
                error=self._public_error(exc),
                batch_count=batch_count,
                elapsed_s=time.monotonic() - started_mono,
            )

        try:
            archive = encode_scoped_archive(
                bundle.named_tables,
                revisions=bundle.revisions,
                schedule_config=bundle.schedule_config,
            )
            conditions_archive_json = admit_fact_text(content_text(archive))
            capture = {
                "run_ref": bundle.run_ref,
                "input": bundle.run_input,
                "revisions": dict(bundle.revisions),
                "facts": archive,
                "execution": list(bundle.execution_by_ref.values()),
                "run_options": bundle.run_options,
            }
            facts = GenerationFacts(
                capture,
                admitted_execution=PreparedExecutionArchive(
                    dict(bundle.execution_by_ref), bundle.execution_plan_identity
                ),
            )
            disposition = index_dispositions(bundle.business.dispositions)
            official = read_decision_baseline(capture, facts, disposition)
            run_row = {
                "run_ref": bundle.run_ref,
                "request_key": bundle.request_key,
                "input_ref": bundle.input_ref,
                "accepted_at": bundle.accepted_at,
                "started_at": started_at,
                "finished_at": None,
                "state": computation.state,
            }
            admission = prepare_admission_read_model(
                run_row,
                capture,
                official,
                facts=facts,
                disposition=disposition,
                active_official_op_ids=bundle.business.active_official_op_ids,
                closed_out_op_ids=bundle.business.closed_out_op_ids,
            )
            prepared = prepare_run_result(
                computation,
                run=run_row,
                capture=capture,
                admission=admission,
                facts=facts,
                disposition=disposition,
            )
            finished_at = self._now()
            terminal = prepare_run_terminal(
                run_ref=bundle.run_ref,
                started_at=started_at,
                finished_at=finished_at,
                body=prepared.result_body,
                baseline_plan_ref=facts.baseline["plan_ref"],
                baseline_version=facts.baseline["version"],
            )
        except Exception as exc:
            _LOGGER.exception("Workbench run result preparation failed: run_ref=%s", bundle.run_ref)
            return self._failure_outcome(
                bundle,
                state=RunState.FAILED.value,
                started_at=started_at,
                error=self._public_error(exc),
                batch_count=batch_count,
                elapsed_s=time.monotonic() - started_mono,
            )

        if on_persisting is not None:
            on_persisting()
        try:
            written = self._persist(bundle, conditions_archive_json, prepared, terminal)
        except Exception as exc:
            _LOGGER.exception("Workbench run persistence failed: run_ref=%s", bundle.run_ref)
            return self._failure_outcome(
                bundle,
                state=RunState.FAILED.value,
                started_at=started_at,
                error=self._public_error(exc),
                batch_count=batch_count,
                elapsed_s=time.monotonic() - started_mono,
            )

        candidates = [
            {field: candidate[field] for field in ("candidate_ref", "label", "task_count", "selected")}
            for candidate in prepared.result_body.candidates
        ]
        public_head = {
            **bundle.public_head,
            "state": written["state"],
            "candidates": candidates,
            "result_persisted": True,
            "started_at": started_at,
            "finished_at": written["finished_at"],
            "receipt_ref": written["receipt_ref"],
            "error": None,
        }
        return RunExecutionOutcome(
            run_ref=bundle.run_ref,
            state=written["state"],
            public_head=public_head,
            error=None,
            batch_count=batch_count,
            elapsed_s=time.monotonic() - started_mono,
            result_persisted=True,
        )

    def _persist(
        self,
        bundle: PreparedSolveBundle,
        conditions_archive_json: str,
        prepared: PreparedRunResult,
        terminal: PreparedTerminal,
    ) -> Dict[str, Any]:
        """Phase 3: open one short-lived connection and commit all terminal tables in one ``BEGIN IMMEDIATE``."""
        attempt = 0
        while True:
            try:
                with closing(get_connection(self.db_path)) as conn:
                    with TransactionManager(conn).transaction(begin_immediate=True):
                        written = record_run_terminal(
                            conn,
                            request_key=bundle.request_key,
                            input_ref=bundle.input_ref,
                            normalized_input_json=bundle.normalized_input_json,
                            conditions_archive_json=conditions_archive_json,
                            execution_json=bundle.execution_json,
                            dispositions_json=bundle.dispositions_json,
                            accepted_at=bundle.accepted_at,
                            terminal=terminal,
                        )
                        WorkbenchRunResultRepository(conn).save(bundle.run_ref, prepared.candidates)
                        WorkbenchRunRepository(conn).insert_prepared_decision_read_models(prepared.read_models)
                        WorkbenchPlanImpactsRepository(conn).insert_encoded(prepared.encoded_impacts)
                        return written
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock(exc) or attempt >= _PERSIST_BUSY_MAX_RETRIES:
                    raise
                attempt += 1
                backoff = min(0.5, 0.05 * attempt)
                _LOGGER.warning(
                    "Workbench run persist_result busy; retrying after %.2fs: run_ref=%s attempt=%s",
                    backoff,
                    bundle.run_ref,
                    attempt,
                )
                time.sleep(backoff)

    def _failure_outcome(
        self,
        bundle: PreparedSolveBundle,
        *,
        state: str,
        started_at: str,
        error: Dict[str, str],
        batch_count: int,
        elapsed_s: float,
    ) -> RunExecutionOutcome:
        finished_at = self._now()
        public_head = {
            **bundle.public_head,
            "state": state,
            "candidates": [],
            "result_persisted": False,
            "started_at": started_at,
            "finished_at": finished_at,
            "receipt_ref": None,
            "error": error,
        }
        return RunExecutionOutcome(
            run_ref=bundle.run_ref,
            state=state,
            public_head=public_head,
            error=error,
            batch_count=batch_count,
            elapsed_s=elapsed_s,
            result_persisted=False,
        )

    @staticmethod
    def _public_error(exc: Exception) -> Dict[str, str]:
        """未捕获异常给用户看的失败说明；内部异常原文只留日志。"""
        if isinstance(exc, WorkbenchCommandRejected):
            return {"code": exc.code, "message": str(exc)}
        if isinstance(exc, AppError):
            return {"code": "candidate_input_invalid", "message": user_visible_app_error_message(exc)}
        return {"code": "candidate_computation_failed", "message": COMPUTATION_FAILED}
