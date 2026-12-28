"""A persisted run's end: encoded with no transaction open, then inserted once inside Phase 3's transaction."""

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from core.models.workbench_run_receipt import PersistedReceipt
from data.repositories.workbench_run_repo import WorkbenchRunRepository, encode_result

INTERRUPTED_ERROR: Dict[str, str] = {
    "code": "run_interrupted",
    "message": "本次排产已中断，未生成候选方案。请重新排产。",
}


@dataclass(frozen=True)
class PreparedTerminal:
    """One completed/partial run's encoded terminal header and receipt ready for single-transaction INSERT."""

    run_ref: str
    started_at: str
    finished_at: str
    selected_candidate_ref: str
    baseline_plan_ref: Optional[str]
    baseline_version: Optional[int]
    result: Mapping[str, str]


def prepare_run_terminal(
    *,
    run_ref: str,
    started_at: str,
    finished_at: str,
    body: PersistedReceipt,
    baseline_plan_ref: Optional[str],
    baseline_version: Optional[int],
) -> PreparedTerminal:
    """Encode the finished ``complete``/``partial`` receipt outside the write transaction."""
    return PreparedTerminal(
        run_ref=run_ref,
        started_at=started_at,
        finished_at=finished_at,
        selected_candidate_ref=body.selection["selected_candidate_ref"],
        baseline_plan_ref=baseline_plan_ref,
        baseline_version=baseline_version,
        result=encode_result(body.document()),
    )


def record_run_terminal(
    conn,
    *,
    request_key: str,
    input_ref: str,
    normalized_input_json: str,
    conditions_archive_json: str,
    execution_json: str,
    dispositions_json: str,
    accepted_at: str,
    terminal: PreparedTerminal,
) -> Dict[str, Any]:
    """Insert the completed ``WorkbenchRunJobs`` row and its ``WorkbenchRunReceipts`` row in one transaction."""
    return WorkbenchRunRepository(conn).insert_completed_run(
        run_ref=terminal.run_ref,
        request_key=request_key,
        input_ref=input_ref,
        normalized_input_json=normalized_input_json,
        conditions_archive_json=conditions_archive_json,
        execution_json=execution_json,
        dispositions_json=dispositions_json,
        accepted_at=accepted_at,
        state=terminal.result["state"],
        started_at=terminal.started_at,
        finished_at=terminal.finished_at,
        selected_candidate_ref=terminal.selected_candidate_ref,
        baseline_plan_ref=terminal.baseline_plan_ref,
        baseline_version=terminal.baseline_version,
        result_json=terminal.result["result_json"],
    )
