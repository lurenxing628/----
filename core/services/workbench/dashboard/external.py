"""Real shipment summary and due-dispatch tracking for the dashboard.

Registered receipts are deduplicated by ``outsourcing_ref`` and count overdue OR awaiting-confirmation
risks once each; stale receipt sources produce ``receipt_source_gap`` evaluation gaps.
Unregistered external operations exclude all ``WorkbenchOutsourcingMembers.operation_ref`` rows first:
- operations already confirmed complete in the execution ledger (including closed-out batches) produce
  ``completed_unregistered`` reconciliation gaps;
- current in-use official-plan external operations with ``planned_start <= as_of`` produce actionable
  ``unregistered_due_items`` dispatch reminders (not written to ``WorkbenchDashboardItems``);
- future external operations with ``planned_start > as_of`` are excluded from both risk and gaps.
"""

from core.models.workbench_dashboard import MAX_ROWS, bounded
from core.services.workbench.outsourcing.service import WorkbenchOutsourcingService
from core.shared.local_datetime import us_to_datetime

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
        return {"active": True, "code": "outsourcing_overdue", "message": "外协超过真实登记的计划回厂时点。"}
    if item["confirmedState"] == "awaiting_confirmation":
        return {"active": True, "code": "outsourcing_awaiting_confirmation", "message": "外协仍待人工确认。"}
    return {"active": False, "code": "outsourcing_tracked", "message": "当前登记未发现超时或待确认风险。"}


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


def _summarize_receipts(result, captured):
    for entry in captured.values():
        if entry["source_gap"] is not None:
            result["evaluation_gaps"].append(entry["source_gap"])
            continue
        item = entry["receipt"]
        result["current_receipt_count"] += 1
        result["awaiting_return_count"] += int(item["awaiting_return"])
        result["overdue_count"] += int(item["overdue"])
        result["returned_count"] += int(not item["awaiting_return"])
        result["awaiting_confirmation_count"] += int(item["confirmedState"] == "awaiting_confirmation")
        result["known_risk_count"] += int(entry["risk"]["active"] is True)
    result["receipt_count"] = len(captured)


def _completed_unregistered_gaps(result, rows):
    completed_refs = set()
    for row in rows:
        op_ref = row["operation_ref"]
        completed_refs.add(op_ref)
        result["completed_unregistered_count"] += 1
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
        result["evaluation_gaps"].append(detail)
    return completed_refs


def _due_unregistered_items(
    plan_state, analysis_batch_refs, planned_task_rows, now, registered_op_refs, completed_refs
):
    if plan_state != "loaded":
        return []
    batch_refs = analysis_batch_refs
    due = []
    for raw_task in planned_task_rows:
        if raw_task["source"] != "external":
            continue
        op_ref = raw_task["operation_ref"]
        if op_ref in registered_op_refs or op_ref in completed_refs:
            continue
        planned_start = us_to_datetime(raw_task["start_us"])
        if planned_start > now:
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
    return bounded(due)


def load_external_from_plan(conn, now, *, plan_state, analysis_batch_refs, planned_task_rows):
    """Capture receipt facts, completed-without-receipt gaps and current-plan due dispatches once."""
    reader = WorkbenchOutsourcingService(conn)
    result = summary()
    receipt_facts = reader.capture_receipts()
    if receipt_facts:
        sources = reader.sources.capture([rows["header"]["target"] for rows in receipt_facts.values()])
        captured = {
            ref: _capture_receipt(reader, now, ref, rows["header"], rows["latest"], sources)
            for ref, rows in receipt_facts.items()
        }
        _summarize_receipts(result, captured)
    else:
        captured = {}
    registered_op_refs = {
        op_ref for rows in receipt_facts.values() for op_ref in rows["header"]["target"]["operation_refs"]
    }
    completed_rows = bounded(reader.sources.repo.completed_unregistered_external_rows(MAX_ROWS))
    completed_refs = _completed_unregistered_gaps(result, completed_rows)
    due_items = _due_unregistered_items(
        plan_state, analysis_batch_refs, planned_task_rows, now, registered_op_refs, completed_refs
    )
    result["unregistered_due_items"] = due_items
    result["unregistered_due_count"] = len(due_items)
    result["known_risk_count"] += result["unregistered_due_count"]
    gaps = bounded(result["evaluation_gaps"])
    result["source_gap_count"] = result["receipt_count"] - result["current_receipt_count"]
    result["unknown_count"] = len(gaps)
    result["evaluation_gap_groups"] = [
        {"kind": kind, "label": label, "unit": unit, "count": result[count_key]}
        for kind, label, unit, count_key in GAP_GROUPS
        if result[count_key]
    ]
    result["assessed_count"] = result["current_receipt_count"] + result["unregistered_due_count"]
    result["risk_count"] = None if gaps else result["known_risk_count"]
    if not result["receipt_count"] and not result["unregistered_due_count"] and not gaps:
        result["state"] = "no_data"
    return result, captured


def load_external(conn, now, facts):
    """Capture receipt facts, completed-without-receipt gaps and current-plan due dispatches once."""
    return load_external_from_plan(
        conn,
        now,
        plan_state=facts.plan_state,
        analysis_batch_refs=facts.raw.get("analysis_batch_refs", {}),
        planned_task_rows=facts.planned_task_rows,
    )


def load_external_item(conn, now, outsourcing_ref):
    """Capture a single receipt's facts, verified source and nullable source_gap without scanning unregistered targets."""
    reader = WorkbenchOutsourcingService(conn)
    raw = reader.repo.receipt_facts([outsourcing_ref])[outsourcing_ref]
    header = reader.header_from_row(raw["header"])
    sources = reader.sources.capture([header["target"]])
    return _capture_receipt(reader, now, outsourcing_ref, header, raw["latest"], sources)
