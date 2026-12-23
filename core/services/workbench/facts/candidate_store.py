"""Bounded SELECTs of the run ledger. Request-local reuse only; zero global caches."""

from contextlib import contextmanager
from typing import Any, Dict, Mapping, Optional

from core.models.content import read_stored_json
from core.models.enums import RUN_RESULT_STATE_VALUES, RUN_UNFINISHED_STATE_VALUES, RunState
from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.models.workbench_run_candidate import (
    MAX_ARTIFACT_BYTES,
    MAX_CANDIDATES,
    MAX_COLLECTION_BYTES,
    MAX_FACT_BYTES,
    local_time,
    reference,
    reject,
)
from core.models.workbench_run_receipt import (
    FAILED_RECEIPT_KEYS,
    FAILED_RECEIPT_OPTIONAL_KEYS,
    PERSISTED_RECEIPT_KEYS,
    FailedReceipt,
    PersistedReceipt,
    RunReceipt,
)
from core.shared.key_sets import keys_conform
from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .candidate_artifact import admit_artifact
from .candidate_facts import admit_generation_facts
from .candidate_tasks import decode_candidate_task_row
from .candidate_values import bounded_size, corrupt
from .decision_selection import check_selection_facts
from .run_history_projection import admitted_run_input
from .run_input_readonly import candidate_read_snapshot

_CANDIDATE_IDENTITY_STATUSES = frozenset(("completed", "partial"))

_CAPTURE_BYTE_FIELDS = ("normalized_input_bytes", "execution_bytes", "revisions_bytes", "conditions_archive_bytes")


def decode_capture_row(run_ref: str, row: Mapping[str, Any]) -> Dict[str, Any]:
    """One read boundary for a job row's four immutable archive documents (``JOB_CAPTURE_COLUMNS``): check each stored
    byte count against its budget, then decode."""
    for byte_key in _CAPTURE_BYTE_FIELDS:
        bounded_size(row[byte_key], MAX_FACT_BYTES)
    return {
        "run_ref": run_ref,
        "input": admitted_run_input(read_stored_json(row["normalized_input_json"], dict)),
        "execution": read_stored_json(row["execution_json"], list),
        "revisions": read_stored_json(row["revisions_json"], dict),
        "facts": read_stored_json(row["conditions_archive_json"], dict),
    }


def _candidate_record(row):
    """The one read boundary of a stored candidate: sizes and the admitted artifact (D3-5).

    ``WorkbenchRunCandidates`` DDL holds the candidate ref, the sequence and the task count, and its run ref is the
    key of a ``WorkbenchRunJobs`` row, whose DDL holds that ref.
    """
    bounded_size(row[5], MAX_ARTIFACT_BYTES)
    bounded_size(row[2], MAX_RUN_RECORD_TASKS)
    artifact = admit_artifact(read_stored_json(row[4], dict))
    return {
        "candidate_ref": row[0],
        "run_ref": row[1],
        "task_count": row[2],
        "sequence": row[3],
        "strategy_role": row[6],
        "artifact": artifact,
    }


def _receipt_record(state, raw) -> RunReceipt:
    """The one read boundary of a stored receipt: the form its run state allows, with exactly that form's keys.

    ``WorkbenchRunReceipts`` keeps the state of a finished run; one that saved candidate results is complete or
    partial, and one that failed or was interrupted saved none (``result_preparation``, ``worker``,
    ``worker_recovery``). The body records the same state.
    """
    body = read_stored_json(raw, dict)
    if state in RUN_RESULT_STATE_VALUES:
        if (
            not keys_conform(body, PERSISTED_RECEIPT_KEYS)
            or body["result_persisted"] is not True
            or body["error"] is not None
            or body["state"] != state
        ):
            corrupt()
        candidates = body["candidates"]
        if type(candidates) is not list or not candidates or len(candidates) > MAX_CANDIDATES:
            corrupt()
        candidates_by_ref = {}
        for row in candidates:
            if type(row) is not dict:
                corrupt()
            ref = reference(row.get("candidate_ref"), stored=True)
            if ref in candidates_by_ref:
                corrupt()
            candidates_by_ref[ref] = row
        operation_effort = body["operation_effort"]
        if (
            type(operation_effort) is not dict
            or set(operation_effort) != {"effort_basis", "by_candidate"}
            or type(operation_effort["effort_basis"]) is not str
            or type(operation_effort["by_candidate"]) is not dict
            or set(operation_effort["by_candidate"]) != set(candidates_by_ref)
            or any(type(items) is not list for items in operation_effort["by_candidate"].values())
        ):
            corrupt()
        check_selection_facts(body["selection"])
        return PersistedReceipt(
            state,
            candidates,
            body["selection"],
            operation_effort,
            candidates_by_ref=candidates_by_ref,
        )
    if (
        state not in (RunState.FAILED.value, RunState.INTERRUPTED.value)
        or not keys_conform(body, FAILED_RECEIPT_KEYS, FAILED_RECEIPT_OPTIONAL_KEYS)
        or body["result_persisted"] is not False
        or body["candidates"] != []
        or body["state"] != state
    ):
        corrupt()
    return FailedReceipt(state, body["error"], body.get("diagnostic"))


class CandidateStore:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchRunCandidateRepository(conn)
        self.run_repo = WorkbenchRunRepository(conn)
        self._run_by_ref = {}
        self._receipt_by_run = {}
        self._manifest_by_run = {}
        self._candidate_by_ref = {}
        self._capture_by_run = {}
        self._dispositions_by_run = {}
        self._facts_by_run = {}
        self._tasks_by_candidate = {}

    @contextmanager
    def snapshot(self):
        with candidate_read_snapshot(self.conn):
            yield

    def run(self, run_ref):
        if run_ref in self._run_by_ref:
            return self._run_by_ref[run_ref]
        row = self.repo.job_head(run_ref)
        if row is None:
            reject("entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404)
        try:
            local_time(row[2])
            if row[3] is not None:
                local_time(row[3])
        except (TypeError, ValueError):
            corrupt()
        parsed = {
            "run_ref": row[0],
            "state": row[1],
            "accepted_at": row[2],
            "finished_at": row[3],
        }
        self._run_by_ref[run_ref] = parsed
        return parsed

    def receipt(self, run) -> Optional[RunReceipt]:
        """The run's receipt, or None while it is queued or running."""
        run_ref = run["run_ref"]
        if run_ref in self._receipt_by_run:
            return self._receipt_by_run[run_ref]
        row = self.repo.receipt_state_and_result(run_ref)
        if row is None:
            if run["state"] not in RUN_UNFINISHED_STATE_VALUES:
                corrupt()
            self._receipt_by_run[run_ref] = None
            return None
        bounded_size(row[2], MAX_ARTIFACT_BYTES)
        if row[0] != run["state"]:
            corrupt()
        result = _receipt_record(row[0], row[1])
        self._receipt_by_run[run_ref] = result
        return result

    def candidate_manifest(self, run_ref):
        """Lightweight candidate headers of ``run_ref`` with byte-budget checks, without decoding ``artifact_json``."""
        if run_ref in self._manifest_by_run:
            return self._manifest_by_run[run_ref]
        rows, total_bytes = [], 0
        for row in self.repo.candidate_manifest_rows(run_ref, MAX_CANDIDATES + 1):
            bounded_size(len(rows) + 1, MAX_CANDIDATES)
            bounded_size(row[2], MAX_RUN_RECORD_TASKS)
            bounded_size(row[5], MAX_ARTIFACT_BYTES)
            total_bytes += row[5]
            bounded_size(total_bytes, MAX_COLLECTION_BYTES)
            rows.append(
                {
                    "candidate_ref": row[0],
                    "run_ref": row[1],
                    "task_count": row[2],
                    "sequence": row[3],
                    "strategy_role": row[4],
                }
            )
        self._manifest_by_run[run_ref] = rows
        return rows

    def candidate(self, candidate_ref):
        if candidate_ref in self._candidate_by_ref:
            return self._candidate_by_ref[candidate_ref]
        row = self.repo.candidate_row(candidate_ref)
        if row is None:
            reject("entity_not_found", "未找到该永久候选，未改查最新结果。", 404)
        record = _candidate_record(row)
        self._candidate_by_ref[record["candidate_ref"]] = record
        return record

    def candidate_identity(self, candidate_ref):
        row = self.repo.candidate_identity(candidate_ref, MAX_COLLECTION_BYTES)
        if row is None:
            reject("entity_not_found", "未找到该永久候选，未改查最新结果。", 404)
        if row["summary_typeof"] != "text":
            corrupt()
        bounded_size(row["summary_bytes"], MAX_COLLECTION_BYTES)
        if not row["summary_valid"] or row["status"] not in _CANDIDATE_IDENTITY_STATUSES:
            corrupt()
        return {
            "candidate_ref": row["candidate_ref"],
            "run_ref": row["run_ref"],
            "label": row["label"],
            "status": row["status"],
        }

    def candidate_run(self, candidate_ref):
        run_ref = self.repo.candidate_run_ref(candidate_ref)
        if run_ref is None:
            reject("entity_not_found", "未找到该永久候选，未改查最新结果。", 404)
        return run_ref

    def capture(self, run_ref):
        if run_ref in self._capture_by_run:
            return self._capture_by_run[run_ref]
        row = self.repo.job_capture(run_ref)
        if row is None:
            corrupt()
        parsed = decode_capture_row(run_ref, row)
        self._capture_by_run[run_ref] = parsed
        return parsed

    def has_admitted_batch(self, run_ref: str, batch_ref: str) -> bool:
        """窄标量核查 ``batch_ref`` 是否属于 ``run_ref`` 受理输入 ``$.batch_refs``，不解码四份大归档。"""
        row = self.repo.job_batch_membership(run_ref, batch_ref, MAX_FACT_BYTES)
        if row is None or row["input_typeof"] != "text":
            corrupt()
        bounded_size(row["input_bytes"], MAX_FACT_BYTES)
        if not row["input_valid"] or row["batch_refs_type"] != "array":
            corrupt()
        return bool(row["in_batches"])

    def dispositions(self, run_ref):
        if run_ref in self._dispositions_by_run:
            return self._dispositions_by_run[run_ref]
        row = self.run_repo.job_dispositions(run_ref)
        if row is None:
            corrupt()
        raw, size = row
        bounded_size(size, MAX_FACT_BYTES)
        parsed = read_stored_json(raw, list)
        self._dispositions_by_run[run_ref] = parsed
        return parsed

    def generation_facts(self, capture):
        """The admitted generation facts of a capture this store read (``capture``)."""
        run_ref = capture["run_ref"]
        if run_ref not in self._facts_by_run:
            self._facts_by_run[run_ref] = admit_generation_facts(capture)
        return self._facts_by_run[run_ref]

    def tasks(self, candidate_ref):
        """The candidate's saved arrangements in ordinal order, typed once here.

        The ``WorkbenchRunCandidateTasks`` DDL holds the row identities, the source domain, both instants as integers
        a datetime can hold, start_us <= end_us and the retention-reason domain; a gapless ordinal and one row per
        task its candidate row counts are beyond it and are checked here, so the rows are as many as the candidate's
        validated operations (``_candidate_record``).
        """
        if candidate_ref in self._tasks_by_candidate:
            return self._tasks_by_candidate[candidate_ref]
        result = []
        for row in self.repo.task_rows(candidate_ref, MAX_RUN_RECORD_TASKS + 1):
            bounded_size(len(result) + 1, MAX_RUN_RECORD_TASKS)
            if row["ordinal"] != len(result):
                corrupt()
            result.append(decode_candidate_task_row(row))
        if len(result) != self.candidate(candidate_ref)["task_count"]:
            corrupt()
        self._tasks_by_candidate[candidate_ref] = result
        return result
