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


def read_candidate_history(conn, candidate_ref, *, bind_snapshot, require_scope):
    """续读先按归属标量核范围（``require_scope``），另一读法的票不再联表读采用分录。"""
    reference(candidate_ref)
    read_scope = {"kind": "run-candidate-adoption-history", "candidate_ref": candidate_ref}
    store = CandidateStore(conn)
    with store.snapshot():
        run_ref = store.candidate_run(candidate_ref)
        require_scope(read_scope)
        entry = WorkbenchRunCandidateRepository(conn).adoption_entry(candidate_ref)
        items = [] if entry is None else [_entry(entry, candidate_ref, run_ref)]
        snapshot = bind_snapshot(
            read_scope,
            {
                "read_contract_version": 1,
                "candidate_ref": candidate_ref,
                "run_ref": run_ref,
                "receipts": [{"receipt_ref": item["receipt_ref"]} for item in items],
            },
        )
        data = {
            "candidate_ref": candidate_ref,
            "run_ref": run_ref,
            "items": items,
            "total": len(items),
            "state": "available" if items else "empty",
            "basis": "original_candidate_receipts_and_official_adoption_audits",
        }
        return data, snapshot
