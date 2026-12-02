"""Real shipment summary, independent of generic Dashboard handling and plans.

The separate list/detail/history contract is WorkbenchOutsourcingService's DTO.
No external Dashboard item, mapping DDL, handling command or history is invented.
Risk counts current receipts that are overdue OR awaiting confirmation, once each.
All retained receipts count toward receipt_count; stale sources only produce gaps.
An unregistered operation is unknown, not a dispatched shipment or zero risk.
"""

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import bounded
from core.models.workbench_outsourcing_input import prepare_values
from core.services.workbench.outsourcing.projection import values
from core.services.workbench.outsourcing.service import WorkbenchOutsourcingService
from core.services.workbench.outsourcing.source import target_supplier_issues

from .external_sources import gap
from .facts import source_issue
from .projection import category

COUNTS = ("receipt_count", "current_receipt_count", "awaiting_return_count", "overdue_count",
          "returned_count", "awaiting_confirmation_count", "unregistered_count", "source_gap_count")


def summary():
    return {**category("loaded"), **dict.fromkeys(COUNTS, 0),
            "kind": "outsourcing_receipts", "tracking_basis": "manual_receipt_facts", "evaluation_gaps": [],
            "entry": {"view": "outsourcing", "target": "/api/workbench/v1/outsourcing/receipts", "enabled": True}}


def _receipts(reader, now, result, facts, sources):
    captured = {}
    for ref, rows in facts.items():
        latest = rows["latest"]
        header = rows["header"]
        captured[ref] = {"latest": latest, "header": header}
        try:
            prepare_values(None, values(latest), now)
        except WorkbenchCommandRejected as exc:
            if exc.code != "invalid_input":
                raise
            issues = [source_issue("outsourcing_fact_invalid", "外协登记的时间或状态无效，请核对物流登记。")]
            result["evaluation_gaps"].append(gap(ref, "外协原登记", issues))
            continue
        item, registered = reader.receipt_from_facts(header, latest, now, sources=sources)
        captured[ref]["receipt"] = item
        if registered is None:
            result["evaluation_gaps"].append(gap(ref, item["target"]["batch"]["business_code"], item["issues"]))
            continue
        # 处置要签票时直接用这次核对过的来源事实，不再按登记目标重新解析一遍。
        captured[ref]["registered"] = registered
        result["current_receipt_count"] += 1
        result["awaiting_return_count"] += int(item["awaiting_return"])
        result["overdue_count"] += int(item["overdue"])
        result["returned_count"] += int(not item["awaiting_return"])
        pending = item["confirmedState"] == "awaiting_confirmation"
        result["awaiting_confirmation_count"] += int(pending)
        result["known_risk_count"] += int(item["overdue"] or pending)
    result["receipt_count"] = len(captured)
    return captured


def _targets(result, rows):
    for row in rows:
        result["unregistered_count"] += 1
        issues = target_supplier_issues(row)
        if not issues:
            issues = [source_issue("outsourcing_unregistered", "尚未登记外协发出或回厂信息，请补充物流登记。")]
        label, business_code = row["op_type_name"], row["op_code"]
        detail = gap(row["operation_ref"], label + "（" + business_code + "）", issues)
        detail["operation"] = {"code": business_code, "name": label}
        result["evaluation_gaps"].append(detail)


def load_external(conn, now):
    """Capture receipt facts once for the dashboard summary and handling projection."""
    reader = WorkbenchOutsourcingService(conn)
    result = summary()
    receipt_facts = reader.capture_receipts()
    target_rows = reader.sources.unregistered_operation_rows()
    if receipt_facts:
        sources = reader.sources.capture([rows["header"]["target"] for rows in receipt_facts.values()])
        captured = _receipts(reader, now, result, receipt_facts, sources)
    else:
        captured = {}
    _targets(result, target_rows)
    gaps = bounded(result["evaluation_gaps"])
    result["unknown_count"] = len(gaps)
    result["source_gap_count"] = sum(item["code"] != "outsourcing_unregistered" for item in gaps)
    result["assessed_count"] = result["current_receipt_count"]
    result["risk_count"] = None if gaps else result["known_risk_count"]
    if not result["receipt_count"] and not gaps:
        result["state"] = "no_data"
    return result, captured


def load_external_item(conn, now, outsourcing_ref):
    """Capture a single receipt's facts and source closure without scanning unregistered targets."""
    reader = WorkbenchOutsourcingService(conn)
    result = summary()
    raw = reader.repo.receipt_facts([outsourcing_ref])[outsourcing_ref]
    header = reader.header_from_row(raw["header"])
    receipt_facts = {outsourcing_ref: {"header": header, "latest": raw["latest"]}}
    sources = reader.sources.capture([header["target"]])
    captured = _receipts(reader, now, result, receipt_facts, sources)
    gap_row = result["evaluation_gaps"][0] if result["evaluation_gaps"] else None
    return captured[outsourcing_ref], gap_row
