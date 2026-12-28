"""Read only the original candidate's official adoption directory entries and structured ScheduleHistory."""

from core.models.workbench_run_candidate import reference
from core.services.workbench.facts.candidate_store import CandidateStore
from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository


def _entry(row, candidate_ref, run_ref):
    fields = ("reason", "declared_operator", "application_operator", "adopted_at", "baseline_ref", "baseline_version")
    return {
        "receipt_ref": row["receipt_ref"],
        "request_key": row["request_key"],
        "candidate_ref": candidate_ref,
        "run_ref": run_ref,
        "committed_at_utc": row["committed_at_utc"],
        "row_count": row["row_count"],
        "official_plan": {
            "plan_ref": row["plan_ref"],
            "version": row["version"],
            "label": "正式计划 v" + str(row["version"]),
        },
        "adoption": {key: row[key] for key in fields},
    }


def read_candidate_history(conn, candidate_ref):
    reference(candidate_ref)
    store = CandidateStore(conn)
    with store.snapshot():
        run_ref = store.candidate_run(candidate_ref)
        entry = WorkbenchRunCandidateRepository(conn).adoption_entry(candidate_ref)
        items = [] if entry is None else [_entry(entry, candidate_ref, run_ref)]
        return {
            "candidate_ref": candidate_ref,
            "run_ref": run_ref,
            "items": items,
            "total": len(items),
            "state": "available" if items else "empty",
            "basis": "original_candidate_receipts_and_official_adoption_audits",
        }
