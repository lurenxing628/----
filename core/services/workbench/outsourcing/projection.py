"""Public facts keep receipt confirmation separate from production reporting."""

from core.models.content import read_stored_json
from core.models.enums import OutsourcingConfirmedState
from core.models.workbench_outsourcing import STATE_LABELS


def values(row):
    """一条登记最新记录的物流事实；回执、预检前后值与下一条事实存的前值都是这组键。"""
    return {
        "sent": row["sent"],
        "planned": row["planned"],
        "returned": row["returned"],
        "confirmedState": row["confirmed_state"],
        "returned_quantity": row["returned_quantity"],
        "last_arrival_at": row["last_arrival_at"],
    }


def fact(row, latest):
    """一条历史事实：登记前后的记录与这次到货的件数、时刻。登记后的记录就是下一条存的前值，最新一条的是回执最新记录。"""
    # 首条确认没有前值，写侧存的是 canonical_json(None)，即字面 "null"；其余是前一条的确认值对象。
    raw = row["before_json"]
    before = None if raw == "null" else read_stored_json(raw, dict)
    after = values(latest) if row["next_before_json"] is None else read_stored_json(row["next_before_json"], dict)
    return {
        "fact_ref": row["fact_ref"],
        "before": before,
        "after": after,
        "arrival_quantity": row["arrival_quantity"],
        "arrival_at": row["arrival_at"],
        "declared_operator": row["declared_operator"],
        "local_operator": row["local_operator"],
        "reason": row["reason"],
        "confirmed_at": row["recorded_at"],
        "previous_fact_ref": row["previous_fact_ref"],
    }


def receipt(header, latest, now, *, target_quantity, source_state, issues):
    """``target_quantity`` 是这次外协应回的件数；来源已失效的登记读不到当前批次，应回与剩余件数为 None。"""
    current = values(latest)
    # 是否已整单回厂只看确认状态，与外协分页筛选、部分索引同一口径。
    awaiting = current["confirmedState"] != OutsourcingConfirmedState.RETURNED.value
    return {
        "outsourcing_ref": header["outsourcing_ref"],
        "target": header["origin"],
        **current,
        "target_quantity": target_quantity,
        "remaining_quantity": None if target_quantity is None else target_quantity - current["returned_quantity"],
        "state_label": STATE_LABELS[current["confirmedState"]],
        "confirmed_at": latest["recorded_at"],
        "declared_operator": latest["declared_operator"],
        "local_operator": latest["local_operator"],
        "reason": latest["reason"],
        "latest_fact_ref": latest["fact_ref"],
        "history_count": latest["sequence"],
        "awaiting_return": awaiting,
        "overdue": awaiting and current["planned"] < now.isoformat(timespec="seconds"),
        "tracking_basis": "manual_receipt_facts",
        "source_state": source_state,
        "issues": issues,
    }
