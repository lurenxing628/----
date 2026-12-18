"""Repository for persisted batch-level plan impacts (``WorkbenchPlanImpacts``)."""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from core.models.content import read_stored_json
from core.models.enums import PLAN_IMPACT_COLOR_TIER_VALUES
from core.shared.strict_json import canonical_json

_IMPACT_COLUMNS = (
    "target_kind,target_ref,reference_kind,reference_ref,batch_ref,"
    "batch_id,plan_code,part_no,part_name,due_date,is_pinned,"
    "color_tier,old_finish_at,new_finish_at,shift_us,slack_us,"
    "machine_change_count,attribution_kind,reason_code,details_json"
)
_INSERT_SQL = (
    f"INSERT INTO WorkbenchPlanImpacts({_IMPACT_COLUMNS}) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

_OVERDUE_SQL = "json_extract(details_json, '$.target_is_overdue')"
_DELAY_SQL = "json_extract(details_json, '$.target_delay_us')"
_DEFERRED_SQL = "json_extract(details_json, '$.target_deferred_count')"
_UNPLANNED_SQL = "json_extract(details_json, '$.target_unplanned_count')"
_DELAY_DELTA_SQL = "json_extract(details_json, '$.delay_delta_us')"
_MEMBERSHIP_SQL = "json_extract(details_json, '$.membership_state')"
_IS_ONLY_UNKNOWN_SQL = (
    "(json_array_length(details_json, '$.change_kinds') = 1 "
    "AND json_extract(details_json, '$.change_kinds[0]') = 'unknown')"
)
_DELIVERY_FILTER_CLAUSES = {
    "attention": f"({_OVERDUE_SQL} = 1 OR {_DEFERRED_SQL} > 0 OR {_UNPLANNED_SQL} > 0)",
    "on_time": f"{_OVERDUE_SQL} = 0",
    "overdue": f"{_OVERDUE_SQL} = 1",
    "deferred": f"{_DEFERRED_SQL} > 0",
    "unplanned": f"{_UNPLANNED_SQL} > 0",
}


#: One bound impact row as ``encode_impact_rows`` yields it and ``WorkbenchPlanImpactsRepository.insert_encoded``
#: writes it: ``_IMPACT_COLUMNS`` in order, its ``details`` already encoded.
EncodedImpactRow = Tuple[Any, ...]


def encode_impact_rows(rows: Iterable[Mapping[str, Any]]) -> Iterator[EncodedImpactRow]:
    """Bound impact rows (``facts.plan_impacts.bind_plan_impact_rows``) encoded one at a time as ``insert_encoded``
    writes them, each row's ``details`` encoded once (``canonical_json``). Writers materialize them before taking the
    write lock, so the write transaction only inserts."""
    return (
        (
            row["target_kind"],
            row["target_ref"],
            row["reference_kind"],
            row["reference_ref"],
            row["batch_ref"],
            row["batch_id"],
            row["plan_code"],
            row["part_no"],
            row["part_name"],
            row["due_date"],
            row["is_pinned"],
            row["color_tier"],
            row["old_finish_at"],
            row["new_finish_at"],
            row["shift_us"],
            row["slack_us"],
            row["machine_change_count"],
            row["attribution_kind"],
            row["reason_code"],
            canonical_json(row["details"]),
        )
        for row in rows
    )


def _decode_row(row) -> Dict[str, Any]:
    item = dict(row)
    item["details"] = read_stored_json(item.pop("details_json"), dict)
    return item


def _where_sql(
    *,
    target_kind: str,
    target_ref: str,
    reference_kind: str,
    reference_ref: str,
    filters: Optional[Mapping[str, Any]],
    exclude_reference_only: bool,
) -> Tuple[str, Dict[str, Any]]:
    clauses = [
        "target_kind = :target_kind",
        "target_ref = :target_ref",
        "reference_kind = :reference_kind",
        "reference_ref = :reference_ref",
    ]
    params: Dict[str, Any] = {
        "target_kind": target_kind,
        "target_ref": target_ref,
        "reference_kind": reference_kind,
        "reference_ref": reference_ref,
    }
    if exclude_reference_only:
        clauses.append(f"{_MEMBERSHIP_SQL} != 'reference_only'")
    if filters is not None:
        batch_ref = filters["batch_ref"]
        if batch_ref is not None:
            clauses.append("batch_ref = :batch_ref")
            params["batch_ref"] = batch_ref
        change = filters["change_kind"]
        if change == "changed":
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each(details_json, '$.change_kinds') "
                "WHERE value NOT IN ('unchanged', 'unknown'))"
            )
        elif change != "all":
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each(details_json, '$.change_kinds') WHERE value = :change_kind)"
            )
            params["change_kind"] = change
        delivery = filters["delivery_filter"]
        if delivery in _DELIVERY_FILTER_CLAUSES:
            clauses.append(_DELIVERY_FILTER_CLAUSES[delivery])
    return " AND ".join(clauses), params


def _with_color_tier(
    where_sql: str, params: Dict[str, Any], filters: Optional[Mapping[str, Any]]
) -> Tuple[str, Dict[str, Any]]:
    color_tier = None if filters is None else filters["color_tier"]
    if color_tier is None:
        return where_sql, params
    return where_sql + " AND color_tier = :color_tier", {**params, "color_tier": color_tier}


def _order_sql(filters: Optional[Mapping[str, Any]]) -> str:
    if filters is None:
        return "batch_ref ASC"
    sort = filters["sort"]
    direction = "DESC" if filters["order"] == "desc" else "ASC"
    if sort == "current_priority":
        prio_expr = (
            f"(CASE WHEN {_OVERDUE_SQL} = 1 THEN 0 "
            f"WHEN {_DEFERRED_SQL} > 0 THEN 1 "
            f"WHEN {_UNPLANNED_SQL} > 0 THEN 2 ELSE 3 END)"
        )
        return f"{prio_expr} {direction}, (-COALESCE({_DELAY_SQL}, 0)) {direction}, batch_ref ASC"
    if sort in ("worsened", "improved"):
        kinds = (
            ("completion_worsened", "new_overdue", "later")
            if sort == "worsened"
            else ("completion_improved", "relieved_overdue", "earlier")
        )
        sign = "" if sort == "worsened" else "-"
        rank_expr = (
            f"(CASE "
            f"WHEN EXISTS (SELECT 1 FROM json_each(details_json, '$.change_kinds') WHERE value = '{kinds[0]}') THEN 3 "
            f"WHEN EXISTS (SELECT 1 FROM json_each(details_json, '$.change_kinds') WHERE value = '{kinds[1]}') THEN 2 "
            f"WHEN EXISTS (SELECT 1 FROM json_each(details_json, '$.change_kinds') WHERE value = '{kinds[2]}') THEN 1 "
            f"ELSE 0 END)"
        )
        return (
            f"{_IS_ONLY_UNKNOWN_SQL} ASC, {rank_expr} {direction}, "
            f"({sign}COALESCE({_DELAY_DELTA_SQL}, 0)) {direction}, "
            f"({sign}COALESCE(shift_us, 0)) {direction}, batch_ref ASC"
        )
    col = {
        "after_delay_hours": _DELAY_SQL,
        "delay_delta_hours": _DELAY_DELTA_SQL,
        "finish_delta_hours": "shift_us",
        "batch_id": "batch_id",
    }[sort]
    return f"({col} IS NULL) ASC, {col} {direction}, batch_ref ASC"


class WorkbenchPlanImpactsRepository:
    def __init__(self, conn):
        self.conn = conn

    def insert_encoded(self, rows: Iterable[EncodedImpactRow]) -> None:
        """Write encoded impact rows (``encode_impact_rows``) as they are."""
        self.conn.executemany(_INSERT_SQL, rows)

    def _color_tier_summary_where(self, where_sql: str, params: Mapping[str, Any]) -> Dict[str, int]:
        counts = dict.fromkeys(PLAN_IMPACT_COLOR_TIER_VALUES, 0)
        for tier, count in self.conn.execute(
            f"SELECT color_tier, COUNT(*) FROM WorkbenchPlanImpacts WHERE {where_sql} GROUP BY color_tier",
            params,
        ):
            counts[tier] = int(count)
        return counts

    def color_tier_summary(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
        filters: Optional[Mapping[str, Any]] = None,
        exclude_reference_only: bool = False,
    ) -> Dict[str, int]:
        """Single-pass five-tier color counts for one compared pair without decoding per-batch JSON details."""
        where_sql, params = _where_sql(
            target_kind=target_kind,
            target_ref=target_ref,
            reference_kind=reference_kind,
            reference_ref=reference_ref,
            filters=filters,
            exclude_reference_only=exclude_reference_only,
        )
        return self._color_tier_summary_where(where_sql, params)

    def page_impacts(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
        filters: Mapping[str, Any],
        offset: int,
        limit: int,
        exclude_reference_only: bool = False,
    ) -> Tuple[List[Dict[str, Any]], int, Dict[str, int]]:
        base_where_sql, base_params = _where_sql(
            target_kind=target_kind,
            target_ref=target_ref,
            reference_kind=reference_kind,
            reference_ref=reference_ref,
            filters=filters,
            exclude_reference_only=exclude_reference_only,
        )
        impact_summary = self._color_tier_summary_where(base_where_sql, base_params)
        color_tier = filters["color_tier"]
        total = impact_summary[color_tier] if color_tier is not None else sum(impact_summary.values())
        if total == 0 or offset >= total:
            return [], total, impact_summary
        where_sql, params = _with_color_tier(base_where_sql, base_params, filters)
        order_sql = _order_sql(filters)
        rows = self.conn.execute(
            f"SELECT {_IMPACT_COLUMNS} FROM WorkbenchPlanImpacts WHERE {where_sql} "
            f"ORDER BY {order_sql} LIMIT :limit OFFSET :offset",
            {**params, "limit": limit, "offset": offset},
        )
        return [_decode_row(row) for row in rows], total, impact_summary

    def list_impacts(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
        filters: Optional[Mapping[str, Any]] = None,
        exclude_reference_only: bool = False,
    ) -> List[Dict[str, Any]]:
        base_where_sql, base_params = _where_sql(
            target_kind=target_kind,
            target_ref=target_ref,
            reference_kind=reference_kind,
            reference_ref=reference_ref,
            filters=filters,
            exclude_reference_only=exclude_reference_only,
        )
        where_sql, params = _with_color_tier(base_where_sql, base_params, filters)
        order_sql = _order_sql(filters)
        rows = self.conn.execute(
            f"SELECT {_IMPACT_COLUMNS} FROM WorkbenchPlanImpacts WHERE {where_sql} ORDER BY {order_sql}",
            params,
        )
        return [_decode_row(row) for row in rows]

    def get_impact(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
        batch_ref: str,
    ) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            f"SELECT {_IMPACT_COLUMNS} FROM WorkbenchPlanImpacts "
            "WHERE target_kind = ? AND target_ref = ? AND reference_kind = ? AND reference_ref = ? AND batch_ref = ?",
            (target_kind, target_ref, reference_kind, reference_ref, batch_ref),
        ).fetchone()
        return _decode_row(row) if row is not None else None

    def impacts_by_batch_refs(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
        batch_refs: Sequence[str],
    ) -> Dict[str, Dict[str, Any]]:
        if not batch_refs:
            return {}
        rows = self.conn.execute(
            f"SELECT {_IMPACT_COLUMNS} FROM WorkbenchPlanImpacts "
            "WHERE target_kind = ? AND target_ref = ? AND reference_kind = ? AND reference_ref = ? "
            "AND batch_ref IN (SELECT value FROM json_each(?)) "
            "ORDER BY batch_ref ASC",
            (target_kind, target_ref, reference_kind, reference_ref, json.dumps(list(batch_refs))),
        )
        return {item["batch_ref"]: item for item in (_decode_row(row) for row in rows)}

    def comparable_by_batch_refs(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
        batch_refs: Sequence[str],
    ) -> Dict[str, bool]:
        """Persisted per-batch ``details.comparable`` flags for ``batch_refs`` without decoding full ``details_json``."""
        if not batch_refs:
            return {}
        rows = self.conn.execute(
            "SELECT batch_ref, json_extract(details_json, '$.comparable') FROM WorkbenchPlanImpacts "
            "WHERE target_kind = ? AND target_ref = ? AND reference_kind = ? AND reference_ref = ? "
            "AND batch_ref IN (SELECT value FROM json_each(?))",
            (target_kind, target_ref, reference_kind, reference_ref, json.dumps(list(batch_refs))),
        )
        return {batch_ref: bool(comparable) for batch_ref, comparable in rows}

    def aggregate_operation_changes(
        self,
        *,
        target_kind: str,
        target_ref: str,
        reference_kind: str,
        reference_ref: str,
    ) -> Dict[str, Any]:
        """Aggregate full-admission ``(op_total, op_changed, machine_change_count)`` and pair comparability
        for one compared pair from persisted ``WorkbenchPlanImpacts`` (excluding ``reference_only`` rows)."""
        row = self.conn.execute(
            "SELECT "
            "COALESCE(SUM(json_extract(details_json, '$.op_total')), 0) AS total, "
            "COALESCE(SUM(json_extract(details_json, '$.op_changed')), 0) AS changed, "
            "COALESCE(SUM(machine_change_count), 0) AS machines, "
            "COALESCE(MIN(json_extract(details_json, '$.comparable')), 1) AS all_comparable "
            "FROM WorkbenchPlanImpacts "
            "WHERE target_kind = ? AND target_ref = ? AND reference_kind = ? AND reference_ref = ? "
            f"AND {_MEMBERSHIP_SQL} != 'reference_only'",
            (target_kind, target_ref, reference_kind, reference_ref),
        ).fetchone()
        return {
            "total": int(row[0]),
            "changed": int(row[1]),
            "machines": int(row[2]),
            "all_comparable": bool(row[3]),
        }
