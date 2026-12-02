"""Read raw global calendar rows and lifetime references without repairing metadata or ruling on them."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Sequence, Tuple, cast

from core.infrastructure.workbench_metadata_schema import entity_key

from .base_repo import BaseRepository

_PAIR_CHUNK_SIZE = 400


class WorkbenchCalendarQueryRepository(BaseRepository):
    def calendar_row_count(self, start_date: str, end_date: str) -> int:
        """只读导出预检用的全局日历行数计数，不触碰永久编号与退役历史表。"""
        row = cast(
            Dict[str, Any],
            self.fetchone(
                "SELECT COUNT(*) AS cnt FROM WorkCalendar WHERE date >= ? AND date <= ?",
                (start_date, end_date),
            ),
        )
        return int(row["cnt"])

    def calendar_rows(self, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """Private SQL projection; caller owns one read/write transaction for both reads.

        SELECT * intentionally keeps all raw columns for snapshot comparison and
        omission preservation. The stored date is returned as SQLite delivers it
        (get_connection enables DATE conversion); the service decides whether it is a valid date key.
        """
        return self.fetchall(
            "SELECT * FROM WorkCalendar WHERE date >= ? AND date <= ? ORDER BY date", (start_date, end_date))

    def identity_rows(self, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """All calendar refs in the range, including tombstones (absent -> created -> deleted ABA)."""
        return self.fetchall(
            "SELECT ref, kind, entity_key, revision, active FROM WorkbenchEntityRefs "
            "WHERE kind = 'calendar' AND entity_key >= ? AND entity_key <= ? ORDER BY entity_key, ref",
            (start_date, end_date),
        )

    def operator_calendar_rows(self, operator_id: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """某个人在这段日期里的个人日历原始行；与上面的全局读取同一条事务由调用方持有。"""
        return self.fetchall(
            "SELECT * FROM OperatorCalendar WHERE operator_id = ? AND date >= ? AND date <= ? ORDER BY date",
            (operator_id, start_date, end_date))

    def operator_identity_rows(self, operator_id: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """个人日历的身份记录含墓碑。复合键是"工号:日期"，工号一致时按日期排序等价于按键排序。"""
        low, high = entity_key(operator_id, start_date), entity_key(operator_id, end_date)
        return self.fetchall(
            "SELECT ref, kind, entity_key, revision, active FROM WorkbenchEntityRefs "
            "WHERE kind = 'operator_calendar' AND entity_key >= ? AND entity_key <= ? ORDER BY entity_key, ref",
            (low, high),
        )

    def operator_calendar_row_count(self, operator_ids: Sequence[str], start_date: str, end_date: str) -> int:
        """只读导出预检用的个人日历行数计数，直接消费已唯一工号序列，不触碰永久编号与退役历史表。"""
        if not operator_ids:
            return 0
        row = cast(
            Dict[str, Any],
            self.fetchone(
                "SELECT COUNT(*) AS cnt FROM OperatorCalendar "
                "WHERE operator_id IN (SELECT value FROM json_each(?)) AND date >= ? AND date <= ?",
                (json.dumps(operator_ids), start_date, end_date),
            ),
        )
        return int(row["cnt"])

    def operator_calendar_rows_many(self, operator_ids, start_date, end_date):
        result = {code: [] for code in operator_ids}
        if not result:
            return result
        for row in self.fetchall(
            "SELECT * FROM OperatorCalendar WHERE operator_id IN (SELECT value FROM json_each(?)) "
            "AND date >= ? AND date <= ? ORDER BY operator_id,date",
            (json.dumps(list(result)), start_date, end_date),
        ):
            result[row["operator_id"]].append(row)
        return result

    def operator_calendar_rows_for_pairs(
        self, ordered_pairs: Sequence[Tuple[str, str]]
    ) -> Dict[str, List[Dict[str, Any]]]:
        result: Dict[str, List[Dict[str, Any]]] = {code: [] for code, _day in ordered_pairs}
        for start in range(0, len(ordered_pairs), _PAIR_CHUNK_SIZE):
            chunk = ordered_pairs[start : start + _PAIR_CHUNK_SIZE]
            for row in self.fetchall(
                "SELECT c.* FROM json_each(?) AS p "
                "CROSS JOIN OperatorCalendar AS c "
                "ON c.operator_id = json_extract(p.value, '$[0]') "
                "AND c.date = json_extract(p.value, '$[1]')",
                (json.dumps(chunk),),
            ):
                result[row["operator_id"]].append(row)
        return result

    def operator_identity_rows_for_pairs(
        self, ordered_pairs: Sequence[Tuple[str, str]]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Exact (operator_code, date) identity histories, retaining all active and retired refs per day."""
        result: Dict[str, List[Dict[str, Any]]] = {code: [] for code, _day in ordered_pairs}
        owner_by_key = {entity_key(code, day): code for code, day in ordered_pairs}
        keys = list(owner_by_key)
        for start in range(0, len(keys), _PAIR_CHUNK_SIZE):
            chunk = keys[start : start + _PAIR_CHUNK_SIZE]
            for row in self.fetchall(
                "SELECT ref, kind, entity_key, revision, active FROM WorkbenchEntityRefs "
                "WHERE kind = 'operator_calendar' AND entity_key IN (SELECT value FROM json_each(?)) "
                "ORDER BY entity_key, ref",
                (json.dumps(chunk),),
            ):
                result[owner_by_key[row["entity_key"]]].append(row)
        return result

    def created_refs(self, kind: str, keys) -> Dict[str, str]:
        rows = self.fetchall(
            "SELECT entity_key, ref FROM WorkbenchEntityRefs WHERE kind = ? AND active = 1 "
            "AND entity_key IN (SELECT value FROM json_each(?)) ORDER BY entity_key, ref",
            (kind, json.dumps(list(keys))),
        )
        return {row["entity_key"]: row["ref"] for row in rows}
