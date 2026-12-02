from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from core.algorithm_contracts.date_parsers import due_exclusive, parse_date
from core.shared.local_datetime import format_local_datetime

# 有完工时刻的批次按完工依据分两类：整批按台账有效完工的按实际完工晚于交期算「实际超期」，其余按整批计划完工算「预计超期」。
_FINISHED_LABELS = {"actual": "实际超期", "planned": "预计超期"}


def _overdue_item(
    row: Dict[str, Any],
    *,
    bucket_label: str,
    as_of_time: str,
    finish_time: Optional[str],
    delay_sec: Optional[float] = None,
) -> Dict[str, Any]:
    return {
        "bucket_label": bucket_label,
        "as_of_time": as_of_time,
        "batch_id": row["batch_id"],
        "part_no": row["part_no"],
        "part_name": row["part_name"],
        "quantity": row["quantity"],
        "due_date": row["due_date"],
        "finish_time": finish_time,
        "delay_hours": round(delay_sec / 3600.0, 2) if delay_sec is not None else None,
        "delay_days": round(delay_sec / 86400.0, 2) if delay_sec is not None else None,
    }


def compute_overdue_items(rows: List[Dict[str, Any]], *, now_dt: datetime) -> List[Dict[str, Any]]:
    """``rows`` 是 ``list_overdue_base_rows`` 的批次行，结果依次是有完工时刻的超期批次、交期写法异常的批次和未排齐的
    超期批次，各类内保持 ``rows`` 的次序。

    有 ``finish_dt`` 的批次按它与交期比，拖期固定在完工时刻，``finish_basis`` 是 ``"actual"``（整批有效台账完工的实际
    完工）就列为实际超期，是 ``"planned"``（整批工序均已排齐的计划完工）就列为预计超期；没有的是未排程或未排齐（含待料）
    批次，拖期算到 ``now_dt``。"""
    as_of = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    finished: List[Dict[str, Any]] = []
    unscheduled: List[Dict[str, Any]] = []
    invalid_due: List[Dict[str, Any]] = []

    for row in rows:
        finish_dt = row["finish_dt"]
        due_d = parse_date(row["due_date"])
        if due_d is None:
            invalid_due.append(
                _overdue_item(
                    row,
                    bucket_label="交期写法异常",
                    as_of_time=as_of,
                    finish_time=format_local_datetime(finish_dt) if finish_dt is not None else None,
                )
            )
            continue
        due_excl = due_exclusive(due_d)

        if finish_dt is not None:
            if finish_dt < due_excl:
                continue
            finish_s = format_local_datetime(finish_dt)
            finished.append(
                _overdue_item(
                    row,
                    bucket_label=_FINISHED_LABELS[row["finish_basis"]],
                    as_of_time=finish_s,
                    finish_time=finish_s,
                    delay_sec=(finish_dt - due_excl).total_seconds(),
                )
            )
            continue

        if now_dt < due_excl:
            continue
        unscheduled.append(
            _overdue_item(
                row,
                bucket_label="未排程超期",
                as_of_time=as_of,
                finish_time=None,
                delay_sec=(now_dt - due_excl).total_seconds(),
            )
        )

    return finished + invalid_due + unscheduled
