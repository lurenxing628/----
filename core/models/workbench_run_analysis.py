"""Whole-admission descriptive metrics; unknown evidence is never counted as zero."""

from .workbench_run_baseline import baseline_reason


def metric(value, known, unknown, total, reason=None):
    return {
        "value": value,
        "known_subtotal": known,
        "unknown_count": unknown,
        "total_count": total,
        "reason": reason if unknown else None,
    }


def delivery_metrics(rows, summary):
    unknown, total = summary["unknown_due_count"], summary["due_evaluation_count"]
    reason = (
        baseline_reason("no_admission_baseline")
        if rows and all("no_admission_baseline" in row["issues"] for row in rows)
        else {
            "code": "delivery_evidence_incomplete",
            "message": "排产时有部分批次的安排或交期资料不全，这里的小计不包含它们。",
        }
    )
    result = {
        "overdue_count": metric(summary["overdue_count"], summary["known_overdue_count"], unknown, total, reason),
        "total_tardiness_hours": metric(
            summary["total_tardiness_hours"], summary["known_tardiness_hours"], unknown, total, reason
        ),
    }
    fields = (
        "state",
        "due_eligible_count",
        "excluded_due_count",
        "invalid_due_count",
        "due_evaluation_count",
        "known_due_count",
        "unknown_due_count",
        "closed_out_batch_count",
        "completed_actual_batch_count",
    )
    for item in result.values():
        item.update({key: summary[key] for key in fields})
        item["known_count"] = summary["known_due_count"]
    return result
