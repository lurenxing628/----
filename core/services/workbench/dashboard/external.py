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

from typing import AbstractSet, Any, Dict, List, Mapping, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import DASHBOARD_DETAIL_PAGE_SIZE, detail_page_meta
from core.services.workbench.outsourcing.service import WorkbenchOutsourcingService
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


def _capture_receipt(reader, now, ref, header, latest, sources):
    item, registered = reader.receipt_from_facts(header, latest, now, sources=sources)
    if registered is None:
        source_gap = _gap(ref, item["target"]["batch"]["business_code"], item["issues"])
        source_gap["kind"] = "receipt_source_gap"
        risk = {"active": None, "code": source_gap["code"], "message": source_gap["message"]}
    else:
        source_gap = None
        risk = _receipt_risk(item)
    # 处置与摘要共享这次核对过的来源事实、风险判定与同源缺口，不再按登记目标或整份摘要二次计算。
    return {
        "latest": latest,
        "header": header,
        "receipt": item,
        "registered": registered,
        "source_gap": source_gap,
        "risk": risk,
    }


def _accumulate_receipt(
    result: Dict[str, Any], entry: Dict[str, Any], receipt_source_gaps: List[Dict[str, Any]]
) -> None:
    result["receipt_count"] += 1
    if entry["source_gap"] is not None:
        receipt_source_gaps.append(entry["source_gap"])
        return
    item = entry["receipt"]
    result["current_receipt_count"] += 1
    result["awaiting_return_count"] += int(item["awaiting_return"])
    result["overdue_count"] += int(item["overdue"])
    result["returned_count"] += int(not item["awaiting_return"])
    result["awaiting_confirmation_count"] += int(item["confirmedState"] == "awaiting_confirmation")
    result["known_risk_count"] += int(entry["risk"]["active"] is True)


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


def _due_unregistered_items(
    plan_state,
    analysis_batch_refs,
    planned_task_rows,
    now,
    source_repo,
) -> List[Dict[str, Any]]:
    if plan_state != "loaded":
        return []
    candidates = []
    for raw_task in planned_task_rows:
        if raw_task["source"] != "external":
            continue
        planned_start = us_to_datetime(raw_task["start_us"])
        if planned_start > now:
            continue
        candidates.append((raw_task, planned_start))
    if not candidates:
        return []
    candidate_op_refs = [raw_task["operation_ref"] for raw_task, _ in candidates]
    registered_op_refs = source_repo.registered_operation_refs(candidate_op_refs)
    unregistered_refs = [ref for ref in candidate_op_refs if ref not in registered_op_refs]
    completed_refs = (
        source_repo.completed_external_operation_refs(unregistered_refs) if unregistered_refs else frozenset()
    )
    batch_refs = analysis_batch_refs
    due = []
    for raw_task, planned_start in candidates:
        op_ref = raw_task["operation_ref"]
        if op_ref in registered_op_refs or op_ref in completed_refs:
            continue
        planned_end = us_to_datetime(raw_task["end_us"])
        due.append(
            {
                "batch_ref": batch_refs[raw_task["batch_id"]],
                "operation_ref": op_ref,
                "batch_code": raw_task["batch_id"],
                "piece_id": raw_task["piece_id"],
                "seq": raw_task["seq"],
                "op_code": raw_task["op_code"],
                "op_type_name": raw_task["op_type_name"],
                # 外协供应商取这一版计划基准行冻结的永久编号与名称，没记供应商时两者都是 None。
                "supplier_ref": raw_task["supplier_ref"],
                "supplier_label": raw_task["supplier_label"],
                "planned_start": planned_start.isoformat(sep=" ", timespec="seconds"),
                "planned_end": planned_end.isoformat(sep=" ", timespec="seconds"),
                "overdue_end": planned_end < now,
            }
        )
    return due


def load_external_from_plan(
    conn,
    now,
    *,
    plan_state,
    analysis_batch_refs,
    planned_task_rows,
    handled_external_refs: AbstractSet[str] = frozenset(),
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], Tuple[Dict[str, Any], ...], Tuple[Dict[str, Any], ...]]:
    """Verify receipts in chunks, count/page completed-without-receipt gaps, and collect due dispatches."""
    reader = WorkbenchOutsourcingService(conn)
    result = summary()
    captured: Dict[str, Dict[str, Any]] = {}
    receipt_source_gaps: List[Dict[str, Any]] = []
    for chunk in reader.repo.iter_receipt_chunks():
        sources = reader.sources.capture([header["target"] for _, header, _ in chunk])
        for ref, header, latest in chunk:
            entry = _capture_receipt(reader, now, ref, header, latest, sources)
            _accumulate_receipt(result, entry, receipt_source_gaps)
            if ref in handled_external_refs or (entry["source_gap"] is None and entry["receipt"]["awaiting_return"]):
                captured[ref] = entry

    source_repo = reader.sources.repo
    completed_count = source_repo.count_completed_unregistered_external()
    completed_page_rows = (
        source_repo.page_completed_unregistered_external(limit=DASHBOARD_DETAIL_PAGE_SIZE, offset=0)
        if completed_count
        else []
    )
    completed_page_gaps = [project_completed_unregistered_gap(row) for row in completed_page_rows]
    due_items = _due_unregistered_items(plan_state, analysis_batch_refs, planned_task_rows, now, source_repo)

    result["completed_unregistered_count"] = completed_count
    result["unregistered_due_count"] = len(due_items)
    result["unregistered_due_items"] = due_items[:DASHBOARD_DETAIL_PAGE_SIZE]
    result["unregistered_due_page"] = detail_page_meta(1, DASHBOARD_DETAIL_PAGE_SIZE, len(due_items))
    result["known_risk_count"] += result["unregistered_due_count"]
    result["source_gap_count"] = result["receipt_count"] - result["current_receipt_count"]
    result["unknown_count"] = completed_count + result["source_gap_count"]
    result["evaluation_gaps"] = receipt_source_gaps[:DASHBOARD_DETAIL_PAGE_SIZE] + completed_page_gaps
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
    return result, captured, tuple(receipt_source_gaps), tuple(due_items)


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
    if raw["header"] is None:
        return None
    header = reader.header_from_row(raw["header"])
    sources = reader.sources.capture([header["target"]])
    return _capture_receipt(reader, now, outsourcing_ref, header, raw["latest"], sources)
