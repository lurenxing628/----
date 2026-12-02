"""Inline process confirmations and shared invalidation primitives."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional

from core.errors import ValidationError
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.part_repo import PartRepository

from .template_source import TemplateSourceFacts


def _require_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Process confirmations require a caller transaction.")


def project_part_workflow(part_row: Mapping[str, Any]) -> Dict[str, Any]:
    route_at = part_row["route_confirmed_at"]
    source_at = part_row["source_confirmed_at"]
    hours_at = part_row["hours_confirmed_at"]
    route_unlocked = bool(route_at)
    route_state = "confirmed" if route_at else "missing"
    source_state = "confirmed" if source_at else "unconfirmed" if route_unlocked else "locked"
    hours_state = "confirmed" if hours_at else "unconfirmed" if source_at else "locked"
    stage = (
        "ready"
        if hours_at
        else "hours"
        if source_at
        else "source"
        if route_unlocked
        else "route"
    )
    return {
        "stage": stage,
        "ready": stage == "ready",
        "route": {"state": route_state, "confirmed_at": route_at},
        "source": {"state": source_state, "confirmed_at": source_at},
        "hours": {"state": hours_state, "confirmed_at": hours_at},
    }


def project_operation_confirmation(op_row: Mapping[str, Any]) -> Dict[str, Any]:
    source_at = op_row["source_confirmed_at"]
    hours_at = op_row["hours_confirmed_at"]
    return {
        "source": {
            "state": "confirmed" if source_at else "unconfirmed",
            "confirmed_at": source_at,
        },
        "hours": {
            "state": "confirmed" if hours_at else "unconfirmed",
            "confirmed_at": hours_at,
        },
    }


def _valid_hours(op: Mapping[str, Any], group: Optional[Mapping[str, Any]]) -> bool:
    if op["source"] == "internal":
        return op["setup_hours"] is not None and op["unit_hours"] is not None
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_days 非空；逐序周期有值即可用。
    if group and group["merge_mode"] == "merged":
        return True
    return op["ext_days"] is not None


def confirmation_stamp(now: datetime) -> str:
    """工艺确认列的存储文本：应用墙钟给出的工厂本地时刻换算成 UTC，精确到微秒，以 ``Z`` 结尾。

    命令在真正落时的那一刻从应用墙钟取一次时间，立即换算；同一命令里确认的每一项共用这个结果。
    """
    return now.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def validate_stage_plan(
    stage: Literal["source", "hours"],
    *,
    ops: List[Dict[str, Any]],
    groups: List[Dict[str, Any]],
    op_types: Mapping[str, Mapping[str, Any]],
    suppliers: List[Dict[str, Any]],
    capabilities: List[Dict[str, Any]],
    profiles: List[Dict[str, Any]],
) -> None:
    """Validate a complete post-write stage plan in memory without reading back from SQLite."""
    active_ops = [op for op in ops if op["status"] == "active"]
    source_facts = TemplateSourceFacts(active_ops, groups, suppliers, capabilities, profiles)
    for op in active_ops:
        op_type = None if op["op_type_id"] is None else op_types[op["op_type_id"]]
        group = source_facts.group_of(op)
        if source_facts.issues(
            op,
            type_name=op_type["name"] if op_type is not None else None,
            category=op_type["category"] if op_type is not None else None,
            group=group,
        ) or (stage == "hours" and not _valid_hours(op, group)):
            raise ValidationError("当前工艺资料不完整或不合法，不能确认。", field=stage, details={"reason": "process_facts_invalid"})


def stamp_stage_confirmation(
    conn: sqlite3.Connection,
    part_no: str,
    stage: str,
    *,
    confirmed_at: str,
) -> None:
    """Stamp inline confirmation columns for an already-validated stage plan in the caller's transaction."""
    PartOperationRepository(conn).set_stage_confirmed_at(part_no, stage, confirmed_at)
    PartRepository(conn).set_stage_confirmed_at(part_no, stage, confirmed_at)


def reset_part_confirmations_from(conn: sqlite3.Connection, part_no: str, stage: str) -> None:
    PartRepository(conn).reset_confirmations_from(part_no, stage)


def reset_group_hours_confirmations(
    conn: sqlite3.Connection, group_ids: Iterable[str], *, part_nos: Iterable[str]
) -> None:
    keys = sorted(set(group_ids))
    if not keys:
        return
    reset_parts = sorted(set(part_nos))
    PartOperationRepository(conn).reset_group_hours_confirmations(
        json.dumps(keys),
        part_nos_json=json.dumps(reset_parts) if reset_parts else None,
    )


def invalidate_op_type_confirmations(conn: sqlite3.Connection, op_type_id: str) -> None:
    _require_transaction(conn)
    PartOperationRepository(conn).invalidate_op_type_confirmations(op_type_id)


def invalidate_supplier_confirmations(
    conn: sqlite3.Connection,
    supplier_id: str,
    *,
    became_unavailable: bool,
    removed_op_types: Iterable[str],
) -> None:
    _require_transaction(conn)
    removed = sorted(set(removed_op_types))
    if not became_unavailable and not removed:
        return
    PartOperationRepository(conn).invalidate_supplier_confirmations(
        supplier_id,
        became_unavailable=became_unavailable,
        removed_op_types_json=json.dumps(removed) if removed else None,
    )
