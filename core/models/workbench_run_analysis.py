"""Whole-admission descriptive metrics; unknown evidence is never counted as zero."""

from .workbench_run_baseline import baseline_reason


def metric(value, known, unknown, total, reason=None):
    return {"value": value, "known_subtotal": known, "unknown_count": unknown,
            "total_count": total, "reason": reason if unknown else None}


def delivery_metrics(rows, summary):
    unknown, total = summary["unknown_due_count"], summary["due_evaluation_count"]
    reason = (baseline_reason("no_admission_baseline") if rows and all("no_admission_baseline" in row["issues"] for row in rows)
              else {"code": "delivery_evidence_incomplete", "message": "排产时有部分批次的安排或交期资料不全，这里的小计不包含它们。"})
    result = {
        "overdue_count": metric(summary["overdue_count"], summary["known_overdue_count"], unknown, total, reason),
        "total_tardiness_hours": metric(summary["total_tardiness_hours"],
            summary["known_tardiness_hours"], unknown, total, reason),
    }
    fields = ("state", "due_eligible_count", "excluded_due_count", "invalid_due_count", "due_evaluation_count",
              "known_due_count", "unknown_due_count", "closed_out_batch_count", "completed_actual_batch_count")
    for item in result.values():
        item.update({key: summary[key] for key in fields})
        item["known_count"] = summary["known_due_count"]
    return result


def operation_change(row):
    """Whether one admitted operation still in the plan changed against an available admission plan, and its machine
    change. Such a row is newly scheduled, unscheduled or matched: an operation only in the plan belongs to a batch
    outside the admission or one closed out, which the callers leave out. A matched row's resource changes are known:
    every arranged resource is recorded with its permanent ref, and a side without such a resource has none."""
    if row["status"] == "newly_scheduled":
        return True, False
    if row["status"] == "unscheduled":
        return row["baseline_segment"] is not None, False
    # 供应商与设备人员一样按资源身份直接比：自制工序不带供应商（写入边界保证），与仓储的工序比较 SQL 同一条规则。
    delta = row["delta"]
    changed = (row["baseline_segment"]["source"] != row["candidate"]["source"] or delta["machine_changed"]
               or delta["operator_changed"] or delta["supplier_changed"]
               or delta["start_hours"] != 0 or delta["end_hours"] != 0)
    return changed, delta["machine_changed"]


def is_closed_out_comparison_row(row) -> bool:
    """True when an admitted operation exited the candidate because its whole batch closed out."""
    return (
        row["selected_at_admission"]
        and row["status"] == "baseline_only"
        and row["candidate_operation_status"] is None
    )


def operation_metrics(comparisons):
    """Count the admitted operations among one candidate's comparison rows (one row per permanent operation ref)."""
    rows = [
        row for row in comparisons
        if row["selected_at_admission"] and not is_closed_out_comparison_row(row)
    ]
    changed, machines = [], 0
    for row in rows:
        change, machine = operation_change(row)
        if change:
            changed.append(row["operation_ref"])
        if machine:
            machines += 1
    metrics = {
        "changed_operation_count": metric(len(changed), len(changed), 0, len(rows)),
        "machine_change_count": metric(machines, machines, 0, len(rows)),
    }
    return metrics, {"operation_count": len(rows), "changed_operation_refs": changed}


def delivery_deltas(before, after, *, comparable):
    if not comparable:
        return {key: None for key in before}
    return {key: None if before[key]["value"] is None or after[key]["value"] is None
            else round(after[key]["value"] - before[key]["value"], 6) for key in before}
