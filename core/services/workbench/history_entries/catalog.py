"""Dual-timeline history catalog: read ``WorkbenchRunJobs`` and ``ScheduleHistory`` directly."""

from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.content import read_stored_json
from core.services.workbench.facts.run_history_projection import admitted_run_input
from data.repositories.schedule_history_repo import DecisionHistoryCatalogRepository

_RUN_PERSISTED_STATES = frozenset(("complete", "partial"))
_ADOPTION_LABELS = {"candidate_adoption": "候选采用", "trial_adoption": "试调采用"}


def _local_day_bounds(date_from: Optional[str], date_to: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if date_from is None:
        return None, None
    assert date_to is not None
    next_day = (date.fromisoformat(date_to) + timedelta(days=1)).isoformat()
    return f"{date_from}T00:00:00", f"{next_day}T00:00:00"


def _decode_run_input(raw_json: Optional[str]):
    return admitted_run_input(read_stored_json(raw_json, dict)) if raw_json is not None else None


def _decode_run_row(row: Dict[str, Any]) -> Dict[str, Any]:
    run_ref = row["run_ref"]
    return {
        "entry_ref": "run:" + run_ref,
        "timeline": "run",
        "source_kind": "run",
        "state": row["state"],
        "label": f"第{row['run_seq']}次排产",
        "source": {
            "run_ref": run_ref,
            "candidate_ref": row["selected_candidate_ref"],
            "scenario_ref": None,
            "draft_ref": None,
            "plan_ref": None,
            "version": None,
            "receipt_ref": row["receipt_ref"],
            "request_key": row["request_key"],
        },
        "times": {
            "accepted_at": row["accepted_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "adopted_at": None,
            "committed_at_utc": None,
            "schedule_time": None,
        },
        "baseline": {
            "plan_ref": row["baseline_plan_ref"],
            "version": row["baseline_version"],
        },
        "occurred_at": row["accepted_at"],
        "time_basis": "accepted_at_factory_local",
        "run_input": _decode_run_input(row["run_normalized_input_json"]),
    }


def _decode_official_row(row: Dict[str, Any]) -> Dict[str, Any]:
    source_kind = row["source_kind"]
    by_candidate = source_kind == "candidate_adoption"
    return {
        "entry_ref": "plan:" + row["plan_ref"],
        "timeline": "official",
        "source_kind": source_kind,
        "state": "committed",
        "label": f"正式计划 v{row['version']}（{_ADOPTION_LABELS[source_kind]}）",
        "source": {
            "run_ref": row["run_ref"],
            "candidate_ref": row["source_ref"] if by_candidate else None,
            "scenario_ref": None if by_candidate else row["source_ref"],
            "draft_ref": row["draft_ref"],
            "plan_ref": row["plan_ref"],
            "version": row["version"],
            "receipt_ref": row["receipt_ref"],
            "request_key": row["request_key"],
        },
        "times": {
            "accepted_at": None,
            "started_at": None,
            "finished_at": None,
            "adopted_at": row["adopted_at"],
            "committed_at_utc": row["committed_at_utc"],
            "schedule_time": row["schedule_time"],
        },
        "baseline": {
            "plan_ref": row["baseline_ref"],
            "version": row["baseline_version"],
        },
        "occurred_at": row["adopted_at"],
        "time_basis": "adopted_at_factory_local",
        "run_input": _decode_run_input(row["run_normalized_input_json"]),
    }


def _require_read_tx(conn) -> DecisionHistoryCatalogRepository:
    if not conn.in_transaction:
        raise RuntimeError("History catalog requires the caller's read transaction")
    return DecisionHistoryCatalogRepository(conn)


def _anchors_by_refs(repo: DecisionHistoryCatalogRepository, anchor_refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    if not anchor_refs:
        return {}
    run_refs = [ref[4:] for ref in anchor_refs if ref.startswith("run:")]
    plan_refs = [ref[5:] for ref in anchor_refs if ref.startswith("plan:")]
    anchors: Dict[str, Dict[str, Any]] = {}
    for row in repo.run_entries_by_refs(run_refs):
        entry = _decode_run_row(row)
        anchors[entry["entry_ref"]] = entry
    for row in repo.official_entries_by_refs(plan_refs):
        entry = _decode_official_row(row)
        anchors[entry["entry_ref"]] = entry
    return anchors


def read_history_snapshot_context(
    conn,
    query: Dict[str, Any],
    anchor_refs: Sequence[str],
) -> Tuple[Dict[str, int], Dict[str, Dict[str, Any]]]:
    """Read lightweight directory totals and explicitly selected anchor descriptors."""
    repo = _require_read_tx(conn)
    timeline_counts = repo.directory_summary()
    timeline, state = query["timeline"], query["state"]
    start_at, end_at = _local_day_bounds(query["date_from"], query["date_to"])
    if timeline == "run":
        if state != "all" and state not in _RUN_PERSISTED_STATES:
            filtered_total = 0
        else:
            filtered_total = repo.count_run_entries(
                state=None if state == "all" else state,
                start_at=start_at,
                end_at=end_at,
            )
    else:
        if state not in ("all", "committed"):
            filtered_total = 0
        else:
            filtered_total = repo.count_official_entries(start_at=start_at, end_at=end_at)
    totals = {
        "run": timeline_counts["run"],
        "official": timeline_counts["official"],
        "filtered": filtered_total,
    }
    return totals, _anchors_by_refs(repo, anchor_refs)


def read_history_entries_page(
    conn,
    query: Dict[str, Any],
    *,
    all_rows: bool,
    decoded_by_ref: Mapping[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Read only the requested SQL page (or all filtered rows for export), reusing already-decoded anchor descriptors."""
    repo = _require_read_tx(conn)
    timeline, state = query["timeline"], query["state"]
    start_at, end_at = _local_day_bounds(query["date_from"], query["date_to"])
    limit = None if all_rows else query["size"]
    offset = 0 if all_rows else (query["page"] - 1) * query["size"]
    if timeline == "run":
        if state != "all" and state not in _RUN_PERSISTED_STATES:
            return []
        skip_run_refs = tuple(ref[4:] for ref in decoded_by_ref if ref.startswith("run:"))
        rows = repo.query_run_entries(
            state=None if state == "all" else state,
            start_at=start_at,
            end_at=end_at,
            order=query["order"],
            limit=limit,
            offset=offset,
            skip_run_refs=skip_run_refs,
        )
        return [
            decoded_by_ref["run:" + row["run_ref"]]
            if ("run:" + row["run_ref"]) in decoded_by_ref
            else _decode_run_row(row)
            for row in rows
        ]
    if state not in ("all", "committed"):
        return []
    skip_plan_refs = tuple(ref[5:] for ref in decoded_by_ref if ref.startswith("plan:"))
    rows = repo.query_official_entries(
        start_at=start_at,
        end_at=end_at,
        order=query["order"],
        limit=limit,
        offset=offset,
        skip_plan_refs=skip_plan_refs,
    )
    return [
        decoded_by_ref["plan:" + row["plan_ref"]]
        if ("plan:" + row["plan_ref"]) in decoded_by_ref
        else _decode_official_row(row)
        for row in rows
    ]
