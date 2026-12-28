"""Real shipment summary and due-dispatch tracking for the dashboard.

Registered receipts are deduplicated by ``outsourcing_ref`` and count overdue OR awaiting-confirmation
risks once each; stale receipt sources produce ``receipt_source_gap`` evaluation gaps.
Unregistered external operations exclude all ``WorkbenchOutsourcingMembers.operation_ref`` rows first:
- operations already confirmed complete in the execution ledger (including closed-out batches) produce
  ``completed_unregistered`` reconciliation gaps;
- current in-use official-plan external operations with ``planned_start <= as_of`` produce actionable
  ``unregistered_due_items`` dispatch reminders (not persisted as dashboard states);
- future external operations with ``planned_start > as_of`` are excluded from both risk and gaps.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Set, Tuple

from core.models.enums import OutsourcingConfirmedState
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import DASHBOARD_DETAIL_PAGE_SIZE, detail_page_meta
from core.services.workbench.outsourcing.service import VerifiedReceipt, WorkbenchOutsourcingService, verify_receipt
from core.shared.local_datetime import us_to_datetime
from core.shared.pagination import page_count

from .facts import source_issue
from .projection import category

COUNTS = (
    "receipt_count",
    "current_receipt_count",
    "awaiting_return_count",
    "overdue_count",
    "returned_count",
    "awaiting_confirmation_count",
    "unregistered_due_count",
    "completed_unregistered_count",
    "source_gap_count",
)
GAP_GROUPS = (
    ("completed_unregistered", "已完工未见外协单", "道", "completed_unregistered_count"),
    ("receipt_source_gap", "已登记外协单来源待核对", "单", "source_gap_count"),
)


@dataclass(frozen=True)
class DashboardVerifiedReceipt:
    """Time-independent verified receipt facts cached in L1 (zero per-second overdue/risk baking)."""

    ref: str
    verified: VerifiedReceipt
    source_gap: Optional[Dict[str, Any]]


@dataclass(frozen=True)
class DashboardExternalRawFacts:
    """Time-independent outsourcing facts cached in L1; L2 projects per-second overdue and due-dispatch status."""

    returned_receipt_count: int
    receipt_source_gaps: Tuple[Dict[str, Any], ...]
    active_receipt_facts: Tuple[DashboardVerifiedReceipt, ...]
    completed_unregistered_count: int
    completed_unregistered_page_gaps: Tuple[Dict[str, Any], ...]
    unregistered_external_candidates: Tuple[Mapping[str, Any], ...]


def summary():
    return {
        **category("loaded"),
        **dict.fromkeys(COUNTS, 0),
        "kind": "outsourcing_receipts",
        "tracking_basis": "manual_receipt_facts",
        "unregistered_due_items": [],
        "unregistered_due_page": detail_page_meta(1, DASHBOARD_DETAIL_PAGE_SIZE, 0),
        "evaluation_gaps": [],
        "evaluation_gap_groups": [],
    }


def _gap(ref, title, issues):
    return {
        "source_ref": ref,
        "subject": title,
        "code": issues[0]["code"],
        "message": "；".join(issue["message"] for issue in issues),
    }


def _receipt_risk(item):
    if item["overdue"]:
        return {"active": True, "code": "outsourcing_overdue", "message": "已超过登记的计划回厂时间。"}
    if item["confirmedState"] == "awaiting_confirmation":
        return {"active": True, "code": "outsourcing_awaiting_confirmation", "message": "外协仍待人工确认。"}
    return {"active": False, "code": "outsourcing_tracked", "message": "当前登记未发现超期或待确认风险。"}


def _verify_dashboard_receipt(
    sources, ref: str, header: Dict[str, Any], latest: Dict[str, Any]
) -> DashboardVerifiedReceipt:
    """Verify a single receipt via ``verify_receipt`` and attach dashboard's nullable ``source_gap``."""
    verified = verify_receipt(sources, header, latest)
    if verified.registered is None:
        source_gap: Optional[Dict[str, Any]] = _gap(ref, header["origin"]["batch"]["business_code"], verified.issues)
        source_gap["kind"] = "receipt_source_gap"
    else:
        source_gap = None
    return DashboardVerifiedReceipt(ref=ref, verified=verified, source_gap=source_gap)


def _project_dashboard_receipt(fact: DashboardVerifiedReceipt, now: datetime) -> Dict[str, Any]:
    verified = fact.verified
    item = verified.project(now)
    if fact.source_gap is not None:
        risk = {"active": None, "code": fact.source_gap["code"], "message": fact.source_gap["message"]}
    else:
        risk = _receipt_risk(item)
    return {
        "latest": verified.latest,
        "header": verified.header,
        "receipt": item,
        "registered": verified.registered,
        "source_gap": fact.source_gap,
        "risk": risk,
    }


def project_completed_unregistered_gap(row: Mapping[str, Any]) -> Dict[str, Any]:
    op_ref = row["operation_ref"]
    label, business_code = row["op_type_name"], row["op_code"]
    detail = _gap(
        op_ref,
        row["batch_id"] + " · " + label + "（" + business_code + "）",
        [
            source_issue(
                "completed_without_outsourcing_receipt",
                "现场报工已确认整道完工，但尚未登记外协收发单，请补齐核对。",
            )
        ],
    )
    detail["kind"] = "completed_unregistered"
    detail["operation"] = {"code": business_code, "name": label}
    detail["batch_ref"] = row["batch_ref"]
    detail["operation_ref"] = op_ref
    return detail


def _capture_unregistered_candidates(
    plan_state: str,
    analysis_batch_refs: Mapping[str, str],
    planned_task_rows: List[Dict[str, Any]],
    source_repo,
    *,
    registered_op_refs: AbstractSet[str],
) -> Tuple[Mapping[str, Any], ...]:
    """Capture every unregistered, non-completed external plan operation without ``planned_start <= now`` truncation."""
    if plan_state != "loaded":
        return ()
    unregistered_rows = [
        raw_task
        for raw_task in planned_task_rows
        if raw_task["source"] == "external" and raw_task["operation_ref"] not in registered_op_refs
    ]
    if not unregistered_rows:
        return ()
    completed_refs = source_repo.completed_external_operation_refs([row["operation_ref"] for row in unregistered_rows])
    candidates: List[Dict[str, Any]] = []
    for raw_task in unregistered_rows:
        op_ref = raw_task["operation_ref"]
        if op_ref in completed_refs:
            continue
        candidates.append(
            {
                "batch_ref": analysis_batch_refs[raw_task["batch_id"]],
                "operation_ref": op_ref,
                "batch_code": raw_task["batch_id"],
                "seq": raw_task["seq"],
                "op_code": raw_task["op_code"],
                "op_type_name": raw_task["op_type_name"],
                # 外协供应商取这一版计划基准行冻结的永久编号与名称，没记供应商时两者都是 None。
                "supplier_ref": raw_task["supplier_ref"],
                "supplier_label": raw_task["supplier_label"],
                "start_us": raw_task["start_us"],
                "end_us": raw_task["end_us"],
            }
        )
    return tuple(candidates)


def capture_external_raw_from_plan(
    conn,
    *,
    plan_state: str,
    analysis_batch_refs: Mapping[str, str],
    planned_task_rows: List[Dict[str, Any]],
    handled_external_refs: AbstractSet[str] = frozenset(),
) -> DashboardExternalRawFacts:
    """Capture time-independent outsourcing facts inside SQLite for L1 caching."""
    reader = WorkbenchOutsourcingService(conn)
    returned_receipt_count = 0
    receipt_source_gaps: List[Dict[str, Any]] = []
    active_receipt_facts: List[DashboardVerifiedReceipt] = []
    registered_op_refs: Set[str] = set()
    for chunk in reader.repo.iter_receipt_chunks():
        sources = reader.sources.capture([header["target"] for _, header, _ in chunk])
        for ref, header, latest in chunk:
            registered_op_refs.update(header["target"]["operation_refs"])
            fact = _verify_dashboard_receipt(sources, ref, header, latest)
            if fact.source_gap is not None:
                receipt_source_gaps.append(fact.source_gap)
                if ref in handled_external_refs:
                    active_receipt_facts.append(fact)
                continue
            awaiting = latest["confirmed_state"] != OutsourcingConfirmedState.RETURNED.value
            if awaiting or ref in handled_external_refs:
                active_receipt_facts.append(fact)
            else:
                returned_receipt_count += 1

    source_repo = reader.sources.repo
    completed_count = source_repo.count_completed_unregistered_external()
    completed_page_rows = (
        source_repo.page_completed_unregistered_external(limit=DASHBOARD_DETAIL_PAGE_SIZE, offset=0)
        if completed_count
        else []
    )
    completed_page_gaps = tuple(project_completed_unregistered_gap(row) for row in completed_page_rows)
    candidates = _capture_unregistered_candidates(
        plan_state,
        analysis_batch_refs,
        planned_task_rows,
        source_repo,
        registered_op_refs=registered_op_refs,
    )
    return DashboardExternalRawFacts(
        returned_receipt_count=returned_receipt_count,
        receipt_source_gaps=tuple(receipt_source_gaps),
        active_receipt_facts=tuple(active_receipt_facts),
        completed_unregistered_count=completed_count,
        completed_unregistered_page_gaps=completed_page_gaps,
        unregistered_external_candidates=candidates,
    )


def project_external_from_raw(
    raw: DashboardExternalRawFacts,
    now: datetime,
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], Tuple[Dict[str, Any], ...], Tuple[Dict[str, Any], ...]]:
    """Pure in-memory L2 per-second projection of outsourcing summary, active receipts and due dispatches."""
    result = summary()
    captured: Dict[str, Dict[str, Any]] = {}
    result["receipt_count"] = raw.returned_receipt_count + len(raw.receipt_source_gaps)
    result["current_receipt_count"] = raw.returned_receipt_count
    result["returned_count"] = raw.returned_receipt_count

    for fact in raw.active_receipt_facts:
        entry = _project_dashboard_receipt(fact, now)
        captured[fact.ref] = entry
        if fact.source_gap is not None:
            continue
        item = entry["receipt"]
        result["receipt_count"] += 1
        result["current_receipt_count"] += 1
        result["awaiting_return_count"] += int(item["awaiting_return"])
        result["overdue_count"] += int(item["overdue"])
        result["returned_count"] += int(not item["awaiting_return"])
        result["awaiting_confirmation_count"] += int(item["confirmedState"] == "awaiting_confirmation")
        result["known_risk_count"] += int(entry["risk"]["active"] is True)

    due_items: List[Dict[str, Any]] = []
    for cand in raw.unregistered_external_candidates:
        planned_start = us_to_datetime(cand["start_us"])
        if planned_start > now:
            continue
        planned_end = us_to_datetime(cand["end_us"])
        due_items.append(
            {
                "batch_ref": cand["batch_ref"],
                "operation_ref": cand["operation_ref"],
                "batch_code": cand["batch_code"],
                "seq": cand["seq"],
                "op_code": cand["op_code"],
                "op_type_name": cand["op_type_name"],
                "supplier_ref": cand["supplier_ref"],
                "supplier_label": cand["supplier_label"],
                "planned_start": planned_start.isoformat(sep=" ", timespec="seconds"),
                "planned_end": planned_end.isoformat(sep=" ", timespec="seconds"),
                "overdue_end": planned_end < now,
            }
        )

    completed_count = raw.completed_unregistered_count
    result["completed_unregistered_count"] = completed_count
    result["unregistered_due_count"] = len(due_items)
    result["unregistered_due_items"] = due_items[:DASHBOARD_DETAIL_PAGE_SIZE]
    result["unregistered_due_page"] = detail_page_meta(1, DASHBOARD_DETAIL_PAGE_SIZE, len(due_items))
    result["known_risk_count"] += result["unregistered_due_count"]
    result["source_gap_count"] = result["receipt_count"] - result["current_receipt_count"]
    result["unknown_count"] = completed_count + result["source_gap_count"]
    result["evaluation_gaps"] = list(raw.receipt_source_gaps[:DASHBOARD_DETAIL_PAGE_SIZE]) + list(
        raw.completed_unregistered_page_gaps
    )
    result["evaluation_gap_groups"] = [
        {
            "kind": kind,
            "label": label,
            "unit": unit,
            "count": result[count_key],
            "page": detail_page_meta(1, DASHBOARD_DETAIL_PAGE_SIZE, result[count_key]),
        }
        for kind, label, unit, count_key in GAP_GROUPS
        if result[count_key]
    ]
    result["assessed_count"] = result["current_receipt_count"] + result["unregistered_due_count"]
    result["risk_count"] = None if result["unknown_count"] else result["known_risk_count"]
    if not result["receipt_count"] and not result["unregistered_due_count"] and not result["unknown_count"]:
        result["state"] = "no_data"
    return result, captured, raw.receipt_source_gaps, tuple(due_items)


def read_completed_unregistered_gaps_page(conn, number: int, size: int) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Read one SQL-paginated page of completed-but-unregistered external operation gaps."""
    repo = WorkbenchOutsourcingService(conn).sources.repo
    total = repo.count_completed_unregistered_external()
    pages = page_count(total, size)
    if number > pages:
        raise WorkbenchCommandRejected("invalid_input", "当前页超出范围，请刷新后重试。", 400)
    rows = repo.page_completed_unregistered_external(limit=size, offset=(number - 1) * size) if total else []
    return [project_completed_unregistered_gap(row) for row in rows], detail_page_meta(number, size, total)


def load_external_item(conn, now, outsourcing_ref):
    """Capture a single receipt's facts, verified source and nullable source_gap without scanning unregistered targets."""
    reader = WorkbenchOutsourcingService(conn)
    raw = reader.repo.receipt_facts([outsourcing_ref])[outsourcing_ref]
    header = raw["header"]
    if header is None:
        return None
    latest = raw["latest"]
    assert latest is not None
    sources = reader.sources.capture([header["target"]])
    return _project_dashboard_receipt(_verify_dashboard_receipt(sources, outsourcing_ref, header, latest), now)
